from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path


class SeenStore:
    """Persist aired story IDs/URLs so ingest skips repeats."""

    def __init__(self, path: Path, retention_days: int = 14) -> None:
        self.path = path
        self.retention_days = retention_days
        self._data: dict[str, str] = {}
        self._load()

    def _load(self) -> None:
        if not self.path.is_file():
            self._data = {}
            return
        raw = json.loads(self.path.read_text(encoding="utf-8"))
        self._data = {str(k): str(v) for k, v in (raw.get("seen") or {}).items()}

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"seen": self._data, "updated_at": datetime.now(timezone.utc).isoformat()}
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def _prune(self) -> None:
        cutoff = datetime.now(timezone.utc) - timedelta(days=self.retention_days)
        kept: dict[str, str] = {}
        for key, iso in self._data.items():
            try:
                ts = datetime.fromisoformat(iso.replace("Z", "+00:00"))
            except ValueError:
                continue
            if ts >= cutoff:
                kept[key] = iso
        self._data = kept

    def is_seen(self, key: str) -> bool:
        return key in self._data

    def mark_many(self, keys: list[str]) -> None:
        now = datetime.now(timezone.utc).isoformat()
        for key in keys:
            if key:
                self._data[key] = now
        self._prune()
        self._save()