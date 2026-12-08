from __future__ import annotations

import logging
import shutil
import subprocess
from pathlib import Path

from news_channel.tts.base import TtsBackend

log = logging.getLogger(__name__)


class KokoroBackend(TtsBackend):
    """Kokoro-82M via optional `kokoro` CLI or Python package on CPU."""

    def __init__(self, voice: str, model_path: str | None = None) -> None:
        self.voice = voice
        self.model_path = model_path

    def synthesize(self, text: str, output_wav: Path, *, sample_rate: int) -> float:
        output_wav.parent.mkdir(parents=True, exist_ok=True)
        if shutil.which("kokoro"):
            subprocess.run(
                [
                    "kokoro",
                    "--voice",
                    self.voice,
                    "--output",
                    str(output_wav),
                    "--text",
                    text,
                ],
                check=True,
                capture_output=True,
                text=True,
            )
        else:
            try:
                from news_channel.tts._kokoro_runtime import render_kokoro  # type: ignore

                render_kokoro(
                    text,
                    output_wav,
                    voice=self.voice,
                    model_path=self.model_path,
                    sample_rate=sample_rate,
                )
            # Optional legacy engines can fail at arbitrary import or runtime boundaries.
            except Exception as exc:  # noqa: BLE001
                log.warning("Kokoro unavailable (%s); falling back to mock", exc)
                from news_channel.tts.mock_backend import MockTtsBackend

                return MockTtsBackend().synthesize(text, output_wav, sample_rate=sample_rate)

        from news_channel.encode.audio_util import wav_duration

        return wav_duration(output_wav)