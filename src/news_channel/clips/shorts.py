from __future__ import annotations

import logging
import shutil
import subprocess
from pathlib import Path
from typing import Any

from news_channel.models import BulletinScript, StoryTiming

log = logging.getLogger(__name__)


def render_story_clips(
    *,
    bulletin_mp4: Path,
    scripts: dict[str, BulletinScript],
    timings: list[StoryTiming],
    bulletin_id: str,
    cfg: dict[str, Any],
) -> list[Path]:
    if not cfg.get("clips", {}).get("enabled", True):
        return []
    if shutil.which("ffmpeg") is None:
        log.warning("ffmpeg missing; skipping clips")
        return []

    clips_cfg = cfg.get("clips", {})
    out_root = Path(clips_cfg.get("output_dir", "output/clips")) / bulletin_id
    out_root.mkdir(parents=True, exist_ok=True)
    w = int(clips_cfg.get("width", 1080))
    h = int(clips_cfg.get("height", 1920))

    outputs: list[Path] = []
    for lang, script in scripts.items():
        timing_by_id = {t.story_id: t for t in timings}
        for seg in script.segments:
            if seg.kind != "story":
                continue
            t = timing_by_id.get(seg.story_id)
            if not t:
                continue
            duration = max(3.0, t.end_sec - t.start_sec)
            out = out_root / f"{seg.story_id}_{lang}_9x16.mp4"
            headline = (
                seg.headline[:80]
                .replace("\\", "\\\\")
                .replace(":", "\\:")
                .replace("'", "\\'")
                .replace(",", "\\,")
                .replace("%", "\\%")
            )
            font = "/System/Library/Fonts/Supplemental/Arial.ttf"
            font_opt = f":fontfile='{font}'" if Path(font).is_file() else ""
            vf = (
                f"crop=min(iw\\,ih*9/16):ih,scale={w}:{h},"
                f"drawtext=text='{headline}':"
                f"x=(w-text_w)/2:y=h-120:fontsize=32:fontcolor=white{font_opt}"
            )
            cmd = [
                "ffmpeg",
                "-y",
                "-ss",
                str(t.start_sec),
                "-i",
                str(bulletin_mp4),
                "-t",
                str(duration),
                "-map",
                "0:v:0",
                "-map",
                f"0:a:{list(scripts.keys()).index(lang)}",
                "-vf",
                vf,
                "-c:v",
                "libx264",
                "-preset",
                "veryfast",
                "-c:a",
                "aac",
                str(out),
            ]
            subprocess.run(cmd, check=True, capture_output=True, text=True)
            outputs.append(out)
    log.info("Rendered %d vertical clips", len(outputs))
    return outputs