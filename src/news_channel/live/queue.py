from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .editions import Edition, parse_time


def utcnow() -> datetime:
    return datetime.now(UTC)


DEFAULT_MAX_ATTEMPTS = 3


class EditionQueue:
    def __init__(self, path: str | Path, *, max_attempts: int = DEFAULT_MAX_ATTEMPTS):
        self.path = Path(path)
        self.max_attempts = max_attempts
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), isolation_level=None, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS editions (
                id TEXT PRIMARY KEY,
                pulse TEXT NOT NULL,
                room TEXT NOT NULL,
                edition_at TEXT,
                observed_at TEXT NOT NULL,
                arrival INTEGER NOT NULL,
                state TEXT NOT NULL,
                payload TEXT NOT NULL,
                artifact_path TEXT,
                attempts INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS pulse_turns (
                pulse TEXT PRIMARY KEY,
                last_turn INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS metadata (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS story_sources (
                pulse TEXT NOT NULL,
                story_id TEXT NOT NULL,
                url TEXT NOT NULL,
                position INTEGER NOT NULL,
                observed_at TEXT NOT NULL,
                PRIMARY KEY (pulse, story_id, url)
            );
            INSERT INTO metadata(key, value)
            VALUES ('turn', '0')
            ON CONFLICT(key) DO NOTHING;
            """
        )
        columns = {row["name"] for row in self.db.execute("PRAGMA table_info(editions)").fetchall()}
        if "attempts" not in columns:
            self.db.execute("ALTER TABLE editions ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0")

    def close(self) -> None:
        self.db.close()

    def recover(self) -> None:
        self.db.execute("UPDATE editions SET state='pending' WHERE state='preparing'")

    def observe(self, editions: list[Edition], now: datetime | None = None) -> list[str]:
        observed = (now or utcnow()).isoformat()
        inserted = []
        self.db.execute("BEGIN IMMEDIATE")
        try:
            arrival = self.db.execute("SELECT COALESCE(MAX(arrival), 0) FROM editions").fetchone()[
                0
            ]
            for edition in editions:
                if self.db.execute("SELECT 1 FROM editions WHERE id=?", (edition.id,)).fetchone():
                    continue
                if edition.edition_at is not None:
                    existing_rows = self.db.execute(
                        """
                        SELECT edition_at FROM editions
                        WHERE pulse=? AND state IN ('pending','preparing','ready')
                        """,
                        (edition.pulse,),
                    ).fetchall()
                    newer_present = any(
                        (existing_at := parse_time(row["edition_at"])) is not None
                        and edition.edition_at < existing_at
                        for row in existing_rows
                    )
                    if newer_present:
                        continue
                self.db.execute(
                    """
                    UPDATE editions SET state='superseded'
                    WHERE pulse=? AND state IN ('pending','preparing','ready')
                    """,
                    (edition.pulse,),
                )
                arrival += 1
                self.db.execute(
                    """
                    INSERT INTO editions(
                        id,pulse,room,edition_at,observed_at,arrival,state,payload
                    ) VALUES(?,?,?,?,?,?, 'pending',?)
                    """,
                    (
                        edition.id,
                        edition.pulse,
                        edition.room,
                        edition.edition_at.isoformat() if edition.edition_at else None,
                        observed,
                        arrival,
                        json.dumps(edition.to_dict()),
                    ),
                )
                inserted.append(edition.id)
            self.db.execute("COMMIT")
        except Exception:
            self.db.execute("ROLLBACK")
            raise
        return inserted

    def _expire(self, now: datetime, freshness_sec: int) -> None:
        rows = self.db.execute(
            "SELECT id,edition_at,observed_at FROM editions "
            "WHERE state IN ('pending','preparing','ready')"
        ).fetchall()
        cutoff = now - timedelta(seconds=freshness_sec)
        expired = []
        for row in rows:
            moment = parse_time(row["edition_at"]) or parse_time(row["observed_at"])
            if moment and moment < cutoff:
                expired.append(row["id"])
        self.db.executemany(
            "UPDATE editions SET state='expired' WHERE id=?",
            [(edition_id,) for edition_id in expired],
        )

    def claim_next(self, now: datetime | None = None, freshness_sec: int = 7200) -> Edition | None:
        moment = now or utcnow()
        self.db.execute("BEGIN IMMEDIATE")
        try:
            self._expire(moment, freshness_sec)
            row = self.db.execute(
                """
                SELECT e.*, COALESCE(p.last_turn, 0) AS last_turn
                FROM editions e
                LEFT JOIN pulse_turns p ON p.pulse = e.pulse
                WHERE e.state = 'pending'
                ORDER BY last_turn, e.arrival
                LIMIT 1
                """
            ).fetchone()
            if row is None:
                self.db.execute("COMMIT")
                return None
            changed = self.db.execute(
                "UPDATE editions SET state='preparing' WHERE id=? AND state='pending'",
                (row["id"],),
            ).rowcount
            self.db.execute("COMMIT")
        except Exception:
            self.db.execute("ROLLBACK")
            raise
        return self.edition(row["id"]) if changed else None

    def edition(self, edition_id: str) -> Edition | None:
        row = self.db.execute("SELECT payload FROM editions WHERE id=?", (edition_id,)).fetchone()
        if row is None:
            return None
        data = json.loads(row["payload"])
        from .editions import make_edition, room_mapping

        rooms = room_mapping()
        rooms[data["pulse"]] = data["room"]
        return make_edition(
            data["pulse"],
            parse_time(data.get("editionAt")),
            data["items"],
            rooms,
            raw=data.get("raw") or data,
        )

    def mark_ready(self, edition_id: str, artifact_path: str) -> bool:
        return (
            self.db.execute(
                """
            UPDATE editions SET state='ready',artifact_path=?
            WHERE id=? AND state='preparing'
            """,
                (artifact_path, edition_id),
            ).rowcount
            == 1
        )

    def retry(self, edition_id: str) -> None:
        self.db.execute("BEGIN IMMEDIATE")
        try:
            row = self.db.execute(
                "SELECT attempts FROM editions WHERE id=? AND state='preparing'",
                (edition_id,),
            ).fetchone()
            if row is not None:
                attempts = int(row["attempts"]) + 1
                next_state = "failed" if attempts >= self.max_attempts else "pending"
                self.db.execute(
                    "UPDATE editions SET state=?, attempts=? WHERE id=? AND state='preparing'",
                    (next_state, attempts, edition_id),
                )
            self.db.execute("COMMIT")
        except Exception:
            self.db.execute("ROLLBACK")
            raise

    def reject(self, edition_id: str) -> None:
        """Fail one ready edition the channel refused; its pulse stays schedulable."""
        self.db.execute(
            "UPDATE editions SET state='failed' WHERE id=? AND state='ready'",
            (edition_id,),
        )

    def is_ready(
        self, edition_id: str, now: datetime | None = None, freshness_sec: int = 7200
    ) -> bool:
        moment = now or utcnow()
        self.db.execute("BEGIN IMMEDIATE")
        try:
            self._expire(moment, freshness_sec)
            row = self._ready_row(edition_id)
            self.db.execute("COMMIT")
        except Exception:
            self.db.execute("ROLLBACK")
            raise
        return row is not None

    def _ready_row(self, edition_id: str | None = None):
        params: tuple[str, ...] = ()
        identity = ""
        if edition_id is not None:
            identity = "AND e.id=?"
            params = (edition_id,)
        return self.db.execute(
            f"""
            SELECT e.*,COALESCE(p.last_turn,0) AS last_turn
            FROM editions e
            LEFT JOIN pulse_turns p ON p.pulse=e.pulse
            WHERE e.state='ready' {identity}
            ORDER BY last_turn,e.arrival
            LIMIT 1
            """,
            params,
        ).fetchone()

    def ready_candidate(
        self, now: datetime | None = None, freshness_sec: int = 7200
    ) -> tuple[Edition, str] | None:
        moment = now or utcnow()
        self.db.execute("BEGIN IMMEDIATE")
        try:
            self._expire(moment, freshness_sec)
            row = self._ready_row()
            self.db.execute("COMMIT")
        except Exception:
            self.db.execute("ROLLBACK")
            raise
        if row is None:
            return None
        return self.edition(row["id"]), row["artifact_path"]

    def next_ready(
        self,
        now: datetime | None = None,
        freshness_sec: int = 7200,
        edition_id: str | None = None,
    ) -> tuple[Edition, str] | None:
        moment = now or utcnow()
        self.db.execute("BEGIN IMMEDIATE")
        try:
            self._expire(moment, freshness_sec)
            row = self._ready_row(edition_id)
            if row is None:
                self.db.execute("COMMIT")
                return None
            turn = (
                int(self.db.execute("SELECT value FROM metadata WHERE key='turn'").fetchone()[0])
                + 1
            )
            self.db.execute("UPDATE metadata SET value=? WHERE key='turn'", (str(turn),))
            self.db.execute(
                """
                INSERT INTO pulse_turns(pulse,last_turn) VALUES(?,?)
                ON CONFLICT(pulse) DO UPDATE SET last_turn=excluded.last_turn
                """,
                (row["pulse"], turn),
            )
            self.db.execute("UPDATE editions SET state='airing' WHERE id=?", (row["id"],))
            self.db.execute("COMMIT")
            return self.edition(row["id"]), row["artifact_path"]
        except Exception:
            self.db.execute("ROLLBACK")
            raise

    def finish(self, edition_id: str) -> None:
        self.db.execute(
            "UPDATE editions SET state='aired' WHERE id=? AND state='airing'",
            (edition_id,),
        )

    def prior_story_sources(self, pulse: str, story_id: str) -> list[str]:
        rows = self.db.execute(
            """
            SELECT url FROM story_sources
            WHERE pulse=? AND story_id=?
            ORDER BY position
            """,
            (pulse, story_id),
        ).fetchall()
        return [row["url"] for row in rows]

    def record_story_sources(
        self,
        pulse: str,
        story_id: str,
        urls: list[str],
        now: datetime | None = None,
    ) -> None:
        observed = (now or utcnow()).isoformat()
        self.db.execute("BEGIN IMMEDIATE")
        try:
            pos = self.db.execute(
                "SELECT COALESCE(MAX(position), -1) FROM story_sources WHERE pulse=? AND story_id=?",
                (pulse, story_id),
            ).fetchone()[0]
            for url in urls:
                if not url:
                    continue
                exists = self.db.execute(
                    "SELECT 1 FROM story_sources WHERE pulse=? AND story_id=? AND url=?",
                    (pulse, story_id, url),
                ).fetchone()
                if exists:
                    continue
                pos += 1
                self.db.execute(
                    """
                    INSERT INTO story_sources(pulse, story_id, url, position, observed_at)
                    VALUES(?,?,?,?,?)
                    """,
                    (pulse, story_id, url, pos, observed),
                )
            self.db.execute("COMMIT")
        except Exception:
            self.db.execute("ROLLBACK")
            raise

    def states(self) -> dict[str, str]:
        return {
            row["id"]: row["state"]
            for row in self.db.execute("SELECT id,state FROM editions").fetchall()
        }
