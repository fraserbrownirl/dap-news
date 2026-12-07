from __future__ import annotations

import json
import logging
import shutil
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)


def promote_bulletin(artifact_dir: Path, current_dir: Path, *, bulletin_id: str) -> None:
    """Atomically point the live stream at a finished bulletin."""
    current_dir.mkdir(parents=True, exist_ok=True)
    src_mp4 = artifact_dir / "bulletin.mp4"
    src_master = artifact_dir / "hls" / "master.m3u8"
    if not src_mp4.is_file():
        raise FileNotFoundError(src_mp4)

    tmp = current_dir / "bulletin.next.mp4"
    shutil.copy2(src_mp4, tmp)
    tmp.replace(current_dir / "bulletin.mp4")

    meta = {
        "bulletin_id": bulletin_id,
        "video": str(current_dir / "bulletin.mp4"),
        "master": None,
    }
    if src_master.is_file():
        hls_live = current_dir / "hls"
        hls_live.mkdir(exist_ok=True)
        for f in (artifact_dir / "hls").glob("*"):
            dest = hls_live / f.name
            shutil.copy2(f, dest)
        meta["master"] = str(hls_live / "master.m3u8")

    manifest = current_dir / "manifest.next.json"
    manifest.write_text(json.dumps(meta, indent=2), encoding="utf-8")
    manifest.replace(current_dir / "manifest.json")
    log.info("Promoted bulletin %s to live slot", bulletin_id)


def stream_supervisor_cmd(cfg: dict[str, Any], current_dir: Path) -> list[str]:
    """Loop the current bulletin into a sliding HLS window (the picture).

    Listener scale is the shared audio mount (`serve_current`): one encode
    per language, not a copy of the picture per viewer.
    """
    stream = cfg.get("stream", {})
    hls_dir = Path(stream.get("output_dir", "output/hls"))
    seg = int(stream.get("segment_duration_sec", 4))
    src = current_dir / "bulletin.mp4"
    return [
        "ffmpeg",
        "-re",
        "-stream_loop",
        "-1",
        "-i",
        str(src),
        "-c",
        "copy",
        "-f",
        "hls",
        "-hls_time",
        str(seg),
        "-hls_list_size",
        str(stream.get("playlist_size", 6)),
        "-hls_flags",
        "delete_segments+append_list+omit_endlist",
        str(hls_dir / "live.m3u8"),
    ]