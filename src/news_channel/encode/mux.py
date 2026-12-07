from __future__ import annotations

import json
import logging
import shutil
import subprocess
from pathlib import Path
from typing import Any

from news_channel.models import BulletinArtifact, LanguageTrack, StoryTiming

log = logging.getLogger(__name__)


def _run(cmd: list[str]) -> None:
    log.debug("ffmpeg %s", " ".join(cmd))
    subprocess.run(cmd, check=True, capture_output=True, text=True)


def build_video_track(
    *,
    visual_path: Path,
    duration: float,
    audio_path: Path,
    output: Path,
    cfg: dict[str, Any],
) -> None:
    enc = cfg.get("encode", {})
    vf = []
    vis = cfg.get("visuals", {})
    if vis.get("waveform"):
        vf.append(
            "[1:a]showwaves=s=1920x120:mode=line:rate=25:colors=0x66CCFF[vwaves];"
            "[0:v][vwaves]overlay=W-w-40:H-h-40:format=auto[v]"
        )
        map_v = "[v]"
    else:
        map_v = "0:v"

    cmd = [
        "ffmpeg",
        "-y",
        "-stream_loop",
        "-1",
        "-i",
        str(visual_path),
        "-i",
        str(audio_path),
        "-t",
        str(duration),
    ]
    if vf:
        cmd.extend(["-filter_complex", "".join(vf), "-map", map_v])
    else:
        cmd.extend(["-map", "0:v"])
    cmd.extend(
        [
            "-map",
            "1:a",
            "-c:v",
            enc.get("video_codec", "libx264"),
            "-preset",
            enc.get("preset", "veryfast"),
            "-crf",
            str(enc.get("crf", 23)),
            "-c:a",
            enc.get("audio_codec", "aac"),
            "-b:a",
            enc.get("audio_bitrate", "128k"),
            "-shortest",
            str(output),
        ]
    )
    _run(cmd)


def mux_multilingual_bulletin(
    *,
    bulletin_id: str,
    primary_video: Path,
    tracks: list[LanguageTrack],
    timings: list[StoryTiming],
    script_paths: dict[str, str],
    duration: float,
    output_mp4: Path,
    hls_dir: Path | None,
    cfg: dict[str, Any],
) -> BulletinArtifact:
    if shutil.which("ffmpeg") is None:
        raise RuntimeError("ffmpeg is required for multiplex encoding")

    output_mp4.parent.mkdir(parents=True, exist_ok=True)
    cmd = ["ffmpeg", "-y", "-i", str(primary_video)]
    for tr in tracks:
        cmd.extend(["-i", tr.audio_path])
    for tr in tracks:
        cmd.extend(["-i", tr.subtitle_path])

    cmd.extend(["-map", "0:v"])
    for i, tr in enumerate(tracks):
        cmd.extend(["-map", f"{1 + i}:a"])
        cmd.extend([f"-metadata:s:a:{i}", f"language={tr.language}"])
        if i == 0:
            cmd.extend([f"-disposition:a:{i}", "default"])

    sub_base = 1 + len(tracks)
    for i, tr in enumerate(tracks):
        idx = sub_base + i
        cmd.extend(["-map", f"{idx}:s"])
        cmd.extend([f"-metadata:s:s:{i}", f"language={tr.language}"])

    enc = cfg.get("encode", {})
    cmd.extend(
        [
            "-c:v",
            "copy",
            "-c:a",
            enc.get("audio_codec", "aac"),
            "-b:a",
            enc.get("audio_bitrate", "128k"),
            "-c:s",
            "mov_text",
            str(output_mp4),
        ]
    )
    _run(cmd)

    master: str | None = None
    if hls_dir is not None and cfg.get("stream", {}).get("hls_audio_groups"):
        master = package_hls(output_mp4, hls_dir, cfg, tracks)

    return BulletinArtifact(
        bulletin_id=bulletin_id,
        video_path=str(output_mp4),
        master_path=master,
        tracks=tracks,
        script_paths=script_paths,
        timings=timings,
        duration_sec=duration,
    )


def package_hls(
    mp4: Path,
    hls_dir: Path,
    cfg: dict[str, Any],
    tracks: list[LanguageTrack],
) -> str:
    stream = cfg.get("stream", {})
    hls_dir.mkdir(parents=True, exist_ok=True)
    seg = int(stream.get("segment_duration_sec", 4))

    var_parts = ["v:0,agroup:audio"]
    for i, tr in enumerate(tracks):
        default = ",default:yes" if i == 0 else ""
        var_parts.append(f"a:{i},agroup:audio,language:{tr.language},name:{tr.language}{default}")

    master = hls_dir / "master.m3u8"
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(mp4),
        "-map",
        "0:v",
    ]
    for i in range(len(tracks)):
        cmd.extend(["-map", f"0:a:{i}"])
    cmd.extend(
        [
            "-c:v",
            "copy",
            "-c:a",
            "aac",
            "-f",
            "hls",
            "-hls_time",
            str(seg),
            "-hls_list_size",
            "0",
            "-hls_playlist_type",
            "vod",
            "-master_pl_name",
            master.name,
            "-var_stream_map",
            " ".join(var_parts),
            str(hls_dir / "stream_%v.m3u8"),
        ]
    )
    _run(cmd)
    (hls_dir / "current.json").write_text(
        json.dumps({"source": str(mp4), "master": str(master)}),
        encoding="utf-8",
    )
    return str(master)