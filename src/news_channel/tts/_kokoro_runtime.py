"""CPU Kokoro-82M via kokoro-onnx. Models live in models/kokoro/."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import soundfile as sf

_KOKORO = None
_LOADED: tuple[str, str] | None = None


def render_kokoro(
    text: str,
    output_wav: Path,
    *,
    voice: str,
    model_path: str | None,
    sample_rate: int,
) -> None:
    global _KOKORO, _LOADED
    root = Path(model_path or "models/kokoro")
    onnx = root / "kokoro-v1.0.int8.onnx"
    if not onnx.is_file():
        onnx = root / "kokoro-v1.0.onnx"
    voices = root / "voices-v1.0.bin"
    if not onnx.is_file() or not voices.is_file():
        raise FileNotFoundError(f"Kokoro models missing in {root}")

    key = (str(onnx), str(voices))
    if _KOKORO is None or _LOADED != key:
        from kokoro_onnx import Kokoro

        _KOKORO = Kokoro(str(onnx), str(voices))
        _LOADED = key

    lang = "en-us"
    if voice.startswith("ef_") or voice.startswith("em_"):
        lang = "es"
    elif voice.startswith("ff_"):
        lang = "fr-fr"
    samples, rate = _KOKORO.create(text, voice=voice, speed=1.0, lang=lang)
    if rate != sample_rate and sample_rate > 0 and len(samples):
        # Keep the model's native rate; the muxer resamples on encode.
        pass
    output_wav.parent.mkdir(parents=True, exist_ok=True)
    sf.write(str(output_wav), np.asarray(samples), rate)
