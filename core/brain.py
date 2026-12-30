"""Intent parsing and command dispatch."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable, Optional

from .apps import fold

POLITE_START = re.compile(
    r"^(?:(?:please|pls|can you|could you|would you|will you|prosze|mozesz|czy mozesz)[ ,]+)+",
    re.IGNORECASE,
)
POLITE_END = re.compile(
    r"[ ,]+(?:please|pls|for me|dla mnie|prosze|teraz|ok|okay)[ .!?]*$",
    re.IGNORECASE,
)
WAKE_LEAD = re.compile(
    r"^(?:(?:hey|hej|ok|okay|okey|ej)[ ,]+)?jarvis[ ,:]*",
    re.IGNORECASE,
)


def clean_text(text: str) -> str:
    t = fold(text.lower().strip())
    t = t.replace("\u2019", "'").replace("\u2018", "'").replace("'", "")
    t = re.sub(r"[!?]+$", "", t)
    return re.sub(r"\s+", " ", t).strip()


@dataclass
class Command:
    command_id: str
    patterns: list[re.Pattern]
    handler: Callable
    help_text: str
    priority: int = 0


@dataclass
class Brain:
    config: dict
    commands: list[Command] = field(default_factory=list)
    pending: Optional[tuple[str, Callable]] = None
    ai: Optional[object] = None
    ai_dispatcher: Optional[Callable[[dict], bool]] = None

    def register(self, command_id: str, patterns: list[str], handler: Callable,
                 help_text: str, priority: int = 0) -> None:
        compiled = [re.compile(fold(p), re.IGNORECASE) for p in patterns]
        self.commands.append(Command(command_id, compiled, handler, help_text, priority))
        self.commands.sort(key=lambda c: -c.priority)

    def strip_wake_word(self, text: str) -> Optional[str]:
        """Remove wake word and conversational fillers from a spoken phrase."""
        raw = clean_text(text)
        words = [clean_text(w) for w in self.config.get("wake_words", ["jarvis"])]
        wake_found = False
        for word in sorted(words, key=len, reverse=True):
            if not word:
                continue
            if raw == word or raw.startswith(word + " ") or raw.startswith(word + ", "):
                raw = raw[len(word):].lstrip(" ,:").strip()
                wake_found = True
                break
        if not wake_found:
            m = WAKE_LEAD.match(raw)
            if m:
                raw = raw[m.end():].strip()
                wake_found = True
        if self.config.get("require_wake_word", False) and not wake_found:
            return None
        # Polite prefixes/suffixes can stack ("hey jarvis, please open chrome please")
        for _ in range(2):
            raw = POLITE_START.sub("", raw).strip()
            raw = POLITE_END.sub("", raw).strip()
        raw = raw.strip(" ,.:;")
        return raw or ("" if wake_found else None)

    def find_match(self, text: str) -> tuple[Command, re.Match] | None:
        cleaned = self.strip_wake_word(text)
        if cleaned is None:
            return None
        for cmd in self.commands:
            for pattern in cmd.patterns:
                m = pattern.fullmatch(cleaned)
                if m:
                    return cmd, m
        return None

    def handle(self, raw_text: str, use_ai: bool = True) -> bool:
        """Process a phrase. Returns False if it was ignored / not understood."""
        text = self.strip_wake_word(raw_text)
        if text is None:
            return False
        if not text:
            return False

        # Handle pending yes/no confirmation first
        if self.pending is not None:
            prompt, action = self.pending
            self.pending = None
            if re.fullmatch(r"(yes|yeah|yep|sure|confirm|ok|okay|do it|tak|pewnie|zgoda|oczywiscie)", text):
                action()
                return True
            if re.fullmatch(r"(no|nope|cancel|nevermind|never mind|abort|nie|anuluj)", text):
                return True

        match = self.find_match(text)
        if match:
            cmd, m = match
            cmd.handler(m, text)
            return True
        if use_ai and self.ai is not None and self.ai_dispatcher is not None:
            try:
                plan = self.ai.plan_intent(text)
            except Exception:
                plan = None
            if isinstance(plan, dict) and self.ai_dispatcher(plan):
                return True
        return False

    def help_lines(self) -> list[str]:
        seen = set()
        lines = []
        for cmd in self.commands:
            if cmd.help_text and cmd.command_id not in seen:
                seen.add(cmd.command_id)
                lines.append(cmd.help_text)
        return lines
