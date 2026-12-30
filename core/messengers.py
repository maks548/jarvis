"""Inspect web messengers logged into Google Chrome.

Safe by design: never launches, closes, or changes the Chrome profile path.
Uses the optional "Jarvis Messenger Bridge" Chrome extension over localhost,
or an existing CDP port if the user enabled it themselves.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Optional

import requests

MESSENGER_SITES = [
    {"name": "WhatsApp", "domains": ["web.whatsapp.com"], "url": "https://web.whatsapp.com/"},
    {"name": "Messenger", "domains": ["messenger.com", "facebook.com/messages"], "url": "https://www.messenger.com/"},
    {"name": "Instagram", "domains": ["instagram.com/direct"], "url": "https://www.instagram.com/direct/inbox/"},
    {"name": "Discord", "domains": ["discord.com/app", "discord.com/channels", "canary.discord.com"], "url": "https://discord.com/app"},
    {"name": "Slack", "domains": ["app.slack.com"], "url": "https://app.slack.com/client"},
    {"name": "Telegram", "domains": ["web.telegram.org"], "url": "https://web.telegram.org/"},
    {"name": "Teams", "domains": ["teams.microsoft.com"], "url": "https://teams.microsoft.com/"},
]

EXTRACT_JS = r"""
(() => {
  const title = document.title || '';
  const url = location.href || '';
  const body = (document.body && document.body.innerText || '')
    .replace(/\s+/g, ' ').trim().slice(0, 1600);
  let unread = 0;
  const attrs = document.querySelectorAll('[aria-label],[title],[data-testid]');
  for (let i = 0; i < Math.min(attrs.length, 400); i++) {
    const el = attrs[i];
    const s = ((el.getAttribute('aria-label') || '') + ' ' +
               (el.getAttribute('title') || '') + ' ' +
               (el.getAttribute('data-testid') || ''));
    if (/unread|nieprzeczytan|new message|nowa wiadomo|badge/i.test(s)) unread++;
  }
  const m = title.match(/\((\d+)\)/);
  if (m) unread = Math.max(unread, parseInt(m[1], 10) || 0);
  const rows = [];
  const sels = [
    '[role="listitem"]', '[data-testid*="chat"]', '[data-testid*="conversation"]',
    'a[href*="/t/"]', 'div[class*="chat-list"] > div', 'div[class*="ChatList"] > div'
  ];
  for (const sel of sels) {
    const nodes = document.querySelectorAll(sel);
    for (let i = 0; i < Math.min(nodes.length, 60); i++) {
      const el = nodes[i];
      const txt = (el.innerText || el.getAttribute('aria-label') || '')
        .replace(/\s+/g, ' ').trim();
      if (txt.length > 3 && txt.length < 240 && !rows.includes(txt)) rows.push(txt);
      if (rows.length >= 8) break;
    }
    if (rows.length >= 8) break;
  }
  return {title, url, unread, rows, body};
})()
"""

READY_JS = "({title:document.title||'',len:(document.body&&document.body.innerText||'').length})"
LOGIN_HINTS = re.compile(
    r"zaloguj si[ęe]|log in|sign in|qr code|scan to log|telefon do zalogowania",
    re.IGNORECASE,
)


class ExtensionMissing(Exception):
    """Raised when the Jarvis Chrome extension is not installed or Chrome is closed."""


def _match_site(url: str) -> Optional[dict]:
    u = (url or "").lower()
    for site in MESSENGER_SITES:
        if any(dom in u for dom in site["domains"]):
            return site
    return None


def _user_data_dir() -> str:
    return os.path.join(os.environ.get("LOCALAPPDATA", ""), r"Google\Chrome\User Data")


class ChromeBridge:
    """Read-only Chrome messenger inspector (extension bridge or optional CDP)."""

    def __init__(self, config: dict):
        cfg = config.get("messengers", {})
        self.port = int(cfg.get("chrome_debug_port", 9222))
        self.bridge_port = int(cfg.get("extension_bridge_port", 8765))
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.load_wait = float(cfg.get("page_load_wait", 3.0))
        self.timeout = float(cfg.get("check_timeout", 25.0))
        self._http = requests.Session()
        self._http.trust_env = False  # never route localhost through a proxy

    # ---------- backend detection ----------

    def endpoint(self) -> bool:
        """True if the user enabled CDP themselves (Jarvis never enables it)."""
        try:
            r = self._http.get(f"{self.base_url}/json/version", timeout=0.5)
            return r.status_code == 200 and "webSocketDebuggerUrl" in r.json()
        except Exception:
            return False

    def extension_ready(self) -> bool:
        """True if the local bridge has already seen the Chrome extension."""
        try:
            r = self._http.get(f"http://127.0.0.1:{self.bridge_port}/status", timeout=0.5)
            return bool(r.json().get("extension_seen"))
        except Exception:
            return False

    def enable(self) -> bool:
        """Deprecated no-op kept for compatibility; never touches the Chrome profile."""
        return self.endpoint() or self.extension_ready()

    # ---------- extension bridge ----------

    def _check_via_extension(self, sites: list[dict]) -> Optional[list[dict]]:
        result: dict[str, Any] = {
            "done": threading.Event(), "seen": threading.Event(),
            "findings": None, "seen_flag": False,
        }

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass

            def _send(self, obj: dict):
                body = json.dumps(obj).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                if self.path == "/status":
                    self._send({"extension_seen": result["seen_flag"]})
                elif self.path == "/poll":
                    result["seen_flag"] = True
                    result["seen"].set()
                    self._send({"task": "check", "sites": sites})
                else:
                    self._send({"task": None})

            def do_POST(self):
                if self.path == "/result":
                    try:
                        length = int(self.headers.get("Content-Length", "0"))
                        payload = json.loads(self.rfile.read(length).decode("utf-8"))
                        result["findings"] = payload.get("findings", [])
                    except Exception:
                        pass
                    self._send({"ok": True})
                    result["done"].set()
                else:
                    self._send({"ok": False})

        try:
            server = ThreadingHTTPServer(("127.0.0.1", self.bridge_port), Handler)
        except OSError:
            return None
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            # Quick detection so a missing extension doesn't stall for 25 s.
            if not result["seen"].wait(timeout=6.0):
                return None
            result["done"].wait(timeout=self.timeout)
            return result["findings"] if result["findings"] is not None else None
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    # ---------- optional CDP backend ----------

    def tabs(self) -> list[dict]:
        try:
            r = self._http.get(f"{self.base_url}/json/list", timeout=0.8)
            return [t for t in r.json() if t.get("type") == "page" and t.get("webSocketDebuggerUrl")]
        except Exception:
            return []

    def new_tab(self, url: str) -> Optional[dict]:
        try:
            r = self._http.put(f"{self.base_url}/json/new?{urllib.parse.quote(url, safe='')}", timeout=5)
            if r.status_code == 200:
                return r.json()
        except Exception:
            pass
        return None

    def close_tab(self, tab_id: str) -> None:
        try:
            self._http.get(f"{self.base_url}/json/close/{tab_id}", timeout=3)
        except Exception:
            pass

    def evaluate(self, ws_url: str, expression: str) -> Optional[dict]:
        try:
            from websockets.sync.client import connect

            with connect(ws_url, open_timeout=5, close_timeout=2) as ws:
                ws.send(json.dumps({
                    "id": 1,
                    "method": "Runtime.evaluate",
                    "params": {"expression": expression, "returnByValue": True, "awaitPromise": True},
                }))
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    try:
                        msg = json.loads(ws.recv(timeout=max(0.1, deadline - time.monotonic())))
                    except Exception:
                        break
                    if msg.get("id") == 1:
                        val = msg.get("result", {}).get("result", {}).get("value")
                        return val if isinstance(val, dict) else None
        except Exception:
            return None
        return None

    def profile_messenger_origins(self) -> list[str]:
        """Origins present in Chrome Local Storage / History (no cookies read)."""
        default = os.path.join(_user_data_dir(), "Default")
        origins: set[str] = set()
        for sub in (r"Local Storage\leveldb", r"Session Storage\leveldb"):
            folder = os.path.join(default, sub)
            if not os.path.isdir(folder):
                continue
            for fn in os.listdir(folder):
                try:
                    with open(os.path.join(folder, fn), "rb") as f:
                        text = f.read().decode("latin1")
                    origins.update(re.findall(r"https?://[a-zA-Z0-9._/-]+", text))
                except Exception:
                    pass
        history = os.path.join(default, "History")
        if os.path.exists(history):
            try:
                with open(history, "rb") as f:
                    text = f.read().decode("latin1")
                origins.update(re.findall(r"https?://[a-zA-Z0-9._/-]+", text))
            except Exception:
                pass
        names = []
        for url in origins:
            site = _match_site(url)
            if site and site["name"] not in names:
                names.append(site["name"])
        return names

    def known_messengers(self) -> list[str]:
        names = []
        for tab in self.tabs():
            site = _match_site(tab.get("url", ""))
            if site and site["name"] not in names:
                names.append(site["name"])
        for name in self.profile_messenger_origins():
            if name not in names:
                names.append(name)
        return names

    def _wait_ready(self, tab: dict, max_wait: float = 8.0) -> None:
        deadline = time.monotonic() + max_wait
        while time.monotonic() < deadline:
            state = self.evaluate(tab.get("webSocketDebuggerUrl", ""), READY_JS)
            if state and (state.get("title") or state.get("len", 0) > 150):
                return
            time.sleep(0.5)

    def _inspect_tab(self, tab: dict, site: dict) -> dict:
        data = self.evaluate(tab.get("webSocketDebuggerUrl", ""), EXTRACT_JS) or {}
        title = str(data.get("title") or "")
        url = str(data.get("url") or tab.get("url") or "")
        body = str(data.get("body") or "")
        rows = [str(r).strip() for r in data.get("rows", []) if str(r).strip()]
        unread = int(data.get("unread") or 0)
        logged_in = not (
            "/login" in url.lower()
            or "/signin" in url.lower()
            or (LOGIN_HINTS.search(body[:400]) and not rows)
        )
        return {
            "name": site["name"],
            "url": url,
            "title": title,
            "logged_in": logged_in,
            "unread": unread,
            "items": rows[:8],
            "body": body[:700],
            "note": "" if logged_in else "not logged in / login screen",
        }

    def _check_via_cdp(self, sites: list[dict]) -> list[dict]:
        tabs = self.tabs()
        findings: list[dict] = []
        for site in sites:
            existing = next((t for t in tabs if _match_site(t.get("url", "")) is site), None)
            opened = None
            try:
                if existing is None:
                    opened = self.new_tab(site["url"])
                    if opened is None:
                        findings.append({
                            "name": site["name"], "logged_in": False, "unread": 0,
                            "items": [], "note": "could not open tab",
                        })
                        continue
                    self._wait_ready(opened)
                    tab = opened
                else:
                    tab = existing
                findings.append(self._inspect_tab(tab, site))
            except Exception as exc:
                findings.append({
                    "name": site["name"], "logged_in": False, "unread": 0,
                    "items": [], "note": str(exc),
                })
            finally:
                if opened and opened.get("id"):
                    self.close_tab(opened["id"])
        return findings

    # ---------- public API ----------

    def check(self, targets: Optional[list[str]] = None, max_sites: int = 6) -> list[dict]:
        """Check unread activity in known or requested messengers."""
        known = self.known_messengers()
        if targets:
            wanted = {re.sub(r"[^a-z0-9]", "", str(t).lower()) for t in targets}
            sites = [
                s for s in MESSENGER_SITES
                if re.sub(r"[^a-z0-9]", "", s["name"].lower()) in wanted
                or any(re.sub(r"[^a-z0-9]", "", d.lower()) in wanted for d in s["domains"])
            ]
            if not sites:
                sites = [s for s in MESSENGER_SITES if s["name"] in known]
        else:
            sites = [s for s in MESSENGER_SITES if s["name"] in known]
        sites = sites[:max_sites]

        if self.endpoint():
            return self._check_via_cdp(sites)
        findings = self._check_via_extension(sites)
        if findings is None:
            raise ExtensionMissing("Jarvis Chrome extension not installed or Chrome is not running")
        return findings
