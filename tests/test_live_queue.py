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
