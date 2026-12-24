# JARVIS — Voice Assistant for Windows

A working, local voice-controlled assistant that listens through your microphone, speaks back using Windows voices, and controls your PC: launch/close apps, search the web, manage volume, take screenshots, set timers, control windows, and more.

## Quick start (recommended: "Hey Jarvis" wake word)

1. Install dependencies (one time): double-click **`setup.bat`** (or run `python -m pip install -r requirements.txt`).
2. Double-click the **`Jarvis`** shortcut on your Desktop — this starts `jarvis_wake.pyw` in the system tray (no console window), listening **offline** for *"Hey Jarvis"*.
3. Say **"Hey Jarvis"** (or *"Hey Jarvis, open notepad"*) — Jarvis answers *"Tak?"* and listens for your commands. It returns to standby after 25 seconds of silence, or when you say *"goodbye"* / *"do widzenia"*.
4. Tray icon menu: pause/resume listening, activate Jarvis manually, or exit.
5. Optional: run **`install_autostart.bat`** to toggle starting the listener automatically at Windows login (currently enabled). **`stop_wake.bat`** stops it.

Direct (always-active) mode is still available with **`run.bat`** (or `python jarvis.py`).

Voice recognition uses Google Speech Recognition (free, no API key, needs internet). Speech output uses the built-in Windows SAPI voices and works offline. Both **English and Polish** commands are supported (English primary, Polish automatic fallback).

`config.json` is pre-configured with `mic_device: 3` (REDMI Buds 8 Lite headset microphone), since the system default input is a silent virtual device. If you switch headsets/microphones, run `run.bat --list-mics` and update `mic_device`.

> **Tip:** If your mic is noisy or picks up everything, use push-to-talk: `run.bat --ptt` (hold **F8** while speaking), or enable `require_wake_word` in `config.json` and prefix commands with "Hey Jarvis".

## Modes & options

| Command | What it does |
| --- | --- |
| `run.bat` | Continuous listening (hands-free) |
| `run.bat --ptt` | Push-to-talk: hold F8 while speaking |
| `run.bat --text` | Type commands instead of using the mic |
| `run.bat --once "open notepad"` | Execute one command and exit |
| `run.bat --list-mics` | List microphone indexes (use `--mic 3` to pick one) |
| `run.bat --check` | Diagnostic: devices, TTS, number of indexed apps |
| `run.bat --language pl-PL` | Use Polish recognition (and set `voice_name` to `Microsoft Paulina Desktop`) |
| `run.bat --wake` | Require "Jarvis" / "Hey Jarvis" before every command |
| `run.bat --no-speak` | Silent replies (console only) |

## What you can say

**Apps & windows** (English or Polish, with approximate/fuzzy matching)
- `open Google Chrome`, `open chrome`, `open notepad`, `open spotify`, `open discord`, `open Visual Studio Code`, `open calculator`
- `otwórz google chrome`, `otwórz notatnik`, `uruchom discord`, `odpal kalkulator`, `włącz terminal`
- `open <any installed program>` — Start Menu shortcuts, installed programs from Windows registry, PATH executables and custom aliases are all indexed (~990 apps on this PC); vendor words like "Google" or "Microsoft" and filler words like "please" / "proszę" are ignored.
- `open C:\Users\Maksymilian\Documents`, `open https://github.com`
- `close Google Chrome`, `zamknij notatnik`, `kill chrome` (never kills critical Windows processes)
- `switch to spotify`, `przełącz na discord`, `minimize discord`, `show desktop`

**Web**
- `search python tutorials`, `google weather today`
- `play lo-fi beats on youtube`
- `go to github`, `open reddit`

**PC control**
- `set volume to 40`, `głośniej`, `ciszej`, `volume down by 10`, `mute`, `wycisz`, `unmute`, `odcisz`
- `take a screenshot`, `zrób zrzut ekranu` → saved in `Pictures\Jarvis\`
- `lock pc`, `put pc to sleep`, `shut down pc`, `wyłącz komputer`, `restart pc` (asks for confirmation)
- `pause music`, `pauza`, `next track`, `następny utwór`, `previous track` (media keys)

**Utilities**
- `what time is it`, `która godzina`, `jaka jest data`, `system status`, `battery status`
- `set a timer for 5 minutes`, `ustaw minutnik na 2 minuty`, `set an alarm for 7:45 a.m.`, `remind me to stretch in 10 minutes`
- `copy hello world to clipboard`, `read clipboard`, `type Hello world`, `napisz ...`
- `calculate 25 times 4 plus 7`, `oblicz 25 razy 4`
- `search python tutorials`, `szukaj pogoda`, `go to github`
- `be quiet` / `speak again`, `repeat that`, `help` / `pomoc`, `goodbye` / `do widzenia`

Jarvis automatically indexes **Start Menu shortcuts, Windows registry installed apps, App Paths and PATH executables** (~990 apps on this PC), so installed programs work without configuration. If a name is slightly off (e.g. "notebook" instead of "notepad", or "Google Chrome"), fuzzy matching still finds it; otherwise Jarvis suggests the closest names.

## Customization (`config.json`)

- `language`: recognition language, e.g. `en-US`, `pl-PL`, `en-GB`.
- `voice_name`: Windows voice name (`Microsoft Zira Desktop` = English, `Microsoft Paulina Desktop` = Polish).
- `speech_rate` / `speech_volume`: adjust spoken replies.
- `apps`: map your own phrases to executables, `.lnk` shortcuts, folders or Windows URIs (`ms-settings:`, `shell:...`).
- `websites`: add shortcuts like `"my site": "https://example.com"` so you can say `open my site`.
- `mic_device`: set to an index from `--list-mics` if Jarvis listens to the wrong microphone.
- `energy_threshold` / `silence_seconds` / `phrase_time_limit`: tune voice detection if commands cut off or trigger too easily.
- `require_wake_word` / `wake_words`: require a trigger phrase in direct mode.
- `wake_threshold`: sensitivity of the offline "Hey Jarvis" hotword detector (default `0.5`; raise to `0.6–0.7` if it triggers too easily, lower to `0.35` if it misses you).
- `active_timeout`: seconds Jarvis stays active after the wake word before returning to standby (default `25`).
- `stt_engine`: `"google"` (default, online) or `"vosk"` (offline; requires `pip install vosk` and a `vosk_model` folder path).

The wake word listener uses tiny local ONNX models (~6 MB, `openwakeword`) so standby has low CPU/RAM usage and sends no audio anywhere until Jarvis activates.

Every command and reply is logged to `jarvis.log`.

## Troubleshooting

- **Jarvis doesn't react to "Hey Jarvis" after waking/starting the PC:** the tray listener normally recovers automatically (stalled-audio watchdog, mic-retry loop, and stale-instance takeover). If it still doesn't respond, run `stop_wake.bat` then `start_wake.bat` (or double-click the Desktop `Jarvis` shortcut) and check `jarvis.log` for `Wake listener started` / `Audio stream stalled`.
- **Jarvis doesn't react to speech:** run `--list-mics`, pick the right input with `--mic <index>`, and speak closer to the mic. Check Windows privacy settings → *Microphone access for apps*.
- **"Google Speech Recognition unavailable":** check your internet connection, or switch to offline Vosk in `config.json`.
- **Wrong voice / Polish speech:** set `"language": "pl-PL"` and `"voice_name": "Microsoft Paulina Desktop"`, or start with `run.bat --language pl-PL`.
- **App not found:** check the suggested names in Jarvis's reply, or add an entry to `apps` in `config.json` with the full path to the `.exe` or `.lnk` (also useful for custom aliases).
- **Commands cut off early:** increase `silence_seconds` (e.g. `1.2`) and `energy_threshold`.
