from __future__ import annotations

import subprocess
from pathlib import Path


def _run(cmd: list[str]) -> None:
    subprocess.run(cmd, check=True, capture_output=True, text=True)


def remux_mp4_to_ts(mp4: Path, ts: Path) -> None:
    """Store the clip as MPEG-TS. Copy the video bitstream; re-encode only if copy fails.

    Same two-rung remux meme.tg uses: `-c:v copy` plus `h264_mp4toannexb`, then
    libx264 if the provider file will not copy into MPEG-TS.
    """
    copy = [
        "ffmpeg",
        "-y",
        "-i",
        str(mp4),
        "-map",
        "0:v:0",
        "-map",
        "0:a:0",
        "-c:v",
        "copy",
        "-c:a",
        "aac",
        "-ar",
        "48000",
        "-ac",
        "2",
        "-bsf:v",
        "h264_mp4toannexb",
        "-f",
        "mpegts",
        str(ts),
    ]
    try:
        _run(copy)
        return
    except subprocess.CalledProcessError:
        if ts.exists():
            ts.unlink()
    fallback = [
        "ffmpeg",
        "-y",
        "-i",
        str(mp4),
        "-map",
        "0:v:0",
        "-map",
        "0:a:0",
        "-c:v",
        "libx264",
        "-preset",
        "fast",
        "-crf",
        "23",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-ar",
        "48000",
        "-ac",
        "2",
        "-f",
        "mpegts",
        str(ts),
    ]
    _run(fallback)


def remux_ts_to_mp4(ts: Path, mp4: Path) -> None:
    """Export temp for a poster. Stream copy plus faststart, no second encode."""
    _run(
        [
            "ffmpeg",
            "-y",
            "-i",
            str(ts),
            "-c",
            "copy",
            "-movflags",
            "+faststart",
            str(mp4),
        ]
    )
