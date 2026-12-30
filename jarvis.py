#!/usr/bin/env python3
"""JARVIS - a voice-controlled personal assistant for Windows.

Usage:
    python jarvis.py                 # continuous voice control
    python jarvis.py --ptt           # push-to-talk (hold F8 while speaking)
    python jarvis.py --text          # type commands instead of speaking
    python jarvis.py --once "open notepad"
    python jarvis.py --list-mics
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import time
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))

from core.actions import Assistant  # noqa: E402
from core.audio import AudioError, SpeechEngine  # noqa: E402

CONFIG_PATH = BASE_DIR / "config.json"
LOG_PATH = BASE_DIR / "jarvis.log"


def load_config() -> dict:
    if not CONFIG_PATH.exists():
        raise FileNotFoundError(f"Missing {CONFIG_PATH}")
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def setup_logging():
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(message)s",
        handlers=[
            logging.FileHandler(LOG_PATH, encoding="utf-8"),
        ],
    )


def print_banner(config: dict, speech: SpeechEngine, ptt: bool):
    print(r"""
     _   _    _    _   _ _____ ____ ___
    | | | |  / \  | | | |_   _/ ___|_ _|
    | |_| | / _ \ | | | | | | \___ \| |
    |  _  |/ ___ \| |_| | | |  ___) | |
    |_| |_/_/   \_\\___/  |_| |____/___|
    """)
    print("  Voice-controlled assistant for Windows")
    print(f"  Language : {config.get('language', 'en-US')}")
    print(f"  STT      : {config.get('stt_engine', 'google')}")
    print(f"  Mic      : auto — {speech.device_name()} (switches automatically)")
    print(f"  Voice    : {config.get('voice_name', 'default')}")
    print(f"  Mode     : {'Push-to-talk (' + str(config.get('ptt_key', 'f8')).upper() + ')' if ptt else 'Continuous listening'}")
    wake_info = "required" if config.get("require_wake_word") else "optional (say 'hey jarvis')"
    print(f"  Wake word: {wake_info}")
    print("  Type 'help' for commands, Ctrl+C to quit.\n")


def main() -> int:
    parser = argparse.ArgumentParser(description="JARVIS voice assistant")
    parser.add_argument("--web", action="store_true", help="Launch localhost web GUI (chat + live terminal)")
    parser.add_argument("--text", action="store_true", help="Text-only command mode")
    parser.add_argument("--once", type=str, help="Run a single command and exit")
    parser.add_argument("--ptt", action="store_true", help="Push-to-talk mode (hold configured key)")
    parser.add_argument("--wake", action="store_true", help="Require the wake word before commands")
    parser.add_argument("--no-speak", action="store_true", help="Disable spoken replies")
    parser.add_argument("--language", type=str, help="Override STT language (e.g. en-US, pl-PL)")
    parser.add_argument("--mic", type=int, help="Microphone device index")
    parser.add_argument("--list-mics", action="store_true", help="List audio input devices and exit")
    parser.add_argument("--check", action="store_true", help="Run a startup diagnostic and exit")
    args = parser.parse_args()

    try:
        config = load_config()
    except Exception as exc:
        print(f"Failed to load config.json: {exc}", file=sys.stderr)
        return 1

    if args.language:
        config["language"] = args.language
    if args.wake:
        config["require_wake_word"] = True
    if args.mic is not None:
        config["mic_device"] = args.mic

    setup_logging()
    speech = SpeechEngine(config)

    if args.web:
        from core.webui import run_webui
        return run_webui(config, speech, LOG_PATH, open_browser=True)

    if args.list_mics:
        import sounddevice as sd
        default_in = sd.default.device[0]
        mics = speech.list_input_devices()
        if not mics:
            print("No input devices found.")
        for mic in mics:
            mark = " (default)" if mic["index"] == speech.device or (speech.device is None and mic["index"] == default_in) else ""
            print(f"  [{mic['index']}] {mic['name']} | {mic['channels']} ch | {mic['hostapi']}{mark}")
        return 0

    if args.check:
        mics = speech.list_input_devices()
        print(f"Input devices: {len(mics)}")
        for mic in mics:
            print(f"  [{mic['index']}] {mic['name']}")
        try:
            speech.speak("Jarvis audio check. All systems online.")
            print("TTS: OK")
        except Exception as exc:
            print(f"TTS: FAILED ({exc})")
        assistant = Assistant(config, speech, LOG_PATH)
        print(f"Indexed apps/shortcuts: {len(assistant.resolver.index)}")
        print(f"Registered commands: {len(assistant.brain.commands)}")
        print(f"Local AI: {assistant.ai.model} ({'OK' if assistant.ai.available() else 'unavailable'})")
        print(f"Chrome extension: {'OK' if assistant.chrome.extension_ready() or assistant.chrome.endpoint() else 'not installed yet (see chrome_extension/)'}")
        print(f"Chrome CDP (optional): {'OK' if assistant.chrome.endpoint() else 'off'}")
        print(f"Known Chrome messengers: {', '.join(assistant.chrome.known_messengers()) or 'none detected'}")
        return 0

    if args.no_speak:
        speech.no_speak = True

    assistant = Assistant(config, speech, LOG_PATH)
    print_banner(config, speech, args.ptt)

    if args.once:
        assistant.handle(args.once)
        return 0

    if args.text:
        try:
            while assistant.running:
                try:
                    text = input("  You> ").strip()
                except EOFError:
                    break
                if not text:
                    continue
                print(f"  You: {text}")
                assistant.log(f"User: {text}")
                assistant.handle(text)
        except KeyboardInterrupt:
            print("\n  Interrupted.")
        return 0

    # Voice mode
    mics = speech.list_input_devices()
    if not mics:
        print("ERROR: No microphone found. Use --text to type commands, or --list-mics to inspect devices.")
        return 1

    # Short grace window so the first command works even if music is already playing.
    speech.open_command_window()
    speech.speak("Jarvis online. How can I help you?")

    try:
        while assistant.running:
            print("  Listening...", flush=True)
            try:
                pcm = speech.record_phrase(ptt=args.ptt)
                if not pcm:
                    continue
                text = assistant.transcribe_best(pcm)
            except AudioError as exc:
                print(f"  [Audio error] {exc}", flush=True)
                assistant.log(f"Audio error: {exc}")
                time.sleep(1.5)
                continue
            except Exception as exc:
                print(f"  [Unexpected mic error] {exc}", flush=True)
                assistant.log(f"Mic error: {exc}")
                continue

            if not text:
                continue
            print(f"  You: {text}", flush=True)
            assistant.log(f"User: {text}")
            if not assistant.handle(text):
                assistant.reply("I didn't catch that. Say 'help' to see what I can do.", speak=True)
    except KeyboardInterrupt:
        print("\n  Shutting down...")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
