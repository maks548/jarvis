#!/usr/bin/env python3
"""Live microphone level diagnostic for JARVIS.

Run this and speak a normal command for a few seconds. It shows which input
device actually hears your voice and suggests the best mic_device index.
"""

import json
import queue
import sys
import time
from pathlib import Path

import numpy as np
import sounddevice as sd

BASE = Path(__file__).resolve().parent
sys.stdout.reconfigure(encoding="utf-8", errors="replace")
cfg = json.loads((BASE / "config.json").read_text(encoding="utf-8"))

# Candidate input devices: MME + WASAPI active ones (skip loopback/KS duplicates)
all_devices = sd.query_devices()
candidates = []
for i, d in enumerate(all_devices):
    name = d["name"]
    api = sd.query_hostapis(d["hostapi"])["name"]
    if d["max_input_channels"] > 0 and ("MME" in api or "WASAPI" in api):
        candidates.append(i)

print("=== JARVIS Microphone Test ===")
print("SPEAK NOW (e.g. 'open notepad') for the next 20 seconds!\n")

streams, qs = {}, {}
for i in candidates:
    q = queue.Queue()
    try:
        s = sd.InputStream(
            device=i, samplerate=16000, channels=1, dtype="int16", blocksize=800,
            callback=lambda ind, frames, t, status, q=q: q.put(ind.copy()),
        )
        s.start()
        streams[i] = s
        qs[i] = q
    except Exception as exc:
        print(f"  [{i}] could not open: {exc}")

peaks = {i: 0.0 for i in streams}
start = time.monotonic()
duration = 20.0
while time.monotonic() - start < duration:
    elapsed = time.monotonic() - start
    active = []
    for i in streams:
        rms = 0.0
        while not qs[i].empty():
            d = qs[i].get_nowait()
            rms = max(rms, float(np.sqrt(np.mean(d.astype(np.float32) ** 2))))
        peaks[i] = max(peaks[i], rms)
        if rms > 80:
            active.append((i, rms))
    bar = "  ".join(f"[{i}]{peaks[i]:6.0f}" for i in list(streams)[:8])
    hits = ", ".join(f"[{i}] LIVE={r:.0f}" for i, r in active) or "silence"
    print(f"{elapsed:4.1f}s | peaks: {bar} | {hits}", flush=True)
    time.sleep(0.4)

for s in streams.values():
    s.close()

print("\n=== Result ===")
ranked = sorted(peaks.items(), key=lambda kv: -kv[1])
for i, peak in ranked[:8]:
    d = all_devices[i]
    api = sd.query_hostapis(d["hostapi"])["name"]
    print(f"  [{i}] peak={peak:7.0f}  {api:18s}  {d['name']}")

best, best_peak = ranked[0]
if best_peak < 100:
    print("\nNO VOICE DETECTED on any microphone.")
    print("Check: Windows microphone privacy, physical mic connection, and Windows input volume/mute.")
else:
    print(f"\nYour voice was loudest on [{best}] ({all_devices[best]['name']}).")
    print(f"Set \"mic_device\": {best} in config.json, or start Jarvis with: run.bat --mic {best}")
