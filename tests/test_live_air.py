import os
import time
from datetime import UTC, datetime, timedelta

from news_channel.live.air import AirService, ChannelState
from news_channel.live.editions import parse_latest
from news_channel.live.queue import EditionQueue

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)


def bundle(name, duration=10):
    timeline = {
        "story_id": name,
        "headline": name,
        "caption": name,
        "room": "technology",
        "language": "en",
        "duration": duration,
        "beats": [
            {
                "id": name + "-b0",
                "start": 0,
                "end": duration,
                "text": name,
                "image": f"media/{name}.png",
                "audio": f"media/{name}.wav",
            }
        ],
    }
    return {
        "timeline": timeline,
        "story": {"title": name},
        "media": {f"media/{name}.png": "/tmp/a.png", f"media/{name}.wav": "/tmp/a.wav"},
    }


def test_channel_promotes_only_at_boundary_and_replays_when_empty():
    state = ChannelState()
    state.publish(bundle("a"), "a", NOW)
    assert state.snapshot(NOW + timedelta(seconds=5))["generation"] == "a"
    state.publish(bundle("b"), "b", NOW + timedelta(seconds=5))
    assert state.snapshot(NOW + timedelta(seconds=9))["generation"] == "a"
    assert state.snapshot(NOW + timedelta(seconds=10))["generation"] == "b"
    replay = state.snapshot(NOW + timedelta(seconds=25))
    assert replay["generation"] == "b"
    assert replay["replay"] is True
    assert replay["position"] == 5


def test_checkpoint_restores_current_generation(tmp_path):
    path = tmp_path / "checkpoint.json"
    state = ChannelState(path)
    state.publish(bundle("a"), "a", NOW)
    state.snapshot(NOW + timedelta(seconds=15))
    restored = ChannelState(path)
    assert restored.restore() is True
    snapshot = restored.snapshot(NOW + timedelta(seconds=16))
    assert snapshot["generation"] == "a"
    assert snapshot["replay"] is True
    assert snapshot["position"] == 6


def edition(item_id, pulse):
    return parse_latest(
        {
            "items": [
                {
                    "id": item_id,
                    "pulse": pulse,
                    "editionAt": "2026-12-07T11:00:00Z",
                    "title": item_id,
                    "synopsis": "Summary",
                    "url": f"https://example.test/{item_id}",
                }
            ]
        }
    )[0]


def test_air_prepares_next_while_current_is_playing(tmp_path):
    editions = [edition("a", "robotics"), edition("b", "world-news")]
    queue = EditionQueue(tmp_path / "queue.db")
    state = ChannelState()
    service = AirService(queue, lambda: editions, lambda current: bundle(current.id), state)
    service.tick(NOW)
    assert state.generation == editions[0].id
    service.tick(NOW + timedelta(seconds=1))
    assert state.generation == editions[0].id
    assert state.pending["generation"] == editions[1].id


def test_failed_build_keeps_replay_and_edition_retryable(tmp_path):
    current = edition("a", "robotics")
    queue = EditionQueue(tmp_path / "queue.db")
    state = ChannelState()
    calls = []

    def build(edition):
        calls.append(edition.id)
        if len(calls) == 1:
            raise RuntimeError("model failed")
        return bundle(edition.id)

    service = AirService(queue, lambda: [current], build, state)
    try:
        service.tick(NOW)
    except RuntimeError:
        pass
    assert queue.states()[current.id] == "pending"
    assert state.snapshot(NOW)["status"] == "preparing"
    service.retry_after = 0
    service.tick(NOW + timedelta(seconds=2))
    assert state.generation == current.id


def test_checkpoint_restores_pending_generation(tmp_path):
    path = tmp_path / "checkpoint.json"
    state = ChannelState(path)
    state.publish(bundle("a"), "a", NOW)
    state.publish(bundle("b"), "b", NOW + timedelta(seconds=5))

    restored = ChannelState(path)
    assert restored.restore() is True
    assert restored.pending["generation"] == "b"
    assert restored.snapshot(NOW + timedelta(seconds=9))["generation"] == "a"
    assert restored.snapshot(NOW + timedelta(seconds=10))["generation"] == "b"


def test_existing_ready_edition_keeps_its_identity_and_is_not_rebuilt(tmp_path):
    first = edition("first", "robotics")
    second = edition("second", "world-news")
    queue = EditionQueue(tmp_path / "queue.db")
    queue.observe([first, second], NOW)
    claimed = queue.claim_next(NOW)
    queue.mark_ready(claimed.id, f"/tmp/{claimed.id}")
    state = ChannelState()
    built = []

    def build(current):
        built.append(current.id)
        return bundle(current.items[0].id)

    service = AirService(queue, list, build, state)
    service.prepare_next(NOW + timedelta(seconds=1))

    assert built == [first.id]
    assert state.current["generation"] == first.id
    assert state.current["bundle"]["timeline"]["headline"] == "first"
    assert queue.states()[first.id] == "airing"
    assert queue.states()[second.id] == "pending"


def test_finished_local_editions_are_removed_after_the_grace_period(tmp_path):
    queue = EditionQueue(tmp_path / "queue.db")
    editions_dir = tmp_path / "editions"
    rows = {
        "aired-old": "aired",
        "expired-old": "expired",
        "aired-recent": "aired",
        "ready-old": "ready",
        "airing-old": "airing",
        "current-old": "aired",
    }
    for arrival, (name, state_name) in enumerate(rows.items()):
        queue.db.execute(
            "INSERT INTO editions(id,pulse,room,observed_at,arrival,state,payload) "
            "VALUES(?,?,?,?,?,?,?)",
            (name, name, "desk", NOW.isoformat(), arrival, state_name, "{}"),
        )
    old = time.time() - 4 * 86400
    for name in [*rows, "unknown-old"]:
        directory = editions_dir / name
        directory.mkdir(parents=True)
        (directory / "channel.json").write_text("{}")
        if name != "aired-recent":
            os.utime(directory, (old, old))
    state = ChannelState()
    state.publish(bundle("current-old"), "current-old", NOW)
    service = AirService(queue, list, None, state, editions_dir=editions_dir)

    service.prune_local()

    assert sorted(path.name for path in editions_dir.iterdir()) == [
        "aired-recent",
        "airing-old",
        "current-old",
        "ready-old",
        "unknown-old",
    ]


def test_slow_build_uses_post_build_clock_and_evicts_old_media(tmp_path):
    current = NOW
    editions = [edition("a", "robotics"), edition("b", "world-news"), edition("c", "cybersecurity")]
    queue = EditionQueue(tmp_path / "queue.db")
    state = ChannelState(tmp_path / "checkpoint.json")

    def slow_build(item):
        nonlocal current
        # Simulate a 35-minute build while a 600s edition is airing.
        current = current + timedelta(minutes=35)
        return bundle(item.id, duration=600)

    service = AirService(
        queue,
        lambda: editions,
        slow_build,
        state,
        freshness_sec=86400,
        clock=lambda: current,
    )
    service.tick()
    assert state.generation == editions[0].id
    assert set(state.media) == {f"media/{editions[0].id}.png", f"media/{editions[0].id}.wav"}

    # Build the pending edition: available must be in the future of post-build time.
    service.tick()
    assert state.pending is not None
    assert state.pending["generation"] == editions[1].id
    assert state.pending["available"] > current

    # Advance past handoff: old edition's media entries are evicted from state.media.
    current = state.pending["available"] + timedelta(seconds=1)
    service.state.snapshot(current)
    assert state.generation == editions[1].id
    assert set(state.media) == {f"media/{editions[1].id}.png", f"media/{editions[1].id}.wav"}


def test_publisher_runs_after_mark_ready_and_retries_without_rebuilding(tmp_path):
    first = edition("first", "robotics")
    newer = parse_latest(
        {
            "items": [
                {
                    "id": "newer",
                    "pulse": "robotics",
                    "editionAt": "2026-12-07T11:30:00Z",
                    "title": "newer",
                    "synopsis": "Summary",
                    "url": "https://example.test/newer",
                }
            ]
        }
    )[0]
    queue = EditionQueue(tmp_path / "queue.db")
    queue.observe([first], NOW)
    state = ChannelState()
    builds = []
    publishes = []

    def build(item):
        builds.append((item.id, queue.states()[item.id]))
        if item.id == first.id:
            # Superseded during a slow build: must never be published.
            queue.observe([newer], NOW + timedelta(minutes=5))
        return bundle(item.id)

    def publish(built, item):
        publishes.append(item.id)
        if len(publishes) == 1:
            raise RuntimeError("Cloudflare pending slot occupied")
        return built

    service = AirService(queue, list, build, state, publisher=publish)
    assert service.prepare_next(NOW) is False
    assert publishes == []

    # Build `newer`: first publish fails transiently; edition stays `ready` (not re-claimed).
    try:
        service.prepare_next(NOW + timedelta(minutes=6))
    except RuntimeError:
        pass
    assert queue.states()[newer.id] == "ready"
    assert builds == [(first.id, "preparing"), (newer.id, "preparing")]

    service.retry_after = 0
    assert service.prepare_next(NOW + timedelta(minutes=7)) is True
    # On retry, `newer` is loaded from its `ready` state rather than re-claimed as `preparing`.
    assert builds == [(first.id, "preparing"), (newer.id, "preparing"), (newer.id, "ready")]
    assert publishes == [newer.id, newer.id]
    assert state.generation == newer.id


def test_refused_edition_fails_alone_and_does_not_block_other_pulses(tmp_path):
    from news_channel.live.publisher import PublishRejected

    refused, other = edition("refused", "robotics"), edition("other", "weather-climate")
    queue = EditionQueue(tmp_path / "queue.db")
    queue.observe([refused, other], NOW)
    state = ChannelState()

    def publish(built, item):
        if item.id == refused.id:
            raise PublishRejected("409 stale edition")
        return built

    service = AirService(queue, list, lambda item: bundle(item.id), state, publisher=publish)
    assert service.prepare_next(NOW) is False
    assert queue.states()[refused.id] == "failed"
    assert service.prepare_next(NOW) is True
    assert state.generation == other.id


def test_first_poll_happens_even_just_after_boot(tmp_path, monkeypatch):
    monkeypatch.setattr("news_channel.live.air.time.monotonic", lambda: 5.0)
    polls = []
    queue = EditionQueue(tmp_path / "queue.db")
    service = AirService(queue, lambda: polls.append(1) or [], None, ChannelState())
    service.tick(NOW)
    service.tick(NOW)
    assert polls == [1]
