from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any


@dataclass(slots=True)
class PulseStory:
    """Normalized story from News Pulse JSON or RSS."""

    id: str
    headline: str
    summary: str
    source_name: str
    source_url: str
    topics: list[str]
    published_at: datetime | None = None
    engagement_score: float = 0.0
    raw: dict[str, Any] = field(default_factory=dict)

    @property
    def dedupe_key(self) -> str:
        return self.source_url or self.id


@dataclass(slots=True)
class ScriptSegment:
    headline: str
    spoken: str
    caption: str
    source: str
    story_id: str
    room_id: str = ""
    room_name: str = ""
    anchor: str = ""
    kind: str = "story"


@dataclass(slots=True)
class BulletinScript:
    language: str
    intro: str
    outro: str
    segments: list[ScriptSegment]
    generated_at: datetime = field(
        default_factory=lambda: datetime.now(UTC).replace(tzinfo=None)
    )

    def to_json(self) -> dict[str, Any]:
        return {
            "language": self.language,
            "generated_at": self.generated_at.replace(tzinfo=None).isoformat() + "Z",
            "intro": self.intro,
            "outro": self.outro,
            "segments": [
                {
                    "story_id": s.story_id,
                    "headline": s.headline,
                    "spoken": s.spoken,
                    "caption": s.caption,
                    "source": s.source,
                    "room_id": s.room_id,
                    "room_name": s.room_name,
                    "anchor": s.anchor,
                    "kind": s.kind,
                }
                for s in self.segments
            ],
        }

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> BulletinScript:
        gen = data.get("generated_at")
        if not gen:
            generated_at = datetime.now(UTC).replace(tzinfo=None)
        else:
            gen = gen.removesuffix("Z")
            generated_at = datetime.fromisoformat(gen)
        return cls(
            language=data["language"],
            intro=data["intro"],
            outro=data["outro"],
            generated_at=generated_at,
            segments=[
                ScriptSegment(
                    story_id=s["story_id"],
                    headline=s["headline"],
                    spoken=s["spoken"],
                    caption=s["caption"],
                    source=s["source"],
                    room_id=s.get("room_id", ""),
                    room_name=s.get("room_name", ""),
                    anchor=s.get("anchor", ""),
                    kind=s.get("kind", "story"),
                )
                for s in data["segments"]
            ],
        )


@dataclass(slots=True)
class StoryTiming:
    story_id: str
    start_sec: float
    end_sec: float


@dataclass(slots=True)
class LanguageTrack:
    language: str
    audio_path: str
    subtitle_path: str


@dataclass(slots=True)
class BulletinArtifact:
    bulletin_id: str
    video_path: str
    master_path: str | None
    tracks: list[LanguageTrack]
    script_paths: dict[str, str]
    timings: list[StoryTiming]
    duration_sec: float