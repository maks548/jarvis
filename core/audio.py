"""Microphone capture, voice activity detection, speech-to-text and text-to-speech."""

from __future__ import annotations

import ctypes
import json
import math
import queue
import subprocess
import time
from typing import Optional

import numpy as np
import sounddevice as sd
import speech_recognition as sr

SAMPLE_RATE = 16000
BLOCK_SECONDS = 0.05

# Virtual key codes for push-to-talk hotkeys
VK_MAP = {
    "f8": 0x77, "f7": 0x76, "f6": 0x75, "f9": 0x78, "f10": 0x79,
    "space": 0x20, "ctrl": 0x11, "shift": 0x10, "alt": 0x12,
    "insert": 0x2D, "pause": 0x13,
}


class AudioError(Exception):
    """Raised when microphone or speech services are unavailable."""


class SpeechEngine:
    def __init__(self, config: dict, speaker=None):
        self.config = config
        self.speaker = speaker
        self.language = config.get("language", "en-US")
        self.device = config.get("mic_device")
        self.recognizer = sr.Recognizer()
        self._tts = None
        self._vosk_model = None
        self.no_speak = False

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
        q: queue.Queue = queue.Queue()

        def callback(indata, frames, time_info, status):
            q.put(indata.copy())

        try:
            stream = sd.InputStream(callback=callback, **self._stream_kwargs())
        except Exception as exc:
            raise AudioError(f"Could not open microphone: {exc}") from exc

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
            while True:
                now = time.monotonic()
                remaining = None if timeout is None else timeout - (now - listen_start)
                if remaining is not None and remaining <= 0:
                    break
                try:
                    block = q.get(timeout=min(0.2, remaining) if remaining is not None else 0.2)
                except queue.Empty:
                    if speaking and time.monotonic() - last_voice > silence_seconds:
                        break
                    continue

                pcm = np.frombuffer(block, dtype=np.int16).astype(np.float32)
                rms = float(np.sqrt(np.mean(pcm * pcm))) if pcm.size else 0.0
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
