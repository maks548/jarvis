"""Optional local AI reasoning layer backed by Ollama (small model, offline)."""

from __future__ import annotations

import json
import re
import time
from typing import Any, Optional

import requests

PLAN_SYSTEM = """Jesteś warstwą rozumowania asystenta Jarvis (Windows, PL/EN).
Zwróć TYLKO JSON: {"action":"...","command":"...","targets":[]}. Bez reply i bez wyjaśnień.

Akcje:
- check_messengers: sprawdzenie wiadomości, czatów, komunikatorów lub powiadomień w Chrome. targets = podane nazwy (np. ["discord"]) lub [].
- canonical: komenda dla PC. command = krótka komenda po angielsku: "open notepad", "close chrome", "set volume to 40", "mute", "take a screenshot", "set a timer for 5 minutes", "pause music", "search for <temat>", "go to youtube", "what time is it", "calculate 25 times 4", "read clipboard".
- chat: rozmowa / ogólne pytanie bez działania na PC (wtedy dodaj krótkie "reply" w języku użytkownika).
- unknown: nie do wykonania.

Zasady:
- Wiadomości/czaty/komunikatory/powiadomienia zawsze -> check_messengers, nigdy open.
- Aktualne informacje (pogoda, newsy, ceny) -> canonical "search for ...", nigdy nie zmyślaj faktów w chat.
- Nie wymyślaj innych akcji.

Przykłady:
"sprawdź komunikatory" -> {"action":"check_messengers","command":"","targets":[]}
"co tam u mnie w whatsappie i discordzie" -> {"action":"check_messengers","command":"","targets":["whatsapp","discord"]}
"zanim wyjdę wycisz dźwięk" -> {"action":"canonical","command":"mute","targets":[]}
"wrzuć mi screen" -> {"action":"canonical","command":"take a screenshot","targets":[]}
"jaka jest pogoda w Warszawie" -> {"action":"canonical","command":"search for weather in Warsaw","targets":[]}"""


def _extract_json(raw: str) -> Optional[dict]:
    raw = raw.strip()
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.IGNORECASE)
    try:
        obj = json.loads(raw)
        return obj if isinstance(obj, dict) else None
    except Exception:
        pass
    m = re.search(r"\{.*\}", raw, re.DOTALL)
    if m:
        try:
            obj = json.loads(m.group(0))
            return obj if isinstance(obj, dict) else None
        except Exception:
            pass
    return None


class AIReasoner:
    """Small local model (Ollama) for intent planning and natural summaries."""

    def __init__(self, config: dict):
        cfg = config.get("ai", {})
        self.config = config
        self.enabled = bool(cfg.get("enabled", True))
        self.base_url = str(cfg.get("base_url", "http://127.0.0.1:11434")).rstrip("/")
        self.model = str(cfg.get("model", "qwen3.5:2b"))
        self.timeout = float(cfg.get("timeout", 25))
        self._available: Optional[bool] = None
        self._checked_at = 0.0

    def available(self) -> bool:
        if not self.enabled:
            return False
        now = time.monotonic()
        if self._available is None or now - self._checked_at > 20:
            try:
                resp = requests.get(f"{self.base_url}/api/tags", timeout=2)
                names = [m.get("name", "") for m in resp.json().get("models", [])]
                self._available = any(
                    n == self.model or n.startswith(self.model + ":") for n in names
                )
            except Exception:
                self._available = False
            self._checked_at = now
        return self._available

    def chat(
        self,
        prompt: str,
        system: Optional[str] = None,
        json_mode: bool = False,
        max_tokens: int = 180,
        temperature: float = 0.2,
    ) -> Optional[str]:
        if not self.available():
            return None
        messages = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "stream": False,
            "think": False,
            "options": {"temperature": temperature, "num_predict": max_tokens},
        }
        if json_mode:
            payload["format"] = "json"
        try:
            resp = requests.post(f"{self.base_url}/api/chat", json=payload, timeout=self.timeout)
            resp.raise_for_status()
            return (resp.json().get("message", {}).get("content") or "").strip() or None
        except Exception:
            return None

    def plan_intent(self, text: str) -> Optional[dict]:
        """Translate free-form speech into a structured action."""
        raw = self.chat(
            f"Użytkownik: {text}",
            system=PLAN_SYSTEM, json_mode=True, max_tokens=120, temperature=0.0,
        )
        if not raw:
            return None
        return _extract_json(raw)

    def summarize(self, findings: list[dict], language: str = "pl") -> str:
        """Turn structured messenger results into a short, natural spoken reply."""
        compact = []
        for f in findings:
            compact.append({
                "name": f.get("name"),
                "logged_in": f.get("logged_in"),
                "unread": f.get("unread", 0),
                "items": f.get("items", [])[:8],
                "body": (f.get("body") or "")[:500],
                "note": f.get("note", ""),
            })
        lang = "polski" if language.lower().startswith("pl") else "English"
        prompt = (
            f"Podsumuj wyniki sprawdzenia komunikatorów w 1-3 krótkich zdaniach po {lang}, "
            "żeby można było to odczytać na głos. Nie wymyślaj wiadomości, których nie ma w danych. "
            "Jeśli nic nie ma nieprzeczytanego, powiedz to wprost.\n"
            + json.dumps(compact, ensure_ascii=False)
        )
        reply = self.chat(
            prompt,
            system="Jesteś zwięzłym asystentem głosowym. Odpowiadaj tylko treścią do przeczytania na głos, bez list i markdown.",
            max_tokens=160,
        )
        return reply or self._fallback_summary(findings, language)

    @staticmethod
    def _fallback_summary(findings: list[dict], language: str) -> str:
        pl = language.lower().startswith("pl")
        active = [f for f in findings if f.get("logged_in")]
        unread = [(f["name"], f.get("unread", 0)) for f in active if f.get("unread", 0)]
        if pl:
            if not active:
                return "Nie znalazłem zalogowanych komunikatorów w Chrome."
            if not unread:
                return f"Sprawdziłem {', '.join(f['name'] for f in active)}. Nie ma nowych nieprzeczytanych wiadomości."
            return "Nowe wiadomości: " + ", ".join(f"{n}: {c}" for n, c in unread) + "."
        if not active:
            return "I couldn't find any logged-in messengers in Chrome."
        if not unread:
            return f"Checked {', '.join(f['name'] for f in active)}. No unread messages."
        return "Unread messages: " + ", ".join(f"{n}: {c}" for n, c in unread) + "."
