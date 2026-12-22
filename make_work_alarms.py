#!/usr/bin/env python3
"""
Synthesizes 4 pleasant office/executive alarm songs for EchoEar (小冀) in exact
Xiaozhi-native Ogg Opus format: 16000 Hz, mono, 60 ms single-frame SILK (TOC 0x58).
"""
import math
import os
import struct
import subprocess
import tempfile
import wave
from pathlib import Path

SR = 16000
FFMPEG_BIN = "/opt/homebrew/bin/ffmpeg" if os.path.exists("/opt/homebrew/bin/ffmpeg") else "ffmpeg"
OUT_DIR = Path("/Users/wangxufeng/.gemini/antigravity/scratch/esp32-kid-study/xiaozhi-esp32/main/work_companion/assets_extra")

NOTE_FREQ = {
    "R": 0.0,
    "E3": 164.81, "F#3": 185.00, "G3": 196.00, "A3": 220.00, "B3": 246.94,
    "C4": 261.63, "C#4": 277.18, "D4": 293.66, "E4": 329.63, "F4": 349.23,
    "F#4": 369.99, "G4": 392.00, "A4": 440.00, "B4": 493.88,
    "C5": 523.25, "C#5": 554.37, "D5": 587.33, "E5": 659.25, "F5": 698.46,
    "F#5": 739.99, "G5": 783.99, "A5": 880.00, "B5": 987.77,
    "C6": 1046.50, "D6": 1174.66,
}

TRACKS = [
    # 1. Canon in D (Pachelbel) — celesta / music-box piano
    (
        "alarm_canon.ogg",
        104,
        "celesta",
        [
            ("F#5", "D4", 2), ("E5", "A3", 2), ("D5", "B3", 2), ("C#5", "F#3", 2),
            ("B4", "G3", 2), ("A4", "D4", 2), ("B4", "G3", 2), ("C#5", "A3", 2),
            ("D5", "D4", 1), ("F#5", "R", 1), ("A5", "A3", 1), ("G5", "R", 1),
            ("F#5", "B3", 1), ("D5", "R", 1), ("F#5", "F#3", 1), ("E5", "R", 1),
            ("D5", "G3", 1), ("B4", "R", 1), ("D5", "D4", 1), ("A5", "R", 1),
            ("G5", "G3", 1), ("B5", "R", 1), ("A5", "A3", 1), ("G5", "R", 1),
            ("F#5", "D4", 2), ("E5", "A3", 2), ("D5", "B3", 2), ("C#5", "F#3", 2),
            ("B4", "G3", 2), ("A4", "D4", 2), ("B4", "G3", 1), ("C#5", "A3", 1), ("D5", "D4", 2),
        ],
    ),
    # 2. Jasmine Flower (茉莉花) — gentle Chinese pentatonic bell
    (
        "alarm_jasmine.ogg",
        100,
        "lullaby",
        [
            ("E5", "C4", 1), ("E5", "R", 0.5), ("G5", "R", 0.5), ("A5", "F4", 0.5), ("C6", "R", 0.5), ("C6", "R", 0.5), ("A5", "R", 0.5),
            ("G5", "E4", 1), ("G5", "R", 0.5), ("A5", "R", 0.5), ("G5", "C4", 2),
            ("E5", "C4", 1), ("E5", "R", 0.5), ("G5", "R", 0.5), ("A5", "F4", 0.5), ("C6", "R", 0.5), ("C6", "R", 0.5), ("A5", "R", 0.5),
            ("G5", "E4", 1), ("G5", "R", 0.5), ("A5", "R", 0.5), ("G5", "C4", 2),
            ("G5", "C4", 1), ("G5", "G3", 1), ("G5", "C4", 1), ("E5", "R", 0.5), ("G5", "R", 0.5),
            ("A5", "F4", 1), ("A5", "F4", 1), ("G5", "E4", 2),
            ("E5", "C4", 1), ("D5", "G3", 0.5), ("E5", "R", 0.5), ("G5", "C4", 1), ("E5", "R", 0.5), ("D5", "R", 0.5),
            ("C5", "C4", 1), ("C5", "R", 0.5), ("D5", "G3", 0.5), ("C5", "C4", 2),
        ],
    ),
    # 3. Ode to Joy (欢乐颂) — bright uplifting chime
    (
        "alarm_ode.ogg",
        120,
        "celesta",
        [
            ("E5", "C4", 1), ("E5", "G4", 1), ("F5", "C4", 1), ("G5", "G4", 1),
            ("G5", "G3", 1), ("F5", "D4", 1), ("E5", "C4", 1), ("D5", "G3", 1),
            ("C5", "C4", 1), ("C5", "E4", 1), ("D5", "G3", 1), ("E5", "C4", 1),
            ("E5", "G3", 1.5), ("D5", "R", 0.5), ("D5", "G3", 2),
            ("E5", "C4", 1), ("E5", "G4", 1), ("F5", "C4", 1), ("G5", "G4", 1),
            ("G5", "G3", 1), ("F5", "D4", 1), ("E5", "C4", 1), ("D5", "G3", 1),
            ("C5", "C4", 1), ("C5", "E4", 1), ("D5", "G3", 1), ("E5", "C4", 1),
            ("D5", "G3", 1.5), ("C5", "R", 0.5), ("C5", "C4", 2),
        ],
    ),
    # 4. Morning Breeze Chime (晨光风铃) — modern rhythmic marimba/bell alarm
    (
        "alarm_morning.ogg",
        126,
        "marimba",
        [
            ("C5", "C4", 0.5), ("E5", "R", 0.5), ("G5", "G4", 0.5), ("C6", "R", 0.5), ("G5", "E4", 1), ("E5", "C4", 1),
            ("D5", "G3", 0.5), ("F5", "R", 0.5), ("A5", "D4", 0.5), ("B5", "R", 0.5), ("G5", "G3", 2),
            ("E5", "C4", 0.5), ("G5", "R", 0.5), ("C6", "E4", 0.5), ("D6", "R", 0.5), ("C6", "F4", 1), ("A5", "C4", 1),
            ("G5", "G3", 1), ("E5", "G4", 0.5), ("D5", "R", 0.5), ("C5", "C4", 2),
            ("C5", "C4", 0.5), ("E5", "R", 0.5), ("G5", "G4", 0.5), ("C6", "R", 0.5), ("G5", "E4", 1), ("E5", "C4", 1),
            ("F5", "F4", 0.5), ("A5", "R", 0.5), ("G5", "G3", 0.5), ("B5", "R", 0.5), ("C6", "C4", 2),
        ],
    ),
]


def render_note(buf, start_idx, freq, dur_sec, amp, timbre):
    if freq <= 0.0:
        return
    n = int((dur_sec + 0.40) * SR)
    end = min(len(buf), start_idx + n)
    tau = 0.48 if timbre == "celesta" else (0.28 if timbre == "marimba" else 0.65)
    for i in range(start_idx, end):
        t = (i - start_idx) / SR
        attack = min(1.0, t / 0.008)
        decay = math.exp(-t / tau)
        env = attack * decay
        w = 2.0 * math.pi * freq * t
        if timbre == "celesta":
            val = 0.72 * math.sin(w) + 0.22 * math.sin(2.0 * w) * math.exp(-t * 3.0) + 0.08 * math.sin(3.0 * w) * math.exp(-t * 6.0)
        elif timbre == "marimba":
            val = 0.78 * math.sin(w) + 0.16 * math.sin(4.0 * w) * math.exp(-t * 14.0) + 0.06 * math.sin(2.0 * w)
        else:
            val = 0.84 * math.sin(w) + 0.14 * math.sin(2.0 * w) * math.exp(-t * 2.0)
        buf[i] += amp * env * val


def build_track(filename: str, bpm: int, timbre: str, notes):
    beat_sec = 60.0 / bpm
    total_beats = sum(b for _, _, b in notes)
    total_sec = total_beats * beat_sec + 0.7
    buf = [0.0] * int(total_sec * SR)

    cur_t = 0.05
    for mel, bass, beats in notes:
        dur = beats * beat_sec
        idx = int(cur_t * SR)
        render_note(buf, idx, NOTE_FREQ.get(mel, 0.0), dur, 0.48, timbre)
        render_note(buf, idx, NOTE_FREQ.get(bass, 0.0), dur * 1.15, 0.22, "lullaby")
        cur_t += dur

    peak = max((abs(x) for x in buf), default=1.0)
    scale = 0.86 / max(peak, 1e-6)
    pcm = struct.pack("<" + "h" * len(buf), *(max(-32767, min(32767, int(x * scale * 32767))) for x in buf))

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    out_ogg = OUT_DIR / filename
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
        wav_path = tf.name
    try:
        with wave.open(wav_path, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(SR)
            wf.writeframes(pcm)
        subprocess.run(
            [
                FFMPEG_BIN, "-y", "-loglevel", "error",
                "-i", wav_path,
                "-c:a", "libopus", "-b:a", "16k", "-ac", "1", "-ar", "16000",
                "-frame_duration", "60", "-application", "voip",
                str(out_ogg),
            ],
            check=True,
        )
    finally:
        if os.path.exists(wav_path):
            os.remove(wav_path)

    raw = out_ogg.read_bytes()
    pos = raw.find(b"OpusTags")
    p3 = raw.find(b"OggS", pos)
    seg_n = raw[p3 + 26]
    toc = raw[p3 + 27 + seg_n]
    assert (toc & 0xFC) == 0x58, f"{filename}: bad TOC 0x{toc:02x}"
    print(f"OK {filename}: {len(raw):,} bytes ({len(raw)/1024:.1f} KB), toc=0x{toc:02x}, dur={total_sec:.1f}s")


def main():
    total = 0
    for fn, bpm, timbre, notes in TRACKS:
        build_track(fn, bpm, timbre, notes)
        total += (OUT_DIR / fn).stat().st_size
    print(f"Total 4 work alarm songs: {total:,} bytes ({total/1024:.1f} KB)")


if __name__ == "__main__":
    main()
