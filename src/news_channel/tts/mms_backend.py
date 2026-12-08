from __future__ import annotations

import logging
from pathlib import Path

from news_channel.tts.base import TtsBackend

log = logging.getLogger(__name__)


class MmsBackend(TtsBackend):
    """Meta MMS-TTS for languages without Kokoro/Piper voices."""

    def __init__(self, model_id_template: str, lang: str) -> None:
        self.model_id = model_id_template.format(lang=lang)

    def synthesize(self, text: str, output_wav: Path, *, sample_rate: int) -> float:
        try:
            import soundfile as sf
            import torch
            from transformers import AutoTokenizer, VitsModel
        except ImportError as exc:
            log.warning("MMS dependencies missing: %s", exc)
            from news_channel.tts.mock_backend import MockTtsBackend

            return MockTtsBackend().synthesize(text, output_wav, sample_rate=sample_rate)

        tokenizer = AutoTokenizer.from_pretrained(self.model_id)
        model = VitsModel.from_pretrained(self.model_id)
        inputs = tokenizer(text, return_tensors="pt")
        with torch.no_grad():
            audio = model(**inputs).waveform.squeeze().numpy()
        output_wav.parent.mkdir(parents=True, exist_ok=True)
        sf.write(str(output_wav), audio, model.config.sampling_rate)
        return len(audio) / float(model.config.sampling_rate)