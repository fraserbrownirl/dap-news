from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from news_channel.models import BulletinScript, StoryTiming


@dataclass(slots=True)
class VisualRequest:
    script: BulletinScript
    timings: list[StoryTiming]
    audio_duration: float
    output_path: Path


class VisualRenderer(Protocol):
    """Swappable visuals stage (idle anchor now; lip sync / b-roll later)."""

    def render(self, request: VisualRequest) -> Path: ...