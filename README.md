# JARVIS — Voice Assistant for Windows

A working, local voice-controlled assistant that listens through your microphone, speaks back using Windows voices, and controls your PC: launch/close apps, search the web, manage volume, take screenshots, set timers, control windows, and more.

## Quick start (currently: direct always-active mode)

1. Install dependencies (one time): double-click **`setup.bat`** (or run `python -m pip install -r requirements.txt`).
2. Double-click the **`Jarvis`** shortcut on your Desktop — this runs `run.bat` / `jarvis.py` with a console window and listens continuously, **no "Hey Jarvis" needed**. Just say e.g. *"open Google Chrome"* or *"otwórz notatnik"*, or say *"goodbye"* / *"do widzenia"* to close it.
3. **Web interface (chat + terminal):** double-click **`start_webui.bat`** (or Desktop **`Jarvis Web`**) — it starts a local server and opens `http://127.0.0.1:8766` in your browser. Type messages to Jarvis on the left (same full PC control + local AI as voice mode), watch every Jarvis action live in the console panel on the right, and run real **PowerShell / CMD** commands directly from the terminal input (with persistent working directory, history via ↑/↓). Toggle microphone listening and spoken replies from the top bar. Bound to **127.0.0.1 only** (rejects non-localhost Host/Origin), so it is never exposed to the network.
4. The offline *"Hey Jarvis"* tray listener (`jarvis_wake.pyw`) is kept for later: start it with **`start_wake.bat`** and stop with **`stop_wake.bat`**. Run **`install_autostart.bat`** to toggle starting it at Windows login (currently disabled).

Voice recognition uses Google Speech Recognition (free, no API key, needs internet). Speech output uses the built-in Windows SAPI voices and works offline. Both **English and Polish** commands are supported (English primary, Polish automatic fallback).

**No headset echo / feedback:** while *other apps* are playing audible audio (music, video, game), Jarvis automatically pauses listening so the headset mic doesn't pick up that sound. Jarvis's own replies never mute the microphone, and a short command window after every activation or command keeps the mic open so follow-ups (*"pause music"*, *"ciszej"*) aren't swallowed. Push-to-talk (`--ptt`) always ignores this suppression.

**Local AI reasoning (optional but recommended):** Jarvis uses a small offline model via Ollama (`qwen3.5:2b` by default) when a phrase doesn't match a built-in command. It translates free-form Polish/English into an action, so you don't have to memorize exact wording (e.g. *"zanim wyjdę wycisz dźwięk"* → mute, *"wrzuć mi screen"* → screenshot, *"co tam u mnie w whatsappie i discordzie"* → check messengers). Common commands still use the instant regex path, so no model is called for them. Disable with `"ai": {"enabled": false}` in `config.json`.

**Checking messengers in Chrome (one-time setup):** say *"sprawdź komunikatory"*, *"co mam nowych wiadomości w chrome"* or *"check my messengers"*. Jarvis detects which messengers you have used in Chrome (Discord, Messenger, Instagram, Slack, WhatsApp, Telegram, Teams), reads unread counts/conversation previews from your **logged-in tabs**, and summarizes them out loud using the local AI model. To enable this safely **without changing or restarting your Chrome profile**:

1. Open `chrome://extensions` in Chrome.
2. Turn on **Tryb dewelopera / Developer mode**.
3. Click **Wczytaj rozpakowane / Load unpacked** and select `C:\Users\Maksymilian\Jarvis\chrome_extension`.
4. Leave Chrome open. The extension only talks to `127.0.0.1:8765` while Jarvis is actively checking; it never reads passwords or cookies and never modifies your Chrome profile.

`config.json` has `mic_device: null` — **automatic microphone selection**: Jarvis probes available input devices, locks onto the one that actually carries audio, and automatically switches/rotates when you plug in different headphones, use the built-in mic, or a Bluetooth device disconnects. Use `run.bat --list-mics` to inspect devices, or `run.bat --mic <index>` (or set `mic_device` in `config.json`) to prefer a specific one; even then Jarvis falls back automatically if it goes silent or disappears.

> **Tip:** If your mic is noisy or picks up everything, use push-to-talk: `run.bat --ptt` (hold **F8** while speaking), or enable `require_wake_word` in `config.json` and prefix commands with "Hey Jarvis".

## Modes & options

| Command | What it does |
| --- | --- |
| `start_webui.bat` / `python jarvis_web.py` | Localhost web GUI: chat + live terminal + PowerShell/CMD (`--no-open`, `--voice`, `--no-speak`) |
| `run.bat --web` | Same localhost web GUI from the main entry point |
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
- `mic_device`: `null` = automatic selection (recommended); set to an index from `--list-mics` to prefer one specific microphone.
- `duck_while_playing`: `true` = pause listening while other apps play audio (prevents headset echo/feedback).
- `output_busy_threshold` / `output_busy_hold`: playback detection sensitivity (`0.05`) and tail in seconds (`0.6`); raise the threshold if quiet background sound blocks you too much.
- `command_window_seconds`: how long the mic stays open after activation or a command (`4.0`), even if audio is playing.
- `ai`: `enabled`, `base_url` (Ollama, default `http://127.0.0.1:11434`), `model` (default `qwen3.5:2b`), `timeout`.
- `messengers`: `extension_bridge_port` (`8765`), `check_timeout`, `page_load_wait`; optional `chrome_debug_port` (`9222`) if you launch Chrome with CDP yourself.
- `webui`: `host` (forced to `127.0.0.1`), `port` (`8766`), `open_browser`, `voice_enabled` (default `false`; toggle in the UI or pass `--voice`).
- `energy_threshold` / `silence_seconds` / `phrase_time_limit`: tune voice detection if commands cut off or trigger too easily.
- `require_wake_word` / `wake_words`: require a trigger phrase in direct mode.
- `wake_threshold`: sensitivity of the offline "Hey Jarvis" hotword detector (default `0.5`; raise to `0.6–0.7` if it triggers too easily, lower to `0.35` if it misses you).
- `active_timeout`: seconds Jarvis stays active after the wake word before returning to standby (default `25`).
- `stt_engine`: `"google"` (default, online) or `"vosk"` (offline; requires `pip install vosk` and a `vosk_model` folder path).

The wake word listener uses tiny local ONNX models (~6 MB, `openwakeword`) so standby has low CPU/RAM usage and sends no audio anywhere until Jarvis activates.

Every command and reply is logged to `jarvis.log`.

## Troubleshooting

- **Jarvis doesn't react to "Hey Jarvis" after waking/starting the PC:** the tray listener normally recovers automatically (stalled-audio watchdog, mic-retry loop, and stale-instance takeover). If it still doesn't respond, run `stop_wake.bat` then `start_wake.bat` (or double-click the Desktop `Jarvis` shortcut) and check `jarvis.log` for `Wake listener started` / `Audio stream stalled`.
- **Jarvis doesn't react to speech:** Jarvis picks the live microphone automatically (look for `[Mic] Switched to ...` in the console / `jarvis.log`). Run `--list-mics` to see all inputs, or force one with `--mic <index>`. Check Windows privacy settings → *Microphone access for apps* and make sure the headset/built-in mic is not muted.
- **"Google Speech Recognition unavailable":** check your internet connection, or switch to offline Vosk in `config.json`.
- **Wrong voice / Polish speech:** set `"language": "pl-PL"` and `"voice_name": "Microsoft Paulina Desktop"`, or start with `run.bat --language pl-PL`.
- **App not found:** check the suggested names in Jarvis's reply, or add an entry to `apps` in `config.json` with the full path to the `.exe` or `.lnk` (also useful for custom aliases).
- **Commands cut off early:** increase `silence_seconds` (e.g. `1.2`) and `energy_threshold`.
- **"Zainstaluj najpierw rozszerzenie Jarvis w Chrome":** complete the one-time `chrome://extensions` → *Load unpacked* setup above and keep Chrome running.
- **Local AI replies are slow:** the first Ollama call loads the ~2.7 GB model into RAM (~10 s); later calls take a few seconds on CPU. To switch models, change `ai.model` in `config.json` after pulling it with `ollama pull <model>`.
