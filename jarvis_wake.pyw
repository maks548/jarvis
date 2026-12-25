#!/usr/bin/env python3
"""JARVIS Wake Listener - lightweight, offline 'Hey Jarvis' hotword agent.

Runs in the system tray (no console window). Waits for the wake word using a
small local ONNX model (openwakeword), then activates the full voice assistant.
"""

from __future__ import annotations

import ctypes
import json
import logging
import os
import queue
import sys
import threading
import time
from pathlib import Path

import numpy as np
import pystray
import sounddevice as sd
from PIL import Image
from pystray import MenuItem as Item

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))

from core.actions import Assistant
from core.audio import SAMPLE_RATE, AudioError, SpeechEngine

CONFIG_PATH = BASE / "config.json"
LOG_PATH = BASE / "jarvis.log"
ICON_PATH = BASE / "jarvis.ico"
HEARTBEAT_PATH = BASE / "wake_heartbeat"
CHUNK = 1280  # 80 ms at 16 kHz, required by openwakeword
MUTEX_NAME = "Local\\JarvisWakeListener"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    handlers=[logging.FileHandler(LOG_PATH, encoding="utf-8")],
)
log = logging.getLogger("jarvis.wake")


def heartbeat_age() -> float | None:
    """Seconds since the last live listener heartbeat, or None if missing."""
    try:
        return max(0.0, time.time() - HEARTBEAT_PATH.stat().st_mtime)
    except OSError:
        return None


def write_heartbeat() -> None:
    try:
        HEARTBEAT_PATH.write_text(str(time.time()), encoding="ascii")
    except OSError:
        pass


def _create_mutex():
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    handle = kernel32.CreateMutexW(None, False, MUTEX_NAME)
    return handle, ctypes.get_last_error()


def single_instance() -> bool:
    """Allow only one listener, but take over from a stale/frozen one."""
    handle, err = _create_mutex()
    if err != 183:  # ERROR_ALREADY_EXISTS
        return True
    ctypes.windll.kernel32.CloseHandle(handle)

    age = heartbeat_age()
    if age is not None and age < 8.0:
        return False

    # The previous listener is frozen (e.g. after sleep/resume) or crashed.
    # Terminate stale pythonw/python processes running this script.
    log.warning("Stale wake listener detected (heartbeat age=%s), taking over", age)
    try:
        import psutil

        me = os.getpid()
        for proc in psutil.process_iter(["pid", "name", "cmdline"]):
            try:
                if proc.info["pid"] == me:
                    continue
                cmd = " ".join(proc.info["cmdline"] or [])
                if "jarvis_wake.pyw" in cmd and proc.info["name"] in ("pythonw.exe", "python.exe"):
                    proc.terminate()
                    proc.wait(timeout=2)
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.TimeoutExpired):
                pass
    except Exception as exc:
        log.warning("Stale cleanup error: %s", exc)

    time.sleep(0.3)
    handle, err = _create_mutex()
    if err == 183:
        ctypes.windll.kernel32.CloseHandle(handle)
        return False
    write_heartbeat()
    return True


class WakeAgent:
    def __init__(self, config: dict):
        self.config = config
        self.icon = None
        self.paused = False
        self.active = False
        self.stop_event = False
        self.state_text = "Czeka na 'Hey Jarvis'"
        self.speech = SpeechEngine(config)
        self.assistant = Assistant(config, self.speech, LOG_PATH)

        from openwakeword.model import Model

        self.model = Model(
            wakeword_models=["hey_jarvis_v0.1"],
            inference_framework="onnx",
        )
        self.threshold = float(config.get("wake_threshold", 0.5))
        self.active_timeout = float(config.get("active_timeout", 25.0))
        self.cooldown = 0.0
        self.manual_activate = False

    def _set_state(self, text: str) -> None:
        self.state_text = text
        if self.icon:
            self.icon.title = f"JARVIS — {text}"
            self.icon.update_menu()

    def _stream(self, q: queue.Queue):
        return self.speech.open_input_stream(
            blocksize=CHUNK,
            samplerate=SAMPLE_RATE,
            channels=1,
            callback=lambda indata, frames, t, status: q.put(indata.copy()),
        )

    def _open_stream(self, q: queue.Queue):
        try:
            stream = self._stream(q)
            stream.start()
            log.info("Microphone active: %s", self.speech.device_name())
            return stream
        except Exception as exc:
            log.error("Microphone error: %s", exc)
            self._set_state(f"Błąd mikrofonu: {exc}")
            return None

    # ---------- standby: offline hotword detection ----------

    def standby_loop(self) -> None:
        q: queue.Queue = queue.Queue()
        stream = self._open_stream(q)
        consecutive = 0
        last_block = time.monotonic()
        log.info("Wake listener started (threshold=%.2f, mic=%s)", self.threshold, self.speech.device_name())
        self._set_state("Czeka na 'Hey Jarvis'" if stream else "Oczekiwanie na mikrofon...")

        try:
            while not self.stop_event:
                if self.paused:
                    time.sleep(0.2)
                    last_block = time.monotonic()
                    continue
                if self.manual_activate:
                    self.manual_activate = False
                    if stream is not None:
                        stream = self._activate(stream, q)
                        last_block = time.monotonic()
                    continue

                # Microphone missing (e.g. Bluetooth still connecting at login): keep retrying.
                if stream is None:
                    stream = self._open_stream(q)
                    if stream is None:
                        time.sleep(2.0)
                        continue
                    self.model.reset()
                    while not q.empty():
                        q.get_nowait()
                    last_block = time.monotonic()
                    self._set_state("Czeka na 'Hey Jarvis'")
                    log.info("Microphone recovered (mic=%s)", self.speech.device_name())

                # Watchdog: PortAudio stops delivering audio after sleep/resume or BT dropout.
                stalled = time.monotonic() - last_block
                if stalled > 2.0:
                    log.warning("Audio stream stalled (%.1fs), reopening", stalled)
                    try:
                        stream.close()
                    except Exception:
                        pass
                    stream = None
                    self.model.reset()
                    while not q.empty():
                        q.get_nowait()
                    self.speech.select_best_device(max_probes=3)
                    self._set_state("Oczekiwanie na mikrofon...")
                    continue

                try:
                    block = q.get(timeout=0.2)
                except queue.Empty:
                    continue
                last_block = time.monotonic()
                if block.shape[0] != CHUNK:
                    continue
                if self.speech.is_output_busy():
                    # Don't listen (or pick up headset echo) while PC audio is playing.
                    self.model.reset()
                    consecutive = 0
                    continue
                score = float(self.model.predict(block.reshape(-1))["hey_jarvis_v0.1"])
                if score >= self.threshold:
                    consecutive += 1
                    if consecutive >= 2 and time.monotonic() >= self.cooldown:
                        consecutive = 0
                        self.cooldown = time.monotonic() + 3.0
                        stream = self._activate(stream, q)
                        last_block = time.monotonic()
                else:
                    consecutive = 0
        finally:
            try:
                stream.close()
            except Exception:
                pass

    def _activate(self, stream, q: queue.Queue):
        stream.close()
        try:
            self.active_loop()
        finally:
            self.model.reset()
            while not q.empty():
                q.get_nowait()
        return self._open_stream(q)

    # ---------- active: full Jarvis command loop ----------

    def active_loop(self) -> None:
        self.active = True
        last_activity = time.monotonic()
        # Allow a command (e.g. "pause music") even if audio is currently playing.
        self.speech.allow_playback_until = time.monotonic() + 4.0
        self._set_state("Aktywny — mów komendę")
        log.info("Wake word detected, activating Jarvis")
        try:
            # Catch a command spoken right after the wake word (e.g. "Hey Jarvis, open notepad")
            trailing = self._listen_and_transcribe(timeout=1.5, phrase_limit=5.0)
            if trailing:
                cleaned = self.assistant.brain.strip_wake_word(trailing)
                if cleaned and self.assistant.handle(cleaned):
                    last_activity = time.monotonic()
                elif cleaned:
                    self.assistant.reply("Słucham, co mam zrobić?")
                    last_activity = time.monotonic()
            else:
                self.speech.speak("Tak?")
        except Exception as exc:
            log.error("Active turn error: %s", exc)

        try:
            while self.active and not self.stop_event and self.assistant.running:
                if time.monotonic() - last_activity > self.active_timeout:
                    break
                text = self._listen_and_transcribe(timeout=max(0.3, self.active_timeout - (time.monotonic() - last_activity)))
                if not text:
                    continue
                last_activity = time.monotonic()
                if not self.assistant.handle(text):
                    self.assistant.reply("Nie rozpoznałem komendy. Spróbuj ponownie lub powiedz 'help'.")
        finally:
            self.active = False
            self.assistant.running = True
            self.assistant.brain.pending = None
            self._set_state("Czeka na 'Hey Jarvis'")
            log.info("Back to standby")

    def _listen_and_transcribe(self, timeout: float, phrase_limit: float = 8.0):
        try:
            pcm = self.speech.record_phrase(timeout=timeout, phrase_limit=phrase_limit)
        except AudioError as exc:
            log.error("Capture error: %s", exc)
            return None
        if not pcm:
            return None
        text = self.assistant.transcribe_best(pcm)
        if text:
            self.assistant.log(f"User: {text}")
            print(f"  You: {text}", flush=True)
        return text

    # ---------- tray controls ----------

    def toggle_pause(self, icon=None, item=None):
        self.paused = not self.paused
        self._set_state("Wstrzymany" if self.paused else "Czeka na 'Hey Jarvis'")
        log.info("Paused=%s", self.paused)

    def activate_now(self, icon=None, item=None):
        if not self.active:
            self.speech.allow_playback_until = time.monotonic() + 4.0
            self.manual_activate = True

    def quit_app(self, icon=None, item=None):
        self.stop_event = True
        if self.icon:
            self.icon.stop()

    def _heartbeat_loop(self, listener_thread: threading.Thread) -> None:
        while not self.stop_event and listener_thread.is_alive():
            write_heartbeat()
            time.sleep(1.0)
        try:
            HEARTBEAT_PATH.unlink()
        except OSError:
            pass

    def run(self):
        image = Image.open(ICON_PATH) if ICON_PATH.exists() else Image.new("RGB", (64, 64), (10, 20, 36))
        menu = pystray.Menu(
            Item(lambda item: "Wznów nasłuchiwanie" if self.paused else "Wstrzymaj nasłuchiwanie", self.toggle_pause),
            Item("Aktywuj Jarvis teraz", self.activate_now),
            Item("Wyjście", self.quit_app),
        )
        self.icon = pystray.Icon("Jarvis", image, f"JARVIS — {self.state_text}", menu)
        listener_thread = threading.Thread(target=self.standby_loop, daemon=True)
        listener_thread.start()
        threading.Thread(target=self._heartbeat_loop, args=(listener_thread,), daemon=True).start()
        self.icon.run()


def main():
    if not single_instance():
        log.info("Another Jarvis wake listener is already running")
        return 0
    config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    agent = WakeAgent(config)
    agent.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
