from __future__ import annotations

import logging
import os
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.request import urlopen

from news_channel.media.r2 import R2Store, r2_from_config
from news_channel.media.remux import remux_mp4_to_ts, remux_ts_to_mp4

log = logging.getLogger(__name__)


def settle_rendered(
    mp4s: list[Path],
    cfg: dict[str, Any],
    *,
    store: R2Store | None = None,
) -> dict[str, str]:
    """Turn each rendered MP4 into the stored MPEG-TS object and delete the MP4.

    The returned map is keyed by the file stem (`story_en_9x16`). The value is
    the R2 URL when object storage is configured, otherwise the local `.ts` path.
    A failed remux leaves that MP4 in place so the clip is not lost.
    """
    r2 = store if store is not None else r2_from_config(cfg)
    prefix = str(((cfg.get("media") or {}).get("r2") or {}).get("prefix") or "clips").strip("/")
    locations: dict[str, str] = {}
    for mp4 in mp4s:
        try:
            locations[mp4.stem] = _settle_one(mp4, r2, prefix)
        except Exception:
            log.exception("clip settle failed for %s", mp4)
            if mp4.is_file():
                locations[mp4.stem] = mp4.as_posix()
    return locations


def _settle_one(mp4: Path, r2: R2Store | None, prefix: str) -> str:
    ts = mp4.with_suffix(".ts")
    remux_mp4_to_ts(mp4, ts)
    mp4.unlink(missing_ok=True)
    if r2 is None:
        return ts.as_posix()
    key = f"{prefix}/{mp4.parent.name}/{ts.name}"
    try:
        url = r2.put(key, ts.read_bytes(), "video/mp2t")
    except Exception:
        log.exception("R2 PUT failed; keeping local ts %s", ts)
        return ts.as_posix()
    ts.unlink(missing_ok=True)
    return url


def mp4_for_post(location: str, *, fetch: Callable[[str], bytes] | None = None) -> tuple[Path, Callable[[], None]]:
    """Remux a stored TS into a temporary faststart MP4. The cleanup deletes only temps.

    An MP4 path that is already a local file is returned unchanged. That is the
    fallback when settle could not replace the render.
    """
    temps: list[Path] = []

    def cleanup() -> None:
        for path in temps:
            path.unlink(missing_ok=True)

    if location.startswith(("http://", "https://")):
        raw = fetch(location) if fetch else _fetch(location)
        fd, name = tempfile.mkstemp(suffix=".ts")
        os.close(fd)
        ts = Path(name)
        ts.write_bytes(raw)
        temps.append(ts)
    else:
        src = Path(location)
        if src.suffix == ".mp4" and src.is_file():
            return src, cleanup
        ts = src
    fd, name = tempfile.mkstemp(suffix=".mp4")
    os.close(fd)
    out = Path(name)
    temps.append(out)
    try:
        remux_ts_to_mp4(ts, out)
    except Exception:
        cleanup()
        raise
    return out, cleanup


def _fetch(url: str) -> bytes:
    with urlopen(url, timeout=60) as response:
        return response.read()
