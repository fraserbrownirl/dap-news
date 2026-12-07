from __future__ import annotations

import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from news_channel.distribute.records import Clip
from news_channel.distribute.store import ClipQueue
from news_channel.models import BulletinScript

log = logging.getLogger(__name__)


def enqueue_clips_safely(
    *,
    scripts: dict[str, BulletinScript],
    bulletin_id: str,
    scores: dict[str, float],
    source_urls: dict[str, str],
    cfg: dict[str, Any],
    now: datetime | None = None,
    locations: dict[str, str] | None = None,
) -> int:
    """Add rendered story clips to the post queue. Never raises into the air path."""
    dist = cfg.get("distribute") or {}
    if not dist.get("enabled", False):
        return 0
    try:
        return enqueue_rendered(
            scripts=scripts,
            bulletin_id=bulletin_id,
            scores=scores,
            source_urls=source_urls,
            cfg=cfg,
            now=now,
            locations=locations,
        )
    except Exception:
        log.exception("clip enqueue failed")
        return 0


def enqueue_rendered(
    *,
    scripts: dict[str, BulletinScript],
    bulletin_id: str,
    scores: dict[str, float],
    source_urls: dict[str, str],
    cfg: dict[str, Any],
    now: datetime | None = None,
    locations: dict[str, str] | None = None,
) -> int:
    dist = cfg.get("distribute") or {}
    clips_cfg = cfg.get("clips") or {}
    root = Path(clips_cfg.get("output_dir", "output/clips"))
    moment = (now or datetime.now(timezone.utc)).isoformat()
    found: list[Clip] = []
    for lang, script in scripts.items():
        for seg in script.segments:
            if seg.kind != "story":
                continue
            stem = f"{seg.story_id}_{lang}_9x16"
            located = (locations or {}).get(stem, "")
            if located.startswith(("http://", "https://")) or (
                located and Path(located).is_file()
            ):
                stored = located
            else:
                ts = root / bulletin_id / f"{stem}.ts"
                mp4 = root / bulletin_id / f"{stem}.mp4"
                if ts.is_file():
                    stored = ts.as_posix()
                elif mp4.is_file():
                    stored = mp4.as_posix()
                else:
                    continue
            found.append(
                Clip(
                    id=f"{bulletin_id}:{seg.story_id}:{lang}",
                    bulletin_id=bulletin_id,
                    story_id=seg.story_id,
                    language=lang,
                    path=stored,
                    headline=seg.headline,
                    caption=seg.caption,
                    source_url=source_urls.get(seg.story_id, ""),
                    engagement=float(scores.get(seg.story_id, 0)),
                    enqueued_at=moment,
                )
            )
    queue = ClipQueue(Path(dist.get("queue_path", "data/distribute_queue.json")))
    added = queue.add_many(found)
    if added:
        log.info("Queued %d clips for distribution", added)
    return added
