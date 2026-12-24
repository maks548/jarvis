"""Intent parsing and command dispatch."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable, Optional


def clean_text(text: str) -> str:
    t = text.lower().strip()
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

    def register(self, command_id: str, patterns: list[str], handler: Callable,
                 help_text: str, priority: int = 0) -> None:
        compiled = [re.compile(p, re.IGNORECASE) for p in patterns]
        self.commands.append(Command(command_id, compiled, handler, help_text, priority))
        self.commands.sort(key=lambda c: -c.priority)

    def strip_wake_word(self, text: str) -> Optional[str]:
        words = [w.lower().strip() for w in self.config.get("wake_words", ["jarvis"])]
        t = clean_text(text)
        for word in sorted(words, key=len, reverse=True):
            w = clean_text(word)
            if t == w:
                return ""
            if t.startswith(w + " ") or t.startswith(w + ", "):
                return t[len(w):].lstrip(" ,").strip()
        if self.config.get("require_wake_word", False):
            return None
        return t

    def find_match(self, text: str) -> tuple[Command, re.Match] | None:
        for cmd in self.commands:
            for pattern in cmd.patterns:
                m = pattern.fullmatch(text)
                if m:
                    return cmd, m
        return None

    def handle(self, raw_text: str) -> bool:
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
            if re.fullmatch(r"(yes|yeah|yep|sure|confirm|ok|okay|do it|tak|pewnie|zgoda)", text):
                action()
                return True
            if re.fullmatch(r"(no|nope|cancel|nevermind|never mind|abort|nie|anuluj)", text):
                return True

        match = self.find_match(text)
        if match:
            cmd, m = match
            cmd.handler(m, text)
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
