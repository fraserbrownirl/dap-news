from __future__ import annotations

from abc import ABC, abstractmethod
from pathlib import Path


class TtsBackend(ABC):
    @abstractmethod
    def synthesize(self, text: str, output_wav: Path, *, sample_rate: int) -> float:
        """Return duration in seconds."""