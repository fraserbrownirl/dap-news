"""Explicit types for the canonical story, visual beats, and localized output."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(frozen=True)
class Story:
    """One normalized saved News Pulse story."""

    id: str
    title: str
    synopsis: str
    url: str
    why_it_matters: str = ""
    pulse: str = ""
    room: str = ""
    also: tuple[str, ...] = ()
    published_at: str = ""

    @classmethod
    def from_dict(cls, data: dict) -> Story:
        raw_also = data.get("also") or ()
        also = tuple(str(u).strip() for u in raw_also if isinstance(u, str) and u.strip())
        return cls(
            id=_require_str(data, "id"),
            title=_require_str(data, "title"),
            synopsis=_require_str(data, "synopsis"),
            url=_require_str(data, "url"),
            why_it_matters=str(data.get("whyItMatters") or ""),
            pulse=str(data.get("pulse") or ""),
            room=str(data.get("room") or ""),
            also=also,
            published_at=str(data.get("publishedAt") or data.get("published_at") or ""),
        )


@dataclass(frozen=True)
class VisualBeat:
    """One visual beat: an inclusive, zero-based sentence range plus a brief."""

    id: str
    sentence_start: int
    sentence_end: int
    text: str
    visual_brief: str = ""
    author: str = ""
    url: str = ""
    source_kind: str = ""

    @property
    def sentence_count(self) -> int:
        return self.sentence_end - self.sentence_start + 1


@dataclass(frozen=True)
class LocalizedBeat:
    """A beat's localized text; the beat ID and source provenance come from the English beat."""

    id: str
    sentence_start: int
    sentence_end: int
    text: str
    author: str = ""
    url: str = ""
    source_kind: str = ""


@dataclass(frozen=True)
class BroadcastDocument:
    """A canonical or localized broadcast document written to disk."""

    story_id: str
    url: str
    headline: str
    caption: str
    language: str
    beats: list[VisualBeat] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "story_id": self.story_id,
            "url": self.url,
            "language": self.language,
            "headline": self.headline,
            "caption": self.caption,
            "beats": [
                {
                    "id": beat.id,
                    "sentence_start": beat.sentence_start,
                    "sentence_end": beat.sentence_end,
                    "text": beat.text,
                    **({"visual_brief": beat.visual_brief} if isinstance(beat, VisualBeat) else {}),
                    **({"author": beat.author} if beat.author else {}),
                    **({"url": beat.url} if beat.url else {}),
                    **({"source_kind": beat.source_kind} if beat.source_kind else {}),
                }
                for beat in self.beats
            ],
        }


def document_from_dict(data: dict) -> BroadcastDocument:
    """Rebuild a document written by ``BroadcastDocument.to_dict``."""
    english = data["language"] == "en"
    beats = [
        VisualBeat(
            id=beat["id"],
            sentence_start=beat["sentence_start"],
            sentence_end=beat["sentence_end"],
            text=beat["text"],
            visual_brief=beat.get("visual_brief", ""),
            author=beat.get("author", ""),
            url=beat.get("url", ""),
            source_kind=beat.get("source_kind", ""),
        )
        if english
        else LocalizedBeat(
            id=beat["id"],
            sentence_start=beat["sentence_start"],
            sentence_end=beat["sentence_end"],
            text=beat["text"],
            author=beat.get("author", ""),
            url=beat.get("url", ""),
            source_kind=beat.get("source_kind", ""),
        )
        for beat in data["beats"]
    ]
    return BroadcastDocument(
        story_id=data["story_id"],
        url=data["url"],
        headline=data["headline"],
        caption=data["caption"],
        language=data["language"],
        beats=beats,  # type: ignore[arg-type]
    )


def _require_str(data: dict, key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"story field {key!r} is required and must be a non-empty string")
    return value
