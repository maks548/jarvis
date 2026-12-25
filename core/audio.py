"""Microphone capture, voice activity detection, speech-to-text and text-to-speech."""

from __future__ import annotations

import ctypes
import json
import math
import os
import queue
import subprocess
import time
from typing import Optional

import numpy as np
import sounddevice as sd
import speech_recognition as sr

SAMPLE_RATE = 16000
BLOCK_SECONDS = 0.05
LIVE_MIC_PEAK = 60.0  # int16 peak that proves an input device is actually carrying audio

# Virtual key codes for push-to-talk hotkeys
VK_MAP = {
    "f8": 0x77, "f7": 0x76, "f6": 0x75, "f9": 0x78, "f10": 0x79,
    "space": 0x20, "ctrl": 0x11, "shift": 0x10, "alt": 0x12,
    "insert": 0x2D, "pause": 0x13,
}


class AudioError(Exception):
    """Raised when microphone or speech services are unavailable."""


class OutputMonitor:
    """Detect audio played by *other* apps on the Windows default output device."""

    def __init__(self, threshold: float = 0.05, hold_seconds: float = 0.6):
        self.threshold = threshold
        self.hold_seconds = hold_seconds
        self._meter = None
        self._last_loud = 0.0
        self.ignore = False  # True while Jarvis itself is speaking
        self.own_pids: set[int] = set()

    def _get_meter(self):
        if self._meter is None:
            from comtypes import CLSCTX_ALL
            from pycaw.pycaw import AudioUtilities, IAudioMeterInformation

            device = AudioUtilities.GetSpeakers()
            self._meter = device._dev.Activate(
                IAudioMeterInformation._iid_, CLSCTX_ALL, None
            ).QueryInterface(IAudioMeterInformation)
        return self._meter

    def _peak(self) -> float:
        from pycaw.pycaw import AudioUtilities, IAudioMeterInformation

        own = {os.getpid(), *self.own_pids}
        session_count = 0
        peak = 0.0
        for session in AudioUtilities.GetAllSessions():
            if session.State != 1:  # AudioSessionStateActive
                continue
            session_count += 1
            try:
                proc = session.Process
            except Exception:
                proc = None
            if proc and proc.pid in own:
                continue
            try:
                meter = session._ctl.QueryInterface(IAudioMeterInformation)
                peak = max(peak, float(meter.GetPeakValue()))
            except Exception:
                pass
        if session_count == 0:
            # No per-session data available; fall back to the master endpoint meter.
            return float(self._get_meter().GetPeakValue())
        return peak

    def suppress(self, seconds: float) -> None:
        self._last_loud = max(self._last_loud, time.monotonic() + seconds)

    def is_playing(self) -> bool:
        if self.ignore:
            self._last_loud = 0.0  # Jarvis's own voice must never duck the mic
            return False
        try:
            peak = self._peak()
        except Exception:
            self._meter = None
            return False
        now = time.monotonic()
        if peak >= self.threshold:
            self._last_loud = now
        return now - self._last_loud < self.hold_seconds


class SpeechEngine:
    def __init__(self, config: dict, speaker=None):
        self.config = config
        self.speaker = speaker
        self.language = config.get("language", "en-US")
        self.preferred_device = config.get("mic_device")
        self.device = self.preferred_device
        self.recognizer = sr.Recognizer()
        self._tts = None
        self._vosk_model = None
        self.no_speak = False
        self._signal: dict[int, float] = {}   # observed peak level per device
        self._probed = False
        self._last_switch_check = 0.0
        self._candidates: list[int] = []
        self.duck_while_playing = bool(config.get("duck_while_playing", True))
        self.output_monitor = OutputMonitor(
            threshold=float(config.get("output_busy_threshold", 0.05)),
            hold_seconds=float(config.get("output_busy_hold", 0.6)),
        )
        self.command_window = float(config.get("command_window_seconds", 3.0))
        self.allow_playback_until = 0.0

    def open_command_window(self, seconds: Optional[float] = None) -> None:
        """Temporarily allow speech even if other apps are playing audio."""
        self.allow_playback_until = max(
            self.allow_playback_until,
            time.monotonic() + (self.command_window if seconds is None else seconds),
        )

    # ---------- devices ----------

    @staticmethod
    def list_input_devices() -> list[dict]:
        devices = []
        for index, info in enumerate(sd.query_devices()):
            if info["max_input_channels"] > 0:
                devices.append({
                    "index": index,
                    "name": info["name"],
                    "channels": info["max_input_channels"],
                    "default_sr": info["default_samplerate"],
                    "hostapi": sd.query_hostapis(info["hostapi"])["name"],
                })
        return devices

    def device_name(self, index: Optional[int] = None) -> str:
        idx = self.device if index is None else index
        for mic in self.list_input_devices():
            if mic["index"] == idx:
                return f"[{idx}] {mic['name']} ({mic['hostapi']})"
        return "system default" if idx is None else f"[{idx}] unavailable"

    @staticmethod
    def _host_rank(hostapi: str) -> int:
        return {
            "MME": 0,
            "Windows WASAPI": 1,
            "Windows DirectSound": 2,
            "Windows WDM-KS": 3,
        }.get(hostapi, 4)

    def candidate_devices(self) -> list[int]:
        """Rank inputs: proven-live first, then unprobed, then known-silent ones."""
        mics = self.list_input_devices()
        hosts = {m["index"]: m["hostapi"] for m in mics}
        try:
            default_in = sd.default.device[0]
        except Exception:
            default_in = None
        preferred = {self.preferred_device, default_in, self.device}

        def rank(idx: int):
            peak = self._signal.get(idx)
            if peak is not None and peak >= LIVE_MIC_PEAK:
                return (0, -peak, self._host_rank(hosts[idx]), idx)
            if peak is None:
                return (1, 0 if idx in preferred else 1, self._host_rank(hosts[idx]), idx)
            return (2, 0, self._host_rank(hosts[idx]), idx)

        self._candidates = sorted(hosts.keys(), key=rank)
        return self._candidates

    def _probe(self, index: int, duration: float = 0.16) -> float:
        """Return the peak int16 sample level on a device; -1 if it cannot be opened."""
        if self.duck_while_playing and self.output_monitor.is_playing():
            return 0.0  # speaker echo would look like a live microphone
        try:
            info = sd.query_devices(index)
            rates = [SAMPLE_RATE]
            native = int(info.get("default_samplerate") or 0)
            if native and native != SAMPLE_RATE:
                rates.append(native)
            for rate in rates:
                try:
                    data = sd.rec(
                        int(rate * duration), samplerate=rate,
                        channels=1, dtype="int16", device=index,
                    )
                    sd.wait()
                    if self.duck_while_playing and self.output_monitor.is_playing():
                        return 0.0
                    arr = np.asarray(data).reshape(-1)
                    peak = float(np.max(np.abs(arr.astype(np.int32)))) if arr.size else 0.0
                    self._signal[index] = max(self._signal.get(index, 0.0), peak)
                    return peak
                except (sd.PortAudioError, ValueError):
                    continue
        except (sd.PortAudioError, ValueError):
            return -1.0
        return -1.0

    def select_best_device(self, max_probes: int = 4) -> int | None:
        """Probe proven and yet-untried microphones, preferring one carrying real audio."""
        self._last_switch_check = time.monotonic()
        all_candidates = self.candidate_devices()
        if not all_candidates:
            self.device = None
            return None
        proven = [i for i in all_candidates if self._signal.get(i, 0.0) >= LIVE_MIC_PEAK]
        unseen = [i for i in all_candidates if i not in self._signal]
        probes: list[int] = []
        for idx in ([self.device] if self.device in all_candidates else []) + proven[:2] + unseen[:max_probes]:
            if idx not in probes:
                probes.append(idx)
        probes = probes[:max_probes + 2]

        measured: dict[int, float] = {}
        for idx in probes:
            measured[idx] = self._probe(idx)
            if measured[idx] >= LIVE_MIC_PEAK * 3:
                break  # clearly live microphone found
        live = {i: p for i, p in measured.items() if p >= LIVE_MIC_PEAK}
        if live:
            best_idx = max(live, key=live.get)
            if best_idx != self.device:
                print(f"  [Mic] Switched to {self.device_name(best_idx)}", flush=True)
            self.device = best_idx
        elif self._signal.get(self.device, 0.0) >= LIVE_MIC_PEAK:
            pass  # known-good mic, user is simply quiet right now
        elif proven:
            self.device = proven[0]
        else:
            self.device = all_candidates[0]  # rotate so another mic gets a turn
        self._probed = True
        return self.device

    def is_output_busy(self) -> bool:
        """True while PC audio is playing (unless a short command window is open)."""
        return (
            self.duck_while_playing
            and time.monotonic() >= self.allow_playback_until
            and self.output_monitor.is_playing()
        )

    def ensure_working_device(self) -> None:
        """Pick a live microphone automatically; rotate when the current one is silent."""
        if self.is_output_busy():
            return  # don't mistake speaker echo for a live microphone
        candidates = self.candidate_devices()
        if not candidates:
            raise AudioError("No microphone found on this system.")
        if self.device not in candidates:
            self.device = candidates[0]
        if self._signal.get(self.device, 0.0) >= LIVE_MIC_PEAK:
            self._probed = True
            return
        self.select_best_device(max_probes=5 if not self._probed else 3)

    def open_input_stream(self, callback=None, blocksize: Optional[int] = None,
                          samplerate: int = SAMPLE_RATE, channels: int = 1):
        """Open an input stream, transparently falling back to another working microphone."""
        candidates = self.candidate_devices()
        errors = []
        for idx in ([self.device] if self.device in candidates else []) + candidates:
            try:
                stream = sd.InputStream(
                    device=idx, samplerate=samplerate, channels=channels,
                    dtype="int16", blocksize=blocksize, callback=callback,
                )
                if idx != self.device:
                    print(f"  [Mic] Switched to {self.device_name(idx)}", flush=True)
                self.device = idx
                return stream
            except Exception as exc:
                errors.append(f"[{idx}] {exc}")
                self._signal[idx] = -1.0
        raise AudioError("Could not open any microphone: " + "; ".join(errors[:3]))

    def _note_peak(self, peak: float) -> None:
        if self.device is not None:
            self._signal[self.device] = max(self._signal.get(self.device, 0.0), peak)

    def _switch_if_better(self) -> bool:
        """Rotate/probe other microphones if the current one stays silent (throttled)."""
        if self._signal.get(self.device, 0.0) >= LIVE_MIC_PEAK:
            return False
        if time.monotonic() - self._last_switch_check < 3.0:
            return False
        old = self.device
        self.select_best_device(max_probes=3)
        return self.device != old

    # ---------- capture ----------

    def _stream_kwargs(self):
        kwargs = dict(
            samplerate=SAMPLE_RATE,
            channels=1,
            dtype="int16",
            blocksize=int(SAMPLE_RATE * BLOCK_SECONDS),
        )
        if self.device is not None:
            kwargs["device"] = self.device
        return kwargs

    def record_phrase(
        self,
        timeout: Optional[float] = None,
        phrase_limit: float = 8.0,
        ptt: bool = False,
    ) -> Optional[bytes]:
        """Record a single utterance using energy-based VAD or push-to-talk.

        Returns raw 16-bit mono PCM bytes, or None if nothing was captured.
        """
        self.ensure_working_device()
        q: queue.Queue = queue.Queue()

        def callback(indata, frames, time_info, status):
            q.put(indata.copy())

        stream = self.open_input_stream(callback=callback, blocksize=int(SAMPLE_RATE * BLOCK_SECONDS))
        block_size = int(SAMPLE_RATE * BLOCK_SECONDS)
        preroll: list[np.ndarray] = []
        chunks: list[np.ndarray] = []
        threshold = max(120.0, float(self.config.get("energy_threshold", 250)))
        dynamic = bool(self.config.get("dynamic_energy", True))
        noise_floor = threshold * 0.35
        silence_seconds = float(self.config.get("silence_seconds", 0.8))
        ptt_key = VK_MAP.get(str(self.config.get("ptt_key", "f8")).lower(), 0x77)

        with stream:
            if ptt:
                key_state = ctypes.windll.user32.GetAsyncKeyState
                print("  [PTT] Hold", str(self.config.get("ptt_key", "f8")).upper(), "and speak...")
                deadline = time.monotonic() + (timeout or 3600)
                while time.monotonic() < deadline:
                    if key_state(ptt_key) & 0x8000:
                        break
                    try:
                        q.get(timeout=0.1)
                    except queue.Empty:
                        continue
                else:
                    return None
                # drain any pre-press blocks
                while not q.empty():
                    q.get_nowait()
                rec_start = time.monotonic()
                while time.monotonic() - rec_start < phrase_limit:
                    try:
                        chunk = q.get(timeout=0.1)
                    except queue.Empty:
                        if not (key_state(ptt_key) & 0x8000):
                            break
                        continue
                    chunks.append(chunk)
                    if not (key_state(ptt_key) & 0x8000):
                        break
                raw = b"".join(c.tobytes() for c in chunks)
                return raw if len(raw) >= block_size * 3 else None

            # Continuous VAD mode with quick ambient-noise calibration
            calib: list[np.ndarray] = []
            calib_deadline = time.monotonic() + 0.25
            while time.monotonic() < calib_deadline:
                try:
                    calib.append(q.get(timeout=0.05))
                except queue.Empty:
                    pass
            if calib:
                noise_floor = max(
                    1.0,
                    float(np.mean([np.sqrt(np.mean(b.astype(np.float32) ** 2)) for b in calib])),
                )
            preroll = calib[-4:]

            listen_start = time.monotonic()
            speaking = False
            last_voice = 0.0
            started_at = 0.0
            quiet_blocks = 0
            segment_peak = 0.0
            observed_peak = 0.0
            was_busy = False
            while True:
                now = time.monotonic()
                remaining = None if timeout is None else timeout - (now - listen_start)
                if remaining is not None and remaining <= 0:
                    break
                if (
                    not speaking and observed_peak < LIVE_MIC_PEAK
                    and self._signal.get(self.device, 0.0) < LIVE_MIC_PEAK
                    and now - self._last_switch_check > 3.0
                ):
                    break  # give another microphone a turn instead of waiting on a silent one
                try:
                    block = q.get(timeout=min(0.2, remaining) if remaining is not None else 0.2)
                except queue.Empty:
                    if speaking and time.monotonic() - last_voice > silence_seconds:
                        break
                    continue

                if not ptt and not speaking and self.is_output_busy():
                    was_busy = True
                    preroll.clear()
                    observed_peak = 0.0
                    time.sleep(0.05)
                    continue
                if was_busy:
                    was_busy = False
                    break  # playback ended: let the outer loop re-probe microphones

                pcm = np.frombuffer(block, dtype=np.int16).astype(np.float32)
                rms = float(np.sqrt(np.mean(pcm * pcm))) if pcm.size else 0.0
                peak = float(np.max(np.abs(pcm))) if pcm.size else 0.0
                observed_peak = max(observed_peak, peak)
                self._note_peak(peak)
                if dynamic:
                    live_threshold = max(noise_floor * 3.2, 60.0)
                else:
                    live_threshold = threshold

                if not speaking:
                    preroll.append(block)
                    if len(preroll) > 4:
                        preroll.pop(0)
                    if dynamic and rms < live_threshold:
                        # Calibrate faster during the first ~0.5 s of quiet
                        weight = 0.25 if quiet_blocks < 10 else 0.05
                        noise_floor = noise_floor * (1 - weight) + rms * weight
                        quiet_blocks += 1
                    if rms > live_threshold:
                        speaking = True
                        chunks = list(preroll)
                        preroll.clear()
                        segment_peak = rms
                        started_at = now
                        last_voice = now
                else:
                    chunks.append(block)
                    segment_peak = max(segment_peak, rms)
                    if rms > live_threshold * 0.5:
                        last_voice = now
                    if now - last_voice >= silence_seconds or now - started_at >= phrase_limit:
                        # Reject very short low-energy noise spikes and re-calibrate
                        if len(chunks) < 6 and segment_peak < 1800 and dynamic:
                            noise_floor = max(noise_floor, segment_peak * 0.6)
                            chunks.clear()
                            preroll.clear()
                            speaking = False
                            continue
                        break

            if not chunks:
                if observed_peak < LIVE_MIC_PEAK:
                    self._switch_if_better()
                return None
            raw = b"".join(c.tobytes() for c in chunks)
            return raw if len(raw) >= block_size * 3 else None

    # ---------- speech to text ----------

    def transcribe(self, pcm: bytes, language: Optional[str] = None) -> Optional[str]:
        if not pcm:
            return None
        engine = self.config.get("stt_engine", "google").lower()

        if engine == "vosk":
            text = self._transcribe_vosk(pcm)
            if text:
                return text

        audio = sr.AudioData(pcm, SAMPLE_RATE, 2)
        try:
            return self.recognizer.recognize_google(audio, language=language or self.language).strip()
        except sr.UnknownValueError:
            return None
        except sr.RequestError as exc:
            raise AudioError(
                f"Google Speech Recognition unavailable ({exc}). "
                "Check your internet connection or switch stt_engine to 'vosk' in config.json."
            ) from exc

    def _transcribe_vosk(self, pcm: bytes) -> Optional[str]:
        try:
            import vosk
        except ImportError:
            raise AudioError("stt_engine is 'vosk' but the vosk package is not installed.")
        model_path = self.config.get("vosk_model", "")
        if not model_path:
            raise AudioError("Set 'vosk_model' to the path of a Vosk model folder in config.json.")
        if self._vosk_model is None:
            self._vosk_model = vosk.Model(model_path)
        rec = vosk.KaldiRecognizer(self._vosk_model, SAMPLE_RATE)
        if rec.AcceptWaveform(pcm):
            text = json.loads(rec.Result()).get("text", "").strip()
            return text or None
        return None

    def listen_once(self, ptt: bool = False, timeout: Optional[float] = None) -> Optional[str]:
        pcm = self.record_phrase(timeout=timeout, phrase_limit=self.config.get("phrase_time_limit", 8.0), ptt=ptt)
        if pcm is None:
            return None
        return self.transcribe(pcm)

    # ---------- text to speech ----------

    def _init_tts(self):
        if self._tts is not None:
            return self._tts
        import pyttsx3

        engine = pyttsx3.init()
        wanted = self.config.get("voice_name", "")
        voices = engine.getProperty("voices") or []
        if wanted:
            for voice in voices:
                if wanted.lower() in voice.name.lower():
                    engine.setProperty("voice", voice.id)
                    break
        engine.setProperty("rate", int(self.config.get("speech_rate", 175)))
        engine.setProperty("volume", float(self.config.get("speech_volume", 1.0)))
        self._tts = engine
        return engine

    def speak(self, text: str) -> None:
        if self.no_speak or not text:
            return
        # Jarvis's own reply must never be mistaken for background playback.
        self.output_monitor.ignore = True
        try:
            engine = self._init_tts()
            engine.say(text)
            engine.runAndWait()
        except Exception:
            # Fallback: Windows PowerShell SAPI
            try:
                escaped = text.replace("'", "''")
                subprocess.run(
                    ["powershell", "-NoProfile", "-Command",
                     f"Add-Type -AssemblyName System.Speech; "
                     f"$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
                     f"$s.Speak('{escaped}')"],
                    capture_output=True, timeout=20,
                )
            except Exception:
                pass
        finally:
            self.output_monitor._last_loud = 0.0
            self.output_monitor.ignore = False
        # Keep the mic open briefly for a follow-up command after our reply.
        self.open_command_window()
