"""Local web interface for JARVIS.

Serves a chat + live terminal UI on 127.0.0.1 only. Uses the exact same
Assistant (commands, AI reasoning, app launching, messengers) as voice mode,
plus a real local PowerShell / CMD console for full PC control.
"""

from __future__ import annotations

import json
import logging
import queue
import subprocess
import sys
import threading
import time
import webbrowser
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

from .actions import Assistant
from .audio import AudioError, SpeechEngine

WEB_DIR = Path(__file__).resolve().parent.parent / "webui"
BASE_DIR = WEB_DIR.parent


class EventBus:
    """Broadcasts Jarvis log lines, chat turns and terminal output to browsers."""

    def __init__(self, maxlen: int = 400):
        self._lock = threading.Lock()
        self._subs: set[queue.Queue] = set()
        self._history: deque[dict] = deque(maxlen=maxlen)

    def publish(self, kind: str, text: str, **extra: Any) -> None:
        item = {"kind": kind, "text": text, "ts": time.strftime("%H:%M:%S")}
        item.update(extra)
        with self._lock:
            self._history.append(item)
            for q in list(self._subs):
                try:
                    q.put_nowait(item)
                except queue.Full:
                    pass

    def subscribe(self) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=500)
        with self._lock:
            for item in self._history:
                try:
                    q.put_nowait(item)
                except queue.Full:
                    break
            self._subs.add(q)
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            self._subs.discard(q)


class BusLogHandler(logging.Handler):
    def __init__(self, bus: EventBus):
        super().__init__()
        self.bus = bus

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.bus.publish("log", record.getMessage())
        except Exception:
            pass


class JarvisServer(ThreadingHTTPServer):
    daemon_threads = True
    # On Windows SO_REUSEADDR lets two servers bind the same port; keep false
    # so a second instance fails loudly instead of splitting requests.
    allow_reuse_address = False

    def __init__(self, address, handler_cls, app: "WebApp"):
        self.app = app
        super().__init__(address, handler_cls)


class WebApp:
    def __init__(self, config: dict, speech: SpeechEngine, assistant: Assistant,
                 log_path: Path, bus: Optional[EventBus] = None):
        self.config = config
        self.speech = speech
        self.assistant = assistant
        self.log_path = log_path
        self.bus = bus or EventBus()
        self.action_lock = threading.RLock()
        self.shell_cwd = str(Path.home())
        self.voice_enabled = bool(config.get("webui", {}).get("voice_enabled", False))
        self.voice_thread: Optional[threading.Thread] = None
        self.host = str(config.get("webui", {}).get("host", "127.0.0.1"))
        self.port = int(config.get("webui", {}).get("port", 8766))
        # Never expose to the network: loopback only.
        self.host = "127.0.0.1" if self.host not in ("127.0.0.1", "localhost", "::1") else self.host

        self._known_cache: tuple[float, list[str]] = (0.0, [])
        self.log_handler = BusLogHandler(self.bus)
        logging.getLogger("jarvis").addHandler(self.log_handler)

    def _known_messengers(self) -> list[str]:
        now = time.monotonic()
        if now - self._known_cache[0] > 10.0:
            self._known_cache = (now, self.assistant.chrome.known_messengers())
        return self._known_cache[1]

    def status(self) -> dict:
        assistant = self.assistant
        return {
            "online": True,
            "voice_enabled": self.voice_enabled,
            "speak": not self.speech.no_speak,
            "mic": self.speech.device_name(),
            "ai_model": assistant.ai.model if assistant.ai.enabled else None,
            "ai_ready": assistant.ai.available(),
            "chrome_extension": assistant.chrome.extension_ready() or assistant.chrome.endpoint(),
            "known_messengers": self._known_messengers(),
            "commands": len(assistant.brain.commands),
            "apps": len(assistant.resolver.index),
            "cwd": self.shell_cwd,
            "url": f"http://{self.host}:{self.port}",
        }

    def run_command(self, text: str) -> dict:
        text = str(text or "").strip()
        if not text:
            return {"ok": False, "reply": ""}
        self.bus.publish("user", text)
        self.assistant.log(f"User (web): {text}")
        with self.action_lock:
            ok = self.assistant.handle(text)
        if not ok:
            pl = self.assistant.last_user_language.lower().startswith("pl")
            msg = (
                "Nie rozpoznałem polecenia. Napisz 'help', żeby zobaczyć listę komend."
                if pl else "I didn't catch that. Type 'help' to see what I can do."
            )
            self.assistant.reply(msg)
            return {"ok": False, "reply": msg}
        return {"ok": True, "reply": self.assistant.last_reply}

    def run_terminal(self, command: str, shell: str = "powershell") -> dict:
        command = str(command or "").strip()
        if not command:
            return {"ok": False}
        prompt = ">" if shell == "powershell" else "C:\\>"
        self.bus.publish("cmd", f"{prompt} {command}")
        cwd = self.shell_cwd
        if not Path(cwd).is_dir():
            cwd = str(Path.home())
            self.shell_cwd = cwd

        try:
            if shell == "cmd":
                full = f'cd /d "{cwd}" && {command} && echo __JARVIS_CWD__ && cd'
                proc = subprocess.run(
                    ["cmd", "/c", full], cwd=cwd, capture_output=True,
                    text=True, encoding="utf-8", errors="replace", timeout=60,
                    creationflags=0x08000000,
                )
                out = (proc.stdout or "") + (proc.stderr or "")
                marker = "__JARVIS_CWD__"
                if marker in out:
                    head, tail = out.rsplit(marker, 1)
                    new_cwd = tail.strip().splitlines()[0].strip() if tail.strip() else cwd
                    if Path(new_cwd).is_dir():
                        self.shell_cwd = new_cwd
                    out = head.rstrip()
            else:
                escaped = cwd.replace("'", "''")
                full = (
                    "$ErrorActionPreference='Continue'; "
                    f"Set-Location -LiteralPath '{escaped}'; "
                    f"{command}; "
                    "Write-Output (\"`n__JARVIS_CWD__\" + (Get-Location).Path)"
                )
                proc = subprocess.run(
                    ["powershell", "-NoProfile", "-Command", full], cwd=cwd,
                    capture_output=True, text=True, encoding="utf-8",
                    errors="replace", timeout=60, creationflags=0x08000000,
                )
                out = (proc.stdout or "") + (proc.stderr or "")
                marker = "__JARVIS_CWD__"
                if marker in out:
                    head, tail = out.rsplit(marker, 1)
                    new_cwd = tail.strip().splitlines()[0].strip() if tail.strip() else cwd
                    if Path(new_cwd).is_dir():
                        self.shell_cwd = new_cwd
                    out = head.rstrip()

            lines = out.splitlines()
            for line in lines[:400]:
                if line.strip():
                    self.bus.publish("out", line)
            if len(lines) > 400:
                self.bus.publish("out", f"... ({len(lines) - 400} more lines omitted)")
            if proc.returncode:
                self.bus.publish("err", f"exit code {proc.returncode}")
            return {"ok": proc.returncode == 0, "cwd": self.shell_cwd}
        except subprocess.TimeoutExpired:
            self.bus.publish("err", "Command timed out after 60 s")
            return {"ok": False, "cwd": self.shell_cwd}
        except Exception as exc:
            self.bus.publish("err", str(exc))
            return {"ok": False, "cwd": self.shell_cwd}

    def set_voice(self, enabled: bool) -> dict:
        self.voice_enabled = bool(enabled)
        if self.voice_enabled and (self.voice_thread is None or not self.voice_thread.is_alive()):
            self.voice_thread = threading.Thread(target=self._voice_loop, daemon=True,
                                                 name="jarvis-voice")
            self.voice_thread.start()
        self.bus.publish("log", f"Voice listening {'ON' if self.voice_enabled else 'OFF'}")
        return {"voice_enabled": self.voice_enabled}

    def _voice_loop(self) -> None:
        while self.voice_enabled and self.assistant.running:
            try:
                pcm = self.speech.record_phrase()
                if not pcm:
                    continue
                text = self.assistant.transcribe_best(pcm)
            except AudioError as exc:
                self.assistant.log(f"Audio error: {exc}")
                time.sleep(1.0)
                continue
            except Exception as exc:
                self.assistant.log(f"Mic error: {exc}")
                time.sleep(0.5)
                continue
            if not text or not self.voice_enabled:
                continue
            self.bus.publish("user", text)
            self.assistant.log(f"User (voice): {text}")
            with self.action_lock:
                ok = self.assistant.handle(text)
            if not ok:
                self.assistant.reply("I didn't catch that. Say 'help' to see what I can do.")


class WebHandler(BaseHTTPRequestHandler):
    server_version = "JarvisLocal/1.0"

    def _allowed_host(self) -> bool:
        host = (self.headers.get("Host") or "").split(":")[0].strip("[]").lower()
        if host not in ("127.0.0.1", "localhost", "::1"):
            return False
        origin = self.headers.get("Origin")
        if origin:
            parsed = urlparse(origin)
            if parsed.hostname not in ("127.0.0.1", "localhost", "::1"):
                return False
        return True

    def _send_json(self, obj: dict, status: int = 200) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, path: Path, content_type: str) -> None:
        try:
            body = path.read_bytes()
        except OSError:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _body(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length", "0"))
            return json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
        except Exception:
            return {}

    def do_GET(self) -> None:
        if not self._allowed_host():
            self.send_error(403, "Localhost only")
            return
        path = urlparse(self.path).path
        app: WebApp = self.server.app

        if path == "/api/events":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            q = app.bus.subscribe()
            try:
                while True:
                    try:
                        item = q.get(timeout=15)
                    except queue.Empty:
                        self.wfile.write(b": keepalive\n\n")
                        self.wfile.flush()
                        continue
                    data = json.dumps(item, ensure_ascii=False).encode("utf-8")
                    self.wfile.write(b"data: " + data + b"\n\n")
                    self.wfile.flush()
            except (OSError, BrokenPipeError, ConnectionResetError):
                pass
            finally:
                app.bus.unsubscribe(q)
            return

        if path == "/api/state":
            self._send_json(app.status())
            return

        if path == "/api/help":
            self._send_json({"commands": app.assistant.brain.help_lines()})
            return

        if path in ("/", "/index.html"):
            self._send_file(WEB_DIR / "index.html", "text/html; charset=utf-8")
            return
        if path == "/app.js":
            self._send_file(WEB_DIR / "app.js", "application/javascript; charset=utf-8")
            return
        if path == "/style.css":
            self._send_file(WEB_DIR / "style.css", "text/css; charset=utf-8")
            return
        self.send_error(404)

    def do_POST(self) -> None:
        if not self._allowed_host():
            self.send_error(403, "Localhost only")
            return
        path = urlparse(self.path).path
        app: WebApp = self.server.app
        body = self._body()

        if path == "/api/command":
            self._send_json(app.run_command(body.get("text", "")))
            return
        if path == "/api/terminal":
            self._send_json(app.run_terminal(body.get("command", ""), body.get("shell", "powershell")))
            return
        if path == "/api/voice":
            self._send_json(app.set_voice(body.get("enabled", False)))
            return
        if path == "/api/speak":
            app.speech.no_speak = not bool(body.get("enabled", True))
            self._send_json({"speak": not app.speech.no_speak})
            return
        self.send_error(404)

    def log_message(self, fmt: str, *args) -> None:
        pass


def create_server(config: dict, speech: SpeechEngine, assistant: Assistant,
                  log_path: Path) -> tuple[JarvisServer, WebApp]:
    app = WebApp(config, speech, assistant, log_path)
    return JarvisServer((app.host, app.port), WebHandler, app), app


def run_webui(config: dict, speech: SpeechEngine, log_path: Path,
              open_browser: bool = True) -> int:
    import json as _json
    assistant = Assistant(config, speech, log_path)
    server, app = create_server(config, speech, assistant, log_path)
    url = f"http://{app.host}:{app.port}"

    logging.getLogger("jarvis").info(f"Web UI started at {url}")
    print(f"\n  JARVIS Web UI: {url}")
    print("  Localhost only — full PC access via Assistant + PowerShell/CMD console.")
    print("  Press Ctrl+C to stop.\n", flush=True)
    if open_browser and config.get("webui", {}).get("open_browser", True):
        try:
            webbrowser.open(url)
        except Exception:
            pass

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n  Shutting down...")
    finally:
        server.shutdown()
        server.server_close()
        logging.getLogger("jarvis").removeHandler(app.log_handler)
    return 0
