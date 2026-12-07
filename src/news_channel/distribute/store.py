from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from news_channel.distribute.records import Clip, Hold, Post


def _parse_dt(value: str) -> datetime:
    text = value.replace("Z", "+00:00")
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


class ClipQueue:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.clips: dict[str, Clip] = {}
        self._load()

    def _load(self) -> None:
        if not self.path.is_file():
            self.clips = {}
            return
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        self.clips = {row["id"]: Clip.from_json(row) for row in raw.get("clips") or []}

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "clips": [clip.to_json() for clip in self.clips.values()],
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def add_many(self, clips: list[Clip]) -> int:
        added = 0
        for clip in clips:
            if clip.id in self.clips:
                continue
            self.clips[clip.id] = clip
            added += 1
        if added:
            self._save()
        return added

    def all(self) -> list[Clip]:
        return list(self.clips.values())

    def prune(self, now: datetime, retain_days: int) -> int:
        cutoff = now - timedelta(days=retain_days)
        kept: dict[str, Clip] = {}
        dropped = 0
        for clip_id, clip in self.clips.items():
            try:
                enqueued = _parse_dt(clip.enqueued_at)
            except ValueError:
                dropped += 1
                continue
            if enqueued < cutoff:
                dropped += 1
                continue
            kept[clip_id] = clip
        if dropped:
            self.clips = kept
            self._save()
        return dropped


class Ledger:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.posts: list[Post] = []
        self.holds: list[Hold] = []
        self._load()

    def _load(self) -> None:
        if not self.path.is_file():
            self.posts = []
            self.holds = []
            return
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        self.posts = [Post.from_json(row) for row in raw.get("posts") or []]
        self.holds = [Hold.from_json(row) for row in raw.get("holds") or []]

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "posts": [post.to_json() for post in self.posts],
            "holds": [hold.to_json() for hold in self.holds],
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def append(self, post: Post) -> None:
        self.posts.append(post)
        self._save()

    def hold(self, channel_id: str, target_date: str, reason: str, *, until: str = "") -> None:
        for existing in self.holds:
            if existing.channel_id != channel_id:
                continue
            if until and existing.until:
                return
            if not until and not existing.until and existing.target_date == target_date:
                return
        self.holds.append(
            Hold(channel_id=channel_id, target_date=target_date, reason=reason, until=until)
        )
        self._save()
