"""Jarvis command handlers: apps, web, volume, windows, system, timers, clipboard and more."""

from __future__ import annotations

import ast
import ctypes
import datetime
import json
import logging
import operator
import os
import re
import subprocess
import threading
import time
import webbrowser
from pathlib import Path
from urllib.parse import quote_plus, urlparse

import psutil
import pyautogui

from .ai import AIReasoner
from .apps import AppResolver
from .audio import SpeechEngine
from .brain import Brain, clean_text
from .messengers import ChromeBridge

pyautogui.FAILSAFE = True
pyautogui.PAUSE = 0.05

VK_MEDIA_NEXT = 0xB0
VK_MEDIA_PREV = 0xB1
VK_MEDIA_STOP = 0xB2
VK_MEDIA_PLAY_PAUSE = 0xB3
KEYEVENTF_KEYUP = 0x0002

CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002


def _media_key(vk: int) -> None:
    ctypes.windll.user32.keybd_event(vk, 0, 0, 0)
    ctypes.windll.user32.keybd_event(vk, 0, KEYEVENTF_KEYUP, 0)


def _clipboard_api():
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    kernel32.GlobalAlloc.argtypes = [ctypes.c_uint, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    user32.GetClipboardData.argtypes = [ctypes.c_uint]
    user32.GetClipboardData.restype = ctypes.c_void_p
    user32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
    return user32, kernel32


def _get_clipboard() -> str:
    user32, kernel32 = _clipboard_api()
    if not user32.OpenClipboard(None):
        return ""
    try:
        handle = user32.GetClipboardData(CF_UNICODETEXT)
        if not handle:
            return ""
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            return ""
        try:
            return ctypes.wstring_at(ptr)
        finally:
            kernel32.GlobalUnlock(handle)
    finally:
        user32.CloseClipboard()


def _set_clipboard(text: str) -> None:
    user32, kernel32 = _clipboard_api()
    for _ in range(5):
        if user32.OpenClipboard(None):
            break
        time.sleep(0.1)
    else:
        raise OSError("Could not open clipboard")
    try:
        user32.EmptyClipboard()
        size = (len(text) + 1) * ctypes.sizeof(ctypes.c_wchar)
        handle = kernel32.GlobalAlloc(GMEM_MOVEABLE, size)
        if not handle:
            raise OSError("Could not allocate clipboard memory")
        ptr = kernel32.GlobalLock(handle)
        ctypes.memmove(ptr, ctypes.c_wchar_p(text), size)
        kernel32.GlobalUnlock(handle)
        if not user32.SetClipboardData(CF_UNICODETEXT, handle):
            kernel32.GlobalFree(handle)
            raise OSError("Could not set clipboard data")
    finally:
        user32.CloseClipboard()


def _volume_control():
    from comtypes import CLSCTX_ALL
    from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume

    devices = AudioUtilities.GetSpeakers()
    if hasattr(devices, "EndpointVolume"):
        return devices.EndpointVolume
    interface = devices.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
    return interface.QueryInterface(IAudioEndpointVolume)


_SAFE_OPS = {
    ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
    ast.Div: operator.truediv, ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod, ast.Pow: operator.pow,
    ast.UAdd: operator.pos, ast.USub: operator.neg,
}


def _safe_eval(expr: str) -> float:
    def _eval(node):
        if isinstance(node, ast.Expression):
            return _eval(node.body)
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)):
            return float(node.value)
        if isinstance(node, ast.BinOp) and type(node.op) in _SAFE_OPS:
            return _SAFE_OPS[type(node.op)](_eval(node.left), _eval(node.right))
        if isinstance(node, ast.UnaryOp) and type(node.op) in _SAFE_OPS:
            return _SAFE_OPS[type(node.op)](_eval(node.operand))
        raise ValueError("Unsupported expression")

    return _eval(ast.parse(expr, mode="eval"))


class Assistant:
    def __init__(self, config: dict, speech: SpeechEngine, log_path: Path):
        self.config = config
        self.speech = speech
        self.resolver = AppResolver(config)
        self.brain = Brain(config)
        self.running = True
        self.last_reply = ""
        self.log_path = log_path
        self.logger = logging.getLogger("jarvis")
        self.ai = AIReasoner(config)
        self.chrome = ChromeBridge(config)
        self.last_user_language = config.get("language", "en-US")
        self.brain.ai = self.ai
        self.brain.ai_dispatcher = self.execute_ai_intent
        self._register_commands()

    # ---------- output helpers ----------

    def log(self, message: str) -> None:
        self.logger.info(message)

    def _detect_language(self, text: str) -> str:
        """Best-effort language hint so replies match the user's phrasing."""
        if any(ch in text for ch in "ąćęłńóśźżĄĆĘŁŃÓŚŹŻ"):
            return "pl-PL"
        folded = clean_text(text)
        polish_words = (
            "sprawdz", "komunikator", "wiadomosci", "czaty", "czy mam", "co mam",
            "otworz", "zamknij", "prosze", "jakie", "jaka", "mamy", "godzin",
            "dzisiaj", "data", "nowe", "nieprzeczytane", "glosniej", "ciszej",
            "zrób", "zrob", "polski", "po polsku",
        )
        if any(w in folded for w in polish_words):
            return "pl-PL"
        return self.config.get("language", "en-US")

    def handle(self, text: str) -> bool:
        # Give the user a short command window right after any utterance,
        # so a follow-up is never swallowed by background playback.
        self.speech.open_command_window()
        self.last_user_language = self._detect_language(text)
        return self.brain.handle(text)

    def execute_ai_intent(self, plan: dict) -> bool:
        """Dispatch a structured intent produced by the local AI model."""
        self.speech.open_command_window()
        action = str(plan.get("action") or "unknown").lower()
        if action == "check_messengers":
            targets = plan.get("targets") or []
            if isinstance(targets, str):
                targets = [targets]
            self._cmd_check_messengers(targets)
            return True
        if action in ("canonical", "command"):
            cmd = str(plan.get("command") or "").strip()
            if cmd:
                return self.brain.handle(cmd, use_ai=False)
            return False
        if action == "chat":
            reply = str(plan.get("reply") or "").strip()
            if reply:
                self.reply(reply)
                return True
        return False

    def would_handle(self, text: str) -> bool:
        """True if this is a confident command (used to decide pl-PL STT fallback)."""
        cleaned = self.brain.strip_wake_word(text)
        if not cleaned:
            return False
        match = self.brain.find_match(cleaned)
        if not match:
            return False
        cmd, m = match
        if cmd.command_id in ("open", "close", "focus", "minimize_window"):
            payload = self._first_group(m, "")
            return bool(
                self.resolver.resolve(payload)
                or self.resolver.find_executable(payload)
                or os.path.exists(os.path.expanduser(payload))
                or self.resolver._find_window(payload)
            )
        return True

    def transcribe_best(self, pcm: bytes) -> str | None:
        """Transcribe with automatic secondary-language retry for uncertain commands."""
        text = self.speech.transcribe(pcm)
        fallback = self.config.get("fallback_language")
        if fallback and fallback.lower() != self.config.get("language", "").lower() and (
            not text or not self.would_handle(text)
        ):
            alt = self.speech.transcribe(pcm, language=fallback)
            if alt and (not text or not self.would_handle(text)):
                return alt
        return text

    def reply(self, text: str, speak: bool = True) -> None:
        self.last_reply = text
        stamp = datetime.datetime.now().strftime("%H:%M:%S")
        print(f"[{stamp}] Jarvis: {text}", flush=True)
        self.log(f"Jarvis: {text}")
        if speak:
            self.speech.speak(text)

    @staticmethod
    def _first_group(m, default=None):
        return next((g for g in m.groups() if g is not None), default)

    def _confirm(self, message: str, action) -> None:
        if not self.config.get("confirm_destructive", True):
            action()
            return
        self.reply(message)
        self.brain.pending = (message, action)

    # ---------- command registration ----------

    def _register_commands(self):
        b = self.brain

        b.register("goodbye", [
            r"(goodbye|bye bye|bye|stop listening|go to sleep|shut down jarvis)(?: [a-z0-9]{1,15})?",
            r"(exit|quit|turn off)(?: jarvis)?",
            r"(do widzenia|do zobaczenia|pa|wyjdź|wyjdz|zakończ|zakoncz|koniec|do jutra|na razie)(?: [a-z0-9]{1,15})?",
        ], lambda m, t: self._cmd_goodbye(), "say 'goodbye' to quit", 80)

        b.register("help", [
            r"(help|what can you do|list commands|show commands|commands)",
            r"(pomoc|co umiesz|jakie masz komendy|pokaż komendy|pokaz komendy)",
        ], lambda m, t: self._cmd_help(), "say 'help' to list commands", 70)

        b.register("silence", [
            r"(be quiet|stop talking|silent mode|turn off (your )?voice|mute yourself)",
        ], lambda m, t: (setattr(self.speech, "no_speak", True), self.reply("Voice output off. Say 'speak again' to turn it back on.", speak=False)),
            "say 'be quiet' to mute Jarvis's voice", 70)

        b.register("speak_again", [
            r"(speak again|turn (your )?voice back on|unmute yourself|talk again)",
        ], lambda m, t: (setattr(self.speech, "no_speak", False), self.reply("Voice output back on.")),
            "", 70)

        b.register("repeat", [
            r"(repeat that|say that again)",
        ], lambda m, t: self.reply(self.last_reply or "I have nothing to repeat."), "", 70)

        b.register("time", [
            r"(what(?: s| is)? (?:the )?time(?: is it)?|tell me the time|current time|time please|podaj godzine)",
            r"(która godzina|ktora godzina|jaka jest godzina|powiedz godzin[ęe]|co za godzina|która jest godzina|ile jest godzin)",
        ], lambda m, t: self._cmd_time(), "say 'what time is it'", 60)

        b.register("date", [
            r"(what(?: s| is)? (?:the )?(?:date|day)(?: is it| today)?|today(?: s)? date|tell me the date|what day is today)",
            r"(jaka jest data|jaka data|dzisiejsza data|jaki jest dzisiaj dzie[ńn]|jaki dzien|jaki jest dzisiejszy dzien|jakiego dnia jest dzisiaj)",
        ], lambda m, t: self._cmd_date(), "say 'what date is it'", 60)

        b.register("check_messengers", [
            r"(?:check|read|show|look at|inspect|sprawd[źz]|zajrzyj do|przeczytaj|podsumuj)(?: .{0,50})?(?:komunikator(?:y|ow)?|messenger(?:s)?|whatsapp|discord|slack|telegram|instagram|wiadomosci|messages|chats|czaty|powiadomienia|notifications)",
            r"(?:jakie|czy mam|ile mam|co mam)(?: .{0,40})?(?:nieprzeczytan|now|unread)(?: .{0,40})?(?:wiadomosci|messages|komunikator|messenger|chrome)?",
            r"(?:sprawd[źz]|check|przejrzyj) (?:moje |my )?(?:komunikatory|messengers|czaty|chats|wiadomosci|messages)(?: w chrome| in chrome)?",
        ], lambda m, t: self._cmd_check_messengers(),
            "say 'check my messengers' or 'sprawdź komunikatory'", 65)

        b.register("system_status", [
            r"(system status|system info(rmation)?|status report|diagnostics|how( s| is)? (my )?(pc|computer) doing)",
            r"(stan systemu|status systemu|informacje o systemie|jak działa komputer|jak dziala komputer)",
        ], lambda m, t: self._cmd_system_status(), "say 'system status'", 60)

        b.register("battery", [
            r"(battery( status| level| percent(age)?)?|how much battery( is left)?)",
            r"(bateria|stan baterii|poziom baterii|ile baterii|ile zostało baterii|ile zostalo baterii)",
        ], lambda m, t: self._cmd_battery(), "say 'battery status'", 60)

        b.register("wake", [
            r"(wake up|are you there|hello jarvis|hello|hi jarvis)",
        ], lambda m, t: self.reply("I'm here. How can I help?"), "", 55)

        b.register("minimize_all", [
            r"(minimize all|minimize everything|show desktop|clear the desktop)",
            r"(pokaż pulpit|pokaz pulpit|zminimalizuj wszystko|pokaż ekran)",
        ], lambda m, t: (pyautogui.hotkey("win", "d"), self.reply("Desktop shown.")),
            "say 'show desktop'", 50)

        b.register("lock", [
            r"(lock( the)? (pc|computer|screen|workstation)?|lock workstation)",
            r"(zablokuj (komputer|ekran|pc|stację)|zablokuj)",
        ], lambda m, t: (ctypes.windll.user32.LockWorkStation(), self.reply("Locking the screen.", speak=False)),
            "say 'lock pc'", 50)

        b.register("sleep_pc", [
            r"(put( the)? (pc|computer) to sleep|sleep( the)? (pc|computer)|hibernate( the)? (pc|computer)?)",
        ], lambda m, t: self._confirm("Putting the computer to sleep. Are you sure?", lambda: (
            self.reply("Going to sleep."),
            subprocess.run(["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"], check=False),
        )), "say 'put pc to sleep'", 50)

        b.register("shutdown_pc", [
            r"(shut\s?down|restart|reboot)( the)? (pc|computer|system)?",
            r"(turn off|power off|zamknij|wyłącz|wylacz|zrestartuj|uruchom ponownie)( the)? (pc|computer|komputer|system)",
        ], lambda m, t: self._cmd_power(
            "restart" if "restart" in t or "reboot" in t or "zrestartuj" in t or "ponownie" in t else "shutdown"
        ), "say 'shut down pc' or 'restart pc'", 50)

        b.register("volume_set", [
            r"(?:set |change )?volume(?: level)? to (\d{1,3})(?: percent|%)?",
            r"(?:ustaw |zmien )?(?:głośność|glosnosc|dźwięk|dzwiek)(?: na)? (\d{1,3})(?: procent|%)?",
        ], lambda m, t: self._cmd_volume_set(int(m.group(1))), "say 'set volume to 50'", 45)

        b.register("volume_up", [
            r"(?:volume up|turn (?:the )?volume up|louder|increase volume|make (?:it )?louder)(?: by (\d{1,3}))?",
            r"(?:głośniej|glosniej|zrób głośniej|zrob glosniej|zwiększ (?:głośność|dźwięk)|zwieksz (?:glosnosc|dzwiek)|podgłośnij|podglosnij)",
        ], lambda m, t: self._cmd_volume_delta(int(self._first_group(m, 10))), "say 'volume up'", 45)

        b.register("volume_down", [
            r"(?:volume down|turn (?:the )?volume down|quieter|lower volume|decrease volume|make (?:it )?quieter)(?: by (\d{1,3}))?",
            r"(?:ciszej|zmniejsz (?:głośność|dźwięk)|zmniejsz (?:glosnosc|dzwiek)|przygłośnij|przyglosnij|ścisz|scisz)",
        ], lambda m, t: self._cmd_volume_delta(-int(self._first_group(m, 10))), "say 'volume down'", 45)

        b.register("mute", [
            r"(mute( (?:the )?(?:sound|audio|speakers|pc|computer))?|silence(?: the)? (?:audio|sound))",
            r"(wycisz(?:yć)?(?: (?:dźwięk|glosnosc|głośność|audio))?|zamknij dźwięk|zamknij glosnosc|wyłącz dźwięk|wylacz dzwiek)",
        ], lambda m, t: self._cmd_mute(True), "say 'mute'", 45)

        b.register("unmute", [
            r"(unmute( (?:the )?(?:sound|audio|speakers|pc|computer))?|turn (?:the )?(?:sound|audio) back on)",
            r"(odcisz(?:yć)?|włącz dźwięk|wlacz dzwiek|włącz głośność|wlacz glosnosc|włącz audio|wlacz audio)",
        ], lambda m, t: self._cmd_mute(False), "say 'unmute'", 45)

        b.register("screenshot", [
            r"(take( a)? screenshot|capture(?: the)? screen|screenshot|take( a)? picture(?: of the screen)?)",
            r"(zrób zrzut ekranu|zrob zrzut ekranu|zrzut ekranu|zrób screenshot|zrob screenshot|zrób zdjęcie ekranu|zrob zdjecie ekranu|zapisz ekran|screen)",
        ], lambda m, t: self._cmd_screenshot(), "say 'take a screenshot'", 45)

        b.register("timer", [
            r"(?:set |start )?(?:a )?timer for (\d+) (second|minute|hour)s?",
            r"(?:set |start )?(?:a )?(\d+) (second|minute|hour) timer",
            r"(?:ustaw|odpal|zaloz)? ?(?:timer|minutnik|licznik)(?: na)? (\d+) (sekund|minut|godzin)(?:y)?",
        ], lambda m, t: self._cmd_timer(
            int(m.group(1)),
            m.group(2).lower(),
            None,
        ), "say 'set a timer for 5 minutes'", 45)

        b.register("alarm", [
            r"(?:set |start |create )?(?:an )?alarm (?:for|at) (\d{1,2})(?::(\d{2}))?\s*(a\.?m\.?|p\.?m\.?)?",
            r"(?:ustaw|zaloz|odpal)? ?budzik na (\d{1,2})(?::(\d{2}))?",
            r"wake me up at (\d{1,2})(?::(\d{2}))?\s*(a\.?m\.?|p\.?m\.?)?",
        ], lambda m, t: self._cmd_alarm(m), "say 'set an alarm for 7:45 am'", 46)

        b.register("reminder", [
            r"remind me(?: to (.+?))? in (\d+) (second|minute|hour)s?",
            r"przypomnij mi(?: (.+?))? za (\d+) (sekund|minut|godzin)",
        ], lambda m, t: self._cmd_timer(
            int(m.group(2)),
            m.group(3).lower(),
            (m.group(1) or "your reminder").strip(),
        ), "say 'remind me to stretch in 10 minutes'", 45)

        b.register("media", [
            r"(pause|resume|play|stop)( the)? (music|audio|video|track|song|playback)?",
            r"(pauza|wstrzymaj|zatrzymaj|odtwarzaj|odtwórz|odtworz|puść|pusc)( muzyk[ęe]| dźwięk| audio| film| piosenk[ęe])?",
            r"(next|skip)( the)? (track|song|video)?",
            r"(następny|nastepny|następna|nastepna)( utwór| utwor| piosenka| film)?",
            r"(previous|last)( the)? (track|song|video)?",
            r"(poprzedni|poprzednia)( utwór| utwor| piosenka| film)?",
        ], lambda m, t: self._cmd_media(m.group(1).lower()), "say 'pause music' or 'next track'", 40)

        b.register("type", [
            r"(?:please )?(?:type|write|dictate) (.+)",
            r"(?:proszę |prosze )?(?:napisz|wpisz|podyktuj) (.+)",
        ], lambda m, t: self._cmd_type(m.group(1)), "say 'type Hello world'", 35)

        b.register("copy", [
            r"(?:please )?copy (.+?) to (the )?clipboard",
            r"(?:please )?copy \"(.+)\"",
            r"skopiuj (.+?) do schowka",
        ], lambda m, t: self._cmd_copy(m.group(1)), "say 'copy ... to clipboard'", 35)

        b.register("read_clipboard", [
            r"(?:read|what( s| is)? on|show) (the )?clipboard",
            r"read (that|it) back",
            r"(?:przeczytaj|pokaż|pokaz|co jest w) (?:schowku|clipboard)",
        ], lambda m, t: self._cmd_read_clipboard(), "say 'read clipboard'", 35)

        b.register("youtube_search", [
            r"(?:play|search(?: for)?|find|look up) (.+?) on youtube",
            r"youtube (.+)",
            r"(?:odtwórz|odtworz|znajdź|znajdz|szukaj) (.+?) na youtube",
        ], lambda m, t: self._cmd_youtube(m.group(1)), "say 'play lo-fi on youtube'", 35)

        b.register("web_search", [
            r"(?:please )?(?:search(?: the web| google)? for|google|look up|search|find on (?:the )?internet|szukaj|wyszukaj|przeszukaj) (.+)",
            r"(?:po|w) google (.+)",
        ], lambda m, t: self._cmd_search(m.group(1)), "say 'search python tutorials'", 30)

        b.register("visit", [
            r"(?:go to|visit|navigate to|open website|przejdź do|przejdz do|odwiedź|odwiedz|wejdź na|wejdz na) (.+)",
        ], lambda m, t: self._cmd_visit(m.group(1)), "say 'go to github'", 30)

        b.register("focus", [
            r"(?:switch to|focus|bring up|activate|przełącz na|przelacz na|pokaz okno|pokaż okno) (.+)",
        ], lambda m, t: self._cmd_focus(m.group(1)), "say 'switch to spotify'", 25)

        b.register("minimize_window", [
            r"minimize (.+)",
            r"zminimalizuj (?:okno )?(.+)",
        ], lambda m, t: self._cmd_minimize(m.group(1)), "say 'minimize discord'", 25)

        b.register("calculate", [
            r"(?:calculate|compute|solve|what(?: s| is)) (.+)",
            r"(?:oblicz|policz|ile to jest|co to jest) (.+)",
        ], lambda m, t: self._cmd_calculate(m.group(1)), "say 'calculate 25 times 4'", -20)

        # Low-priority generic app handlers — understand any installed program
        b.register("open", [
            r"(?:please )?(?:open|launch|start|run|otwórz|otworz|uruchom|odpal|zapuść|zapusc|włącz|wlacz) (.+)",
        ], lambda m, t: self._cmd_open(m.group(1)), "say 'open spotify' or 'open notepad'", -100)

        b.register("close", [
            r"(?:please )?(?:close|kill|quit|exit|terminate|zamknij|zakończ|zakoncz|wyłącz|wylacz|zabij) (.+)",
        ], lambda m, t: self._cmd_close(m.group(1)), "say 'close discord'", -100)

    # ---------- handlers ----------

    def _cmd_goodbye(self):
        self.reply("Goodbye. I'll be here when you need me.")
        self.running = False

    def _cmd_help(self):
        self.reply("Here is what I can do. " + ". ".join(self.brain.help_lines()) + ".", speak=False)
        print("\n  Examples:")
        for line in self.brain.help_lines():
            print("   -", line)
        self.speech.speak("I can open and close apps, search the web, control volume, take screenshots, set timers, and more. Try saying open notepad.")

    def _cmd_check_messengers(self, targets=None):
        from .messengers import ExtensionMissing

        pl = self.last_user_language.lower().startswith("pl")
        known = self.chrome.known_messengers()
        self.log(f"Known Chrome messengers: {known}")
        self.reply("Sprawdzam komunikatory..." if pl else "Checking your messengers...")
        try:
            findings = self.chrome.check(targets)
        except ExtensionMissing:
            setup = (
                "Nie mam jeszcze dostępu do kart Chrome. Jednorazowo wczytaj rozszerzenie Jarvis: "
                "otwórz chrome://extensions, włącz Tryb dewelopera, kliknij 'Wczytaj rozpakowane' "
                "i wskaż folder C:\\Users\\Maksymilian\\Jarvis\\chrome_extension. "
                "Nie zmienia to profilu ani nie wylogowuje z kont."
                if pl else
                "I can't read your Chrome tabs yet. One-time setup: open chrome://extensions, "
                "enable Developer mode, click 'Load unpacked' and select "
                "C:\\Users\\Maksymilian\\Jarvis\\chrome_extension. This does not change your Chrome profile."
            )
            self.log(setup)
            self.reply(
                "Zainstaluj najpierw rozszerzenie Jarvis w Chrome — instrukcja jest w oknie."
                if pl else "Please install the Jarvis Chrome extension first — instructions are in the console."
            )
            return
        except Exception as exc:
            self.log(f"Messenger check error: {exc}")
            self.reply("Nie udało się odczytać komunikatorów." if pl else "I couldn't read the messengers.")
            return

        self.log("Messenger findings: " + json.dumps(findings, ensure_ascii=False)[:1200])
        summary = self.ai.summarize(findings, self.last_user_language)
        self.reply(summary)

    def _cmd_time(self):
        now = datetime.datetime.now()
        if self.last_user_language.lower().startswith("pl"):
            self.reply(f"Jest {now.strftime('%H:%M')}.")
        else:
            self.reply(f"It is {now.strftime('%I:%M %p')}.")

    def _cmd_date(self):
        now = datetime.datetime.now()
        if self.last_user_language.lower().startswith("pl"):
            self.reply(f"Dzisiaj jest {now.strftime('%d %B %Y')}.")
        else:
            self.reply(f"Today is {now.strftime('%A, %B %d, %Y')}.")

    def _cmd_system_status(self):
        cpu = psutil.cpu_percent(interval=0.3)
        mem = psutil.virtual_memory()
        disk = psutil.disk_usage("C:\\")
        self.reply(
            f"CPU at {cpu:.0f} percent. Memory at {mem.percent:.0f} percent, "
            f"{mem.available // (1024 ** 3)} gigabytes free. "
            f"C drive {disk.percent:.0f} percent full."
        )

    def _cmd_battery(self):
        bat = psutil.sensors_battery()
        if bat is None:
            self.reply("No battery detected. This looks like a desktop or the battery is unavailable.")
            return
        plugged = "and plugged in" if bat.power_plugged else f"with about {bat.secsleft // 60} minutes left"
        self.reply(f"Battery is at {bat.percent:.0f} percent, {plugged}.")

    def _cmd_power(self, action: str):
        if "restart" in action or "reboot" in action:
            self._confirm("Restarting the computer. Are you sure?", lambda: (
                self.reply("Restarting now."),
                subprocess.run(["shutdown", "/r", "/t", "5"], check=False),
            ))
        else:
            self._confirm("Shutting down the computer. Are you sure?", lambda: (
                self.reply("Shutting down now."),
                subprocess.run(["shutdown", "/s", "/t", "5"], check=False),
            ))

    def _cmd_volume_set(self, percent: int):
        percent = max(0, min(100, percent))
        try:
            vol = _volume_control()
            vol.SetMasterVolumeLevelScalar(percent / 100.0, None)
            self.reply(f"Volume set to {percent} percent.")
        except Exception as exc:
            self.log(f"Volume error: {exc}")
            self.reply("I couldn't adjust the volume on this audio device.")

    def _cmd_volume_delta(self, delta: int):
        try:
            vol = _volume_control()
            current = int(round(vol.GetMasterVolumeLevelScalar() * 100))
            new = max(0, min(100, current + delta))
            vol.SetMasterVolumeLevelScalar(new / 100.0, None)
            self.reply(f"Volume is now {new} percent.")
        except Exception as exc:
            self.log(f"Volume error: {exc}")
            self.reply("I couldn't adjust the volume on this audio device.")

    def _cmd_mute(self, mute: bool):
        try:
            _volume_control().SetMute(1 if mute else 0, None)
            self.reply("Audio muted." if mute else "Audio unmuted.")
        except Exception as exc:
            self.log(f"Mute error: {exc}")
            self.reply("I couldn't change the mute state.")

    def _cmd_screenshot(self):
        folder = Path.home() / "Pictures" / "Jarvis"
        folder.mkdir(parents=True, exist_ok=True)
        name = f"screenshot_{datetime.datetime.now():%Y%m%d_%H%M%S}.png"
        path = folder / name
        try:
            pyautogui.screenshot().save(path)
            self.reply(f"Screenshot saved to {path}.")
        except Exception as exc:
            self.log(f"Screenshot error: {exc}")
            self.reply("I couldn't capture the screen.")

    def _cmd_timer(self, amount: int, unit: str, message: str | None):
        unit = {
            "sekund": "second", "sekunda": "second", "sekundy": "second",
            "minut": "minute", "minuta": "minute", "minuty": "minute",
            "godzin": "hour", "godzina": "hour", "godziny": "hour",
        }.get(unit, unit)
        multiplier = {"second": 1, "minute": 60, "hour": 3600}.get(unit, 60)
        seconds = max(1, amount * multiplier)
        label = message or f"Your {amount} {unit} timer is up."
        self.reply(f"Timer set for {amount} {unit}{'s' if amount != 1 else ''}.")
        timer = threading.Timer(seconds, lambda: self.reply(label))
        timer.daemon = True
        timer.start()

    def _cmd_alarm(self, m):
        hour = int(m.group(1))
        minute = int(m.group(2) or 0)
        meridiem = (m.group(3) or "").replace(".", "").lower()
        if meridiem == "pm" and hour < 12:
            hour += 12
        elif meridiem == "am" and hour == 12:
            hour = 0
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            self.reply("That doesn't look like a valid time.")
            return
        now = datetime.datetime.now()
        target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        while target <= now:
            # Only guess AM/PM when the user didn't specify it.
            target += datetime.timedelta(days=1) if meridiem or hour > 12 else datetime.timedelta(hours=12)
        seconds = max(1, int((target - now).total_seconds()))
        self.reply(f"Alarm set for {target.strftime('%I:%M %p')}.")
        timer = threading.Timer(seconds, lambda: self.reply(f"Alarm! It is {target.strftime('%I:%M %p')}."))
        timer.daemon = True
        timer.start()

    def _cmd_media(self, verb: str):
        verb = {
            "nastepny": "next", "nastepna": "next",
            "poprzedni": "previous", "poprzednia": "previous",
            "pauza": "pause", "wstrzymaj": "pause", "zatrzymaj": "stop",
            "odtwarzaj": "play", "odtworz": "play", "pusc": "play",
        }.get(verb, verb)
        if verb in ("next", "skip"):
            _media_key(VK_MEDIA_NEXT)
            self.reply("Skipping to the next track.")
        elif verb in ("previous", "last"):
            _media_key(VK_MEDIA_PREV)
            self.reply("Going back to the previous track.")
        elif verb == "pause":
            _media_key(VK_MEDIA_PLAY_PAUSE)
            self.reply("Pausing playback.")
        elif verb == "stop":
            _media_key(VK_MEDIA_STOP)
            self.reply("Stopping playback.")
        else:
            _media_key(VK_MEDIA_PLAY_PAUSE)
            self.reply("Playing.")

    def _cmd_type(self, text: str):
        text = text.strip('"')
        try:
            _set_clipboard(text)
            pyautogui.hotkey("ctrl", "v")
            self.reply(f"Typed: {text}", speak=False)
        except Exception as exc:
            self.log(f"Type error: {exc}")
            pyautogui.write(text, interval=0.02)
            self.reply(f"Typed: {text}", speak=False)

    def _cmd_copy(self, text: str):
        try:
            _set_clipboard(text.strip('"'))
            self.reply(f"Copied to clipboard: {text[:60]}")
        except Exception as exc:
            self.log(f"Clipboard error: {exc}")
            self.reply("I couldn't write to the clipboard.")

    def _cmd_read_clipboard(self):
        text = _get_clipboard().strip()
        self.reply(text[:400] if text else "The clipboard is empty.", speak=bool(text))

    def _cmd_youtube(self, query: str):
        url = f"https://www.youtube.com/results?search_query={quote_plus(query.strip())}"
        webbrowser.open(url)
        self.reply(f"Searching YouTube for {query.strip()}.")

    def _cmd_search(self, query: str):
        query = re.sub(r"\s+(on|in) (google|the web|the internet|bing)$", "", query.strip(), flags=re.IGNORECASE)
        url = f"https://www.google.com/search?q={quote_plus(query)}"
        webbrowser.open(url)
        self.reply(f"Searching the web for {query}.")

    def _cmd_visit(self, target: str):
        target = target.strip()
        sites = self.config.get("websites", {})
        for name, url in sites.items():
            if clean_text(name) == clean_text(target) or clean_text(name) in clean_text(target):
                webbrowser.open(url)
                self.reply(f"Opening {name}.")
                return
        if not target.startswith(("http://", "https://")):
            if "." in target and " " not in target:
                target = "https://" + target
            else:
                self._cmd_search(target)
                return
        webbrowser.open(target)
        self.reply(f"Opening {target}.")

    def _cmd_focus(self, name: str):
        if self.resolver.focus_window(name):
            self.reply(f"Switching to {name}.")
        else:
            self.reply(f"I couldn't find an open window for {name}.")

    def _cmd_minimize(self, name: str):
        if self.resolver.minimize_window(name):
            self.reply(f"Minimizing {name}.")
        else:
            self.reply(f"I couldn't find an open window for {name}.")

    def _cmd_calculate(self, expr: str):
        expr = expr.strip().rstrip("=").strip()
        replacements = [
            (r"\bplus\b", "+"), (r"\bminus\b", "-"),
            (r"\btimes\b|\bmultiplied by\b|\brazy\b|\bpomno[zż]one przez\b", "*"),
            (r"\bdivided by\b|\bpodzielone przez\b", "/"),
            (r"\bto the power of\b|\bdo pot[ęe]gi\b", "**"),
            (r"\bsquared\b|\bdo kwadratu\b", "**2"),
            (r"\bpercent of\b|\bprocent z\b", "/100*"),
        ]
        for pattern, repl in replacements:
            expr = re.sub(pattern, repl, expr, flags=re.IGNORECASE)
        expr = re.sub(r"[^0-9+\-*/().% ]", "", expr)
        try:
            result = _safe_eval(expr)
            if isinstance(result, float) and result.is_integer():
                result = int(result)
            self.reply(f"That's {result}.")
        except Exception:
            self.reply("I couldn't calculate that.")

    @staticmethod
    def _clean_app_name(name: str) -> str:
        name = re.sub(r"^(the |my |a |an |moj |moja |to )", "", name.strip(), flags=re.IGNORECASE)
        name = re.sub(
            r"^(folder|file|app|application|program|programu|aplikacj[eę]|plik|katalog)\s+",
            "", name, flags=re.IGNORECASE,
        )
        return name.strip().strip('"').strip("'")

    def _cmd_open(self, name: str):
        name = self._clean_app_name(name)
        if not name:
            return

        # File / folder path
        expanded = os.path.expanduser(name)
        if os.path.exists(expanded):
            try:
                self.resolver.launch(expanded)
                self.reply(f"Opening {name}.")
                return
            except Exception as exc:
                self.log(f"Launch error: {exc}")

        # URL typed directly
        if name.startswith(("http://", "https://", "www.")) or re.fullmatch(r"[\w-]+\.(com|org|net|io|dev|gg|tv|edu)", name):
            target = name if name.startswith(("http://", "https://")) else "https://" + name
            webbrowser.open(target)
            self.reply(f"Opening {name}.")
            return

        # Exact website match takes priority over fuzzy app names (e.g. "open github")
        sites = self.config.get("websites", {})
        clean_name = clean_text(name)
        for site, url in sites.items():
            if clean_text(site) == clean_name:
                webbrowser.open(url)
                self.reply(f"Opening {site}.")
                return

        # Apps (config aliases, Start Menu, installed programs, PATH, fuzzy matches)
        found = self.resolver.resolve(name)
        if found:
            display, target = found
            try:
                self.resolver.launch(target)
                self.reply(f"Opening {display}.")
                return
            except Exception as exc:
                self.log(f"Launch error for {target}: {exc}")
                self.reply(f"I found {display}, but couldn't launch it.")
                return

        # Arbitrary executable name on PATH / in App Paths registry
        exe = self.resolver.find_executable(name)
        if exe:
            try:
                subprocess.Popen([exe], shell=False)
                self.reply(f"Opening {name}.")
                return
            except Exception as exc:
                self.log(f"Direct launch error for {exe}: {exc}")

        # Known websites mentioned inside a longer phrase
        for site, url in sites.items():
            if re.search(rf"(?:^| ){re.escape(clean_text(site))}(?: |$)", clean_name):
                webbrowser.open(url)
                self.reply(f"Opening {site}.")
                return

        suggestions = self.resolver.suggest(name)
        if suggestions:
            self.reply(f"I couldn't find {name}. Did you mean {', '.join(suggestions[:2])}?")
        else:
            self.reply(f"I couldn't find an app called {name}. You can add it under 'apps' in config.json.")

    def _cmd_close(self, name: str):
        name = self._clean_app_name(name)
        closed = self.resolver.close(name)
        if closed:
            self.reply(f"Closing {', '.join(dict.fromkeys(closed))}.")
        else:
            self.reply(f"I couldn't find a running app called {name}.")
