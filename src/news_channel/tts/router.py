from __future__ import annotations

import logging
import wave
from pathlib import Path
from typing import Any

from news_channel.models import BulletinScript, StoryTiming
from news_channel.tts.kokoro_backend import KokoroBackend
from news_channel.tts.mms_backend import MmsBackend
from news_channel.tts.mock_backend import MockTtsBackend
from news_channel.tts.piper_backend import PiperBackend

log = logging.getLogger(__name__)


def _backend_for(lang: str, cfg: dict[str, Any]):
    tts = cfg.get("tts", {})
    voices = tts.get("voices") or {}
    voice_cfg = voices.get(lang) or {"engine": "mock"}
    engine = str(voice_cfg.get("engine", "mock")).lower()
    if engine == "kokoro":
        return KokoroBackend(
            voice=str(voice_cfg.get("voice", "af_heart")),
            model_path=tts.get("kokoro", {}).get("model_path"),
        )
    if engine == "piper":
        return PiperBackend(
            binary=str(tts.get("piper", {}).get("binary", "piper")),
            model_path=str(voice_cfg.get("model_path", "")),
        )
    if engine == "mms":
        return MmsBackend(
            model_id_template=str(tts.get("mms", {}).get("model_id", "facebook/mms-tts-{lang}")),
            lang=lang,
        )
    return MockTtsBackend()


def _concat_wavs(parts: list[Path], out: Path, sample_rate: int) -> float:
    frames = b""
    for part in parts:
        with wave.open(str(part), "rb") as wf:
            if wf.getframerate() != sample_rate:
                raise ValueError(f"Sample rate mismatch in {part}")
            frames += wf.readframes(wf.getnframes())
    out.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(out), "wb") as out_wf:
        out_wf.setnchannels(1)
        out_wf.setsampwidth(2)
        out_wf.setframerate(sample_rate)
        out_wf.writeframes(frames)
    return len(frames) / (sample_rate * 2)


def synthesize_bulletin(
    script: BulletinScript,
    work_dir: Path,
    cfg: dict[str, Any],
) -> tuple[Path, float, list[StoryTiming]]:
    tts_cfg = cfg.get("tts", {})
    sample_rate = int(tts_cfg.get("sample_rate", 24000))
    backend = _backend_for(script.language, cfg)
    lang_dir = work_dir / script.language / "audio_parts"
    lang_dir.mkdir(parents=True, exist_ok=True)

    timings: list[StoryTiming] = []
    parts: list[Path] = []
    cursor = 0.0

    def render_block(name: str, text: str) -> None:
        nonlocal cursor
        part = lang_dir / f"{name}.wav"
        dur = backend.synthesize(text, part, sample_rate=sample_rate)
        parts.append(part)
        cursor += dur

    render_block("intro", script.intro)
    for idx, seg in enumerate(script.segments):
        start = cursor
        render_block(f"story_{idx}", seg.spoken)
        timings.append(StoryTiming(story_id=seg.story_id, start_sec=start, end_sec=cursor))
    render_block("outro", script.outro)

    out = work_dir / script.language / "bulletin.wav"
    total = _concat_wavs(parts, out, sample_rate)
    return out, total, timings