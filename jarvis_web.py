#!/usr/bin/env python3
"""Launch the JARVIS localhost web interface (chat + live terminal).

Usage:
    python jarvis_web.py             # opens browser automatically
    python jarvis_web.py --no-open   # start server only
    python jarvis_web.py --voice     # also enable microphone listening
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))

from core.audio import SpeechEngine  # noqa: E402
from core.webui import run_webui  # noqa: E402

CONFIG_PATH = BASE_DIR / "config.json"
LOG_PATH = BASE_DIR / "jarvis.log"


def main() -> int:
    parser = argparse.ArgumentParser(description="JARVIS localhost web interface")
    parser.add_argument("--no-open", action="store_true", help="Do not launch the browser")
    parser.add_argument("--voice", action="store_true", help="Enable microphone listening in the web UI")
    parser.add_argument("--no-speak", action="store_true", help="Disable spoken replies")
    args = parser.parse_args()

    config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    if args.voice:
        config.setdefault("webui", {})["voice_enabled"] = True
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s | %(levelname)s | %(message)s",
        handlers=[logging.FileHandler(LOG_PATH, encoding="utf-8")],
    )
    speech = SpeechEngine(config)
    if args.no_speak:
        speech.no_speak = True
    return run_webui(config, speech, LOG_PATH, open_browser=not args.no_open)


if __name__ == "__main__":
    raise SystemExit(main())
