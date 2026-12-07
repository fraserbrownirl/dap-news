from __future__ import annotations

from dataclasses import dataclass


@dataclass(slots=True)
class Budget:
    """A ceiling shared by every channel that names it (one app, one project)."""

    id: str
    cap: int
    kind: str  # rolling | calendar
    window_sec: int | None = None
    timezone: str = "UTC"


@dataclass(slots=True)
class Channel:
    """One account on one platform. Its cap is that account's cap, not the app's."""

    id: str
    platform: str
    language: str
    daily_cap: int | None = None
    meter: str = "request"  # request | target_day
    timezone: str = "UTC"
    window_sec: int | None = None
    window_cap: int | None = None
    min_lead_days: int = 0
    poster: str = ""
    profile: str = ""
    budget_id: str = ""


@dataclass(slots=True)
class Clip:
    id: str
    bulletin_id: str
    story_id: str
    language: str
    path: str
    headline: str
    caption: str
    source_url: str
    engagement: float
    enqueued_at: str

    def to_json(self) -> dict:
        return {
            "id": self.id,
            "bulletin_id": self.bulletin_id,
            "story_id": self.story_id,
            "language": self.language,
            "path": self.path,
            "headline": self.headline,
            "caption": self.caption,
            "source_url": self.source_url,
            "engagement": self.engagement,
            "enqueued_at": self.enqueued_at,
        }

    @classmethod
    def from_json(cls, data: dict) -> Clip:
        return cls(
            id=str(data["id"]),
            bulletin_id=str(data.get("bulletin_id", "")),
            story_id=str(data.get("story_id", "")),
            language=str(data.get("language", "")),
            path=str(data.get("path", "")),
            headline=str(data.get("headline", "")),
            caption=str(data.get("caption", "")),
            source_url=str(data.get("source_url", "")),
            engagement=float(data.get("engagement") or 0),
            enqueued_at=str(data.get("enqueued_at", "")),
        )


@dataclass(slots=True)
class Post:
    clip_id: str
    story_id: str
    channel_id: str
    budget_id: str
    posted_at: str
    target_date: str
    ok: bool
    receipt: str = ""
    error: str = ""

    def to_json(self) -> dict:
        return {
            "clip_id": self.clip_id,
            "story_id": self.story_id,
            "channel_id": self.channel_id,
            "budget_id": self.budget_id,
            "posted_at": self.posted_at,
            "target_date": self.target_date,
            "ok": self.ok,
            "receipt": self.receipt,
            "error": self.error,
        }

    @classmethod
    def from_json(cls, data: dict) -> Post:
        return cls(
            clip_id=str(data.get("clip_id", "")),
            story_id=str(data.get("story_id", "")),
            channel_id=str(data.get("channel_id", "")),
            budget_id=str(data.get("budget_id", "")),
            posted_at=str(data.get("posted_at", "")),
            target_date=str(data.get("target_date", "")),
            ok=bool(data.get("ok")),
            receipt=str(data.get("receipt", "")),
            error=str(data.get("error", "")),
        )


@dataclass(slots=True)
class Hold:
    """Stop posting to a channel until a time, or for one target day."""

    channel_id: str
    target_date: str
    reason: str
    until: str = ""

    def to_json(self) -> dict:
        return {
            "channel_id": self.channel_id,
            "target_date": self.target_date,
            "reason": self.reason,
            "until": self.until,
        }

    @classmethod
    def from_json(cls, data: dict) -> Hold:
        return cls(
            channel_id=str(data.get("channel_id", "")),
            target_date=str(data.get("target_date", "")),
            reason=str(data.get("reason", "")),
            until=str(data.get("until") or ""),
        )


@dataclass(slots=True)
class Assignment:
    channel_id: str
    platform: str
    clip_id: str
    story_id: str
    language: str
    path: str
    headline: str
    caption: str
    source_url: str
    target_date: str


@dataclass(slots=True)
class SubmitJob:
    channel_id: str
    platform: str
    clip_id: str
    story_id: str
    headline: str
    caption: str
    source_url: str
    target_date: str
    path: str
    profile: str


@dataclass(slots=True)
class Receipt:
    ok: bool
    external_id: str
    detail: str = ""
