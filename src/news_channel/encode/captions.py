from __future__ import annotations

from pathlib import Path

from news_channel.models import BulletinScript, StoryTiming


def _ts(seconds: float) -> str:
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = seconds % 60
    return f"{h:02d}:{m:02d}:{s:06.3f}".replace(".", ",")


def write_webvtt(
    script: BulletinScript,
    timings: list[StoryTiming],
    output: Path,
    *,
    intro_end: float,
    outro_start: float,
) -> None:
    lines = ["WEBVTT", ""]
    lines.append(f"00:00:00.000 --> {_ts(intro_end)}")
    lines.append(script.intro)
    lines.append("")

    timing_by_id = {t.story_id: t for t in timings}
    for seg in script.segments:
        t = timing_by_id.get(seg.story_id)
        if not t:
            continue
        lines.append(f"{_ts(t.start_sec)} --> {_ts(t.end_sec)}")
        lines.append(seg.caption)
        lines.append("")

    lines.append(f"{_ts(outro_start)} --> {_ts(outro_start + 30)}")
    lines.append(script.outro)
    lines.append("")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text("\n".join(lines), encoding="utf-8")