from __future__ import annotations

import json
import logging
import shutil
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .preview import PreviewServer
from .publisher import PublishRejected
from .queue import EditionQueue

log = logging.getLogger(__name__)

# Local edition folders that can never air again. Published media lives in R2.
FINISHED_STATES = {"aired", "expired", "failed", "superseded"}
KEEP_LOCAL_DAYS = 3


def bundle_duration(bundle: dict) -> float:
    channels = bundle.get("channels") or {}
    if channels:
        return max(timeline["duration"] for timeline in channels.values())
    return bundle["timeline"]["duration"]


class ChannelState:
    def __init__(
        self,
        checkpoint_path: str | Path | None = None,
        studio_manifest: dict | None = None,
    ):
        self.lock = threading.RLock()
        self.current = None
        self.pending = None
        self.media = {}
        self.checkpoint_path = Path(checkpoint_path) if checkpoint_path else None
        self.studio_manifest = studio_manifest

    def set_studio_manifest(self, manifest: dict | None) -> None:
        with self.lock:
            self.studio_manifest = manifest
            self._refresh_media()

    def _refresh_media(self) -> None:
        media = {}
        if self.current:
            media.update(self.current["bundle"].get("media") or {})
        if self.pending:
            media.update(self.pending["bundle"].get("media") or {})
        if self.studio_manifest:
            media.update(self.studio_manifest.get("media") or {})
        self.media = media

    @staticmethod
    def _bundle_room(bundle: dict) -> str:
        if bundle.get("room"):
            return str(bundle["room"]).strip().lower()
        story = bundle.get("story") or {}
        if story.get("room"):
            return str(story["room"]).strip().lower()
        timeline = bundle.get("timeline") or {}
        return str(timeline.get("room") or "").strip().lower()

    def _resolve_transition(self, from_room: str, to_room: str) -> dict | None:
        if not self.studio_manifest or not from_room or not to_room or from_room == to_room:
            return None
        transitions = self.studio_manifest.get("transitions") or {}
        rooms = self.studio_manifest.get("rooms") or {}
        entry = transitions.get(f"{from_room}->{to_room}")
        still = (entry or {}).get("still") or (rooms.get(to_room) or {}).get("still")
        video = (entry or {}).get("video")
        duration = float((entry or {}).get("duration") or self.studio_manifest.get("defaultDuration") or 0)
        if duration <= 0 or (not video and not still):
            return None
        return {
            "from": from_room,
            "to": to_room,
            "duration": duration,
            "video": video,
            "still": still,
        }

    def publish(self, bundle: dict, generation: str, now: datetime) -> None:
        with self.lock:
            if self.current is None:
                self.current = {
                    "bundle": bundle,
                    "generation": generation,
                    "started": now,
                    "replay_count": 0,
                }
            else:
                cycle_end = self._cycle_end(self.current, now)
                if self.current.get("replay_count", 0) > 0:
                    transition_start = min(cycle_end, now + timedelta(seconds=15))
                else:
                    transition_start = cycle_end
                from_room = self._bundle_room(self.current["bundle"])
                to_room = self._bundle_room(bundle)
                transition = self._resolve_transition(from_room, to_room)
                narration_start = (
                    transition_start + timedelta(seconds=transition["duration"])
                    if transition
                    else transition_start
                )
                self.pending = {
                    "bundle": bundle,
                    "generation": generation,
                    "transition_start": transition_start,
                    "narration_start": narration_start,
                    "available": narration_start,
                    "transition": transition,
                }
            self._refresh_media()
            self._checkpoint()

    @staticmethod
    def _cycle_end(current: dict, now: datetime) -> datetime:
        duration = bundle_duration(current["bundle"])
        elapsed = max(0.0, (now - current["started"]).total_seconds())
        cycles = int(elapsed // duration) + 1
        return current["started"] + timedelta(seconds=cycles * duration)

    def snapshot(self, now: datetime) -> dict | None:
        with self.lock:
            if self.current is None:
                return {
                    "status": "preparing",
                    "generation": "none",
                    "position": 0,
                    "replay": False,
                    "channels": {},
                    "default": "en",
                    "timeline": {"beats": [], "duration": 0},
                    "story": {},
                    "media": self.media,
                }
            if self.pending and now >= self.pending["available"]:
                self.current = {
                    "bundle": self.pending["bundle"],
                    "generation": self.pending["generation"],
                    "started": now,
                    "replay_count": 0,
                }
                self.pending = None
                self._refresh_media()
                self._checkpoint()
            current = self.current
            duration = bundle_duration(current["bundle"])
            elapsed = (now - current["started"]).total_seconds()
            in_transition = bool(
                self.pending
                and self.pending.get("transition")
                and now >= self.pending.get("transition_start", self.pending["available"])
                and now < self.pending["available"]
            )
            if not in_transition and elapsed >= duration:
                cycles = int(elapsed // duration)
                current["started"] += timedelta(seconds=cycles * duration)
                current["replay_count"] += cycles
                elapsed = (now - current["started"]).total_seconds()
                self._checkpoint()
            bundle = current["bundle"]
            response = dict(bundle)
            response["media"] = self.media
            next_info = None
            active_transition = None
            if self.pending:
                t_start = self.pending.get("transition_start", self.pending["available"])
                n_start = self.pending.get("narration_start", self.pending["available"])
                t_spec = self.pending.get("transition")
                next_info = {
                    "generation": self.pending["generation"],
                    "room": self._bundle_room(self.pending["bundle"]),
                    "pulse": self.pending["bundle"].get("pulse"),
                    "in": max(0.0, (n_start - now).total_seconds()),
                    "transitionStart": int(t_start.timestamp() * 1000),
                    "narrationStart": int(n_start.timestamp() * 1000),
                    "transitionIn": max(0.0, (t_start - now).total_seconds()),
                }
                if in_transition and t_spec:
                    active_transition = {
                        "active": True,
                        "from": t_spec["from"],
                        "to": t_spec["to"],
                        "generation": self.pending["generation"],
                        "started": int(t_start.timestamp() * 1000),
                        "narrationStart": int(n_start.timestamp() * 1000),
                        "duration": t_spec["duration"],
                        "position": max(0.0, (now - t_start).total_seconds()),
                        "remaining": max(0.0, (n_start - now).total_seconds()),
                        "video": t_spec.get("video"),
                        "still": t_spec.get("still"),
                    }
            response.update(
                {
                    "generation": current["generation"],
                    "position": min(duration, max(0.0, elapsed)) if in_transition else max(0.0, elapsed),
                    "replay": current["replay_count"] > 0,
                    "status": "live",
                    "next": next_info,
                    "transition": active_transition,
                }
            )
            return response

    @property
    def needs_program(self) -> bool:
        with self.lock:
            return self.current is None or self.pending is None

    @property
    def generation(self) -> str:
        with self.lock:
            return self.current["generation"] if self.current else "none"

    def _checkpoint(self) -> None:
        if not self.checkpoint_path or not self.current:
            return
        self.checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "current": {
                **self.current,
                "started": self.current["started"].isoformat(),
            },
            "pending": (
                {
                    **self.pending,
                    "available": self.pending["available"].isoformat(),
                    "transition_start": self.pending.get(
                        "transition_start", self.pending["available"]
                    ).isoformat(),
                    "narration_start": self.pending.get(
                        "narration_start", self.pending["available"]
                    ).isoformat(),
                }
                if self.pending
                else None
            ),
            "media": self.media,
        }
        temporary = self.checkpoint_path.with_suffix(".next")
        temporary.write_text(json.dumps(data), encoding="utf-8")
        temporary.replace(self.checkpoint_path)

    def restore(self) -> bool:
        if not self.checkpoint_path or not self.checkpoint_path.is_file():
            return False
        data = json.loads(self.checkpoint_path.read_text(encoding="utf-8"))
        current = data["current"]
        current["started"] = datetime.fromisoformat(current["started"])
        pending = data.get("pending")
        if pending:
            pending["available"] = datetime.fromisoformat(pending["available"])
            pending["transition_start"] = datetime.fromisoformat(
                pending.get("transition_start", pending["available"].isoformat())
            )
            pending["narration_start"] = datetime.fromisoformat(
                pending.get("narration_start", pending["available"].isoformat())
            )
        self.current = current
        self.pending = pending
        self._refresh_media()
        return True


class AirService:
    def __init__(
        self,
        queue: EditionQueue,
        source,
        builder,
        state: ChannelState,
        poll_interval: float = 300,
        freshness_sec: int = 7200,
        editions_dir: str | Path | None = None,
        keep_local_days: float = KEEP_LOCAL_DAYS,
        publisher=None,
        clock=None,
    ):
        self.queue = queue
        self.source = source
        self.builder = builder
        self.publisher = publisher
        self.state = state
        self.poll_interval = poll_interval
        self.freshness_sec = freshness_sec
        self.stop_event = threading.Event()
        self.last_poll = float("-inf")  # poll at once, even just after boot
        self.retry_after = 0.0
        self.previous_generation = state.generation
        self.editions_dir = Path(editions_dir) if editions_dir else None
        self.keep_local_seconds = keep_local_days * 86400
        self._clock = clock

    def _now(self, fallback: datetime | None = None) -> datetime:
        if self._clock is not None:
            return self._clock()
        return fallback if fallback is not None else datetime.now(UTC)

    def poll_source(self, now: datetime) -> None:
        editions = self.source()
        if editions:
            self.queue.observe(editions, now)

    def prepare_next(self, now: datetime | None = None) -> bool:
        if not self.state.needs_program or time.monotonic() < self.retry_after:
            return False
        started_at = self._now(now)
        claimed = None
        try:
            candidate = self.queue.ready_candidate(started_at, freshness_sec=self.freshness_sec)
            if candidate:
                edition, _artifact = candidate
            else:
                claimed = self.queue.claim_next(started_at, freshness_sec=self.freshness_sec)
                if claimed is None:
                    return False
                edition = claimed
            bundle = self.builder(edition)
            finished_at = self._now(now)
            if claimed is not None:
                if not self.queue.mark_ready(edition.id, bundle.get("artifact_path", "")):
                    return False
                claimed = None
            if not self.queue.is_ready(edition.id, finished_at, freshness_sec=self.freshness_sec):
                return False
            if self.publisher is not None:
                try:
                    bundle = self.publisher(bundle, edition)
                except PublishRejected:
                    # Retrying would block every other pulse until this one expired.
                    log.exception("Channel refused edition %s; marking it failed", edition.id)
                    self.queue.reject(edition.id)
                    return False
                finished_at = self._now(now)
            selected = self.queue.next_ready(
                finished_at,
                freshness_sec=self.freshness_sec,
                edition_id=edition.id,
            )
            if selected:
                self.state.publish(bundle, edition.id, finished_at)
            return True
        except Exception:
            if claimed is not None:
                self.queue.retry(claimed.id)
            self.retry_after = time.monotonic() + min(60, self.poll_interval)
            raise

    def tick(self, now: datetime | None = None) -> None:
        monotonic = time.monotonic()
        if monotonic - self.last_poll >= self.poll_interval:
            try:
                self.poll_source(self._now(now))
            finally:
                self.last_poll = monotonic
        self.prepare_next(now)
        self.state.snapshot(self._now(now))
        generation = self.state.generation
        if generation != self.previous_generation:
            if self.previous_generation != "none":
                self.queue.finish(self.previous_generation)
            self.previous_generation = generation
            self.prune_local()

    def prune_local(self) -> None:
        """Delete finished local editions once they are a few days old.

        Only aired, expired or superseded editions go; anything current, pending,
        ready, preparing or unknown to the queue stays. Failures are logged and
        never affect playout.
        """
        if self.editions_dir is None or not self.editions_dir.is_dir():
            return
        try:
            states = self.queue.states()
            with self.state.lock:
                keep = {self.state.generation}
                if self.state.pending:
                    keep.add(self.state.pending["generation"])
            cutoff = time.time() - self.keep_local_seconds
            for directory in self.editions_dir.iterdir():
                if (
                    directory.name in keep
                    or states.get(directory.name) not in FINISHED_STATES
                    or not directory.is_dir()
                    or directory.stat().st_mtime > cutoff
                ):
                    continue
                shutil.rmtree(directory)
                log.info("Removed finished local edition %s", directory.name)
        except Exception:
            log.exception("Local edition cleanup failed; continuing")

    def run(self) -> None:
        self.queue.recover()
        while not self.stop_event.is_set():
            try:
                self.tick()
            except Exception:
                log.exception("Air iteration failed; retaining current coverage")
            self.stop_event.wait(0.25)


def serve_channel(
    service: AirService,
    host: str = "127.0.0.1",
    port: int = 8765,
) -> None:
    server = PreviewServer(
        lambda: service.state.snapshot(datetime.now(UTC)),
        host=host,
        port=port,
    )
    server.start()
    print(f"Alice's News nonstop channel: {server.url()}", flush=True)
    worker = threading.Thread(target=service.run, daemon=True)
    worker.start()
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        service.stop_event.set()
    finally:
        server.stop()
