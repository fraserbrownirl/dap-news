from pathlib import Path

from news_channel.ingest.seen_store import SeenStore


def test_seen_store_roundtrip(tmp_path: Path):
    store = SeenStore(tmp_path / "seen.json", retention_days=7)
    assert not store.is_seen("x")
    store.mark_many(["x", "y"])
    assert store.is_seen("x")
    assert store.is_seen("y")
    store2 = SeenStore(tmp_path / "seen.json", retention_days=7)
    assert store2.is_seen("x")