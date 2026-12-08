from datetime import UTC, datetime, timedelta

from news_channel.live.editions import parse_latest
from news_channel.live.queue import EditionQueue

NOW = datetime(2026, 12, 7, 10, 0, tzinfo=UTC)


def edition(item_id, pulse="robotics", moment="2026-12-07T09:00:00Z"):
    return parse_latest(
        {
            "items": [
                {
                    "id": item_id,
                    "pulse": pulse,
                    "editionAt": moment,
                    "title": item_id,
                    "synopsis": "Summary",
                    "url": f"https://example.test/{item_id}",
                }
            ]
        }
    )[0]


def test_duplicate_poll_and_newer_superseding(tmp_path):
    queue = EditionQueue(tmp_path / "queue.db")
    first = edition("a")
    second = edition("b", moment="2026-12-07T09:30:00Z")
    assert queue.observe([first], NOW) == [first.id]
    assert queue.observe([first], NOW) == []
    assert queue.edition(first.id).raw["snapshot"]["items"][0]["id"] == "a"
    queue.observe([second], NOW)
    assert queue.states()[first.id] == "superseded"
    assert queue.states()[second.id] == "pending"


def test_preparing_recovers_after_restart(tmp_path):
    path = tmp_path / "queue.db"
    queue = EditionQueue(path)
    current = edition("a")
    queue.observe([current], NOW)
    assert queue.claim_next(NOW).id == current.id
    queue.close()
    restored = EditionQueue(path)
    restored.recover()
    assert restored.states()[current.id] == "pending"
    assert restored.claim_next(NOW).id == current.id


def test_round_robin_ready_editions_and_persistence(tmp_path):
    queue = EditionQueue(tmp_path / "queue.db")
    robotics = edition("r")
    world = edition("w", "world-news")
    queue.observe([robotics, world], NOW)
    for current in (robotics, world):
        assert queue.claim_next(NOW).id == current.id
        queue.mark_ready(current.id, f"/tmp/{current.id}")
    first = queue.next_ready(NOW)[0]
    queue.finish(first.id)
    second = queue.next_ready(NOW)[0]
    assert {first.pulse, second.pulse} == {"robotics", "world-news"}
    assert first.pulse != second.pulse


def test_unstarted_edition_expires(tmp_path):
    queue = EditionQueue(tmp_path / "queue.db")
    current = edition("old", moment="2026-12-07T06:00:00Z")
    queue.observe([current], NOW - timedelta(hours=4))
    assert queue.claim_next(NOW, freshness_sec=7200) is None
    assert queue.states()[current.id] == "expired"


def test_claim_next_rotates_pulses_round_robin_across_refreshes(tmp_path):
    queue = EditionQueue(tmp_path / "queue.db")
    top1 = edition("top-1", "top-20", moment="2026-12-07T09:00:00Z")
    world1 = edition("world-1", "world-news", moment="2026-12-07T09:00:00Z")
    queue.observe([top1, world1], NOW)
    first = queue.claim_next(NOW)
    assert first.pulse == "top-20"
    queue.mark_ready(first.id, "/tmp/top1")
    queue.next_ready(NOW, edition_id=first.id)
    queue.finish(first.id)

    # A new feed snapshot inserts top-20 first again; world-news must still be claimed next.
    top2 = edition("top-2", "top-20", moment="2026-12-07T09:30:00Z")
    world2 = edition("world-2", "world-news", moment="2026-12-07T09:30:00Z")
    queue.observe([top2, world2], NOW + timedelta(minutes=30))
    second = queue.claim_next(NOW + timedelta(minutes=30))
    assert second.pulse == "world-news"


def test_retry_marks_poison_pill_failed_after_max_attempts(tmp_path):
    queue = EditionQueue(tmp_path / "queue.db", max_attempts=3)
    broken = edition("broken", "top-20")
    healthy = edition("healthy", "world-news")
    queue.observe([broken, healthy], NOW)
    for _ in range(3):
        claimed = queue.claim_next(NOW)
        assert claimed.id == broken.id
        queue.retry(claimed.id)
    assert queue.states()[broken.id] == "failed"
    assert queue.claim_next(NOW).id == healthy.id


def test_observe_ignores_older_edition_when_newer_unstarted_exists(tmp_path):
    queue = EditionQueue(tmp_path / "queue.db")
    newer = edition("new", "robotics", moment="2026-12-07T09:30:00Z")
    older = edition("old", "robotics", moment="2026-12-07T09:00:00Z")
    queue.observe([newer], NOW)
    assert queue.observe([older], NOW) == []
    assert queue.states()[newer.id] == "pending"
    assert older.id not in queue.states()
