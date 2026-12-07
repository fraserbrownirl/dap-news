from __future__ import annotations

import math
import struct
import wave
from pathlib import Path

from news_channel.tts.base import TtsBackend


class MockTtsBackend(TtsBackend):
    """CPU placeholder: silent audio sized by word count (~150 wpm)."""

    def synthesize(self, text: str, output_wav: Path, *, sample_rate: int) -> float:
        words = max(1, len(text.split()))
        duration = words / 2.5
        n_frames = int(sample_rate * duration)
        output_wav.parent.mkdir(parents=True, exist_ok=True)
        with wave.open(str(output_wav), "w") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sample_rate)
            # faint tone so waveform visuals aren't empty
            amp = 400
            freq = 220.0
            frames = bytearray()
            for i in range(n_frames):
                val = int(amp * math.sin(2 * math.pi * freq * i / sample_rate))
                frames.extend(struct.pack("<h", val))
            wf.writeframes(frames)
        return duration