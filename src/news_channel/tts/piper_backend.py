from __future__ import annotations

import logging
import shutil
import subprocess
from pathlib import Path

from news_channel.tts.base import TtsBackend

log = logging.getLogger(__name__)


class PiperBackend(TtsBackend):
    def __init__(self, binary: str, model_path: str) -> None:
        self.binary = binary
        self.model_path = model_path

    def synthesize(self, text: str, output_wav: Path, *, sample_rate: int) -> float:
        output_wav.parent.mkdir(parents=True, exist_ok=True)
        if not shutil.which(self.binary):
            log.warning("Piper binary missing; mock TTS")
            from news_channel.tts.mock_backend import MockTtsBackend

            return MockTtsBackend().synthesize(text, output_wav, sample_rate=sample_rate)

        subprocess.run(
            [
                self.binary,
                "--model",
                self.model_path,
                "--output_file",
                str(output_wav),
            ],
            input=text,
            text=True,
            check=True,
            capture_output=True,
        )
        from news_channel.encode.audio_util import wav_duration

        return wav_duration(output_wav)