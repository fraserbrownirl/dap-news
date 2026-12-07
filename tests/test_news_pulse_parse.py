import json
from pathlib import Path

from news_channel.ingest.news_pulse import NewsPulseClient, _parse_envelope


def test_parse_envelope_fixture():
    data = json.loads((Path(__file__).parent / "fixtures" / "feed.json").read_text())
    stories = _parse_envelope(data)
    assert len(stories) == 4
    assert stories[0].source_name == "Reuters"


def test_discover_feed_path_from_index(monkeypatch):
    client = NewsPulseClient(
        {
            "base_url": "https://example.test",
            "prefer_json": True,
        }
    )

    def fake_fetch(path: str):
        if path == "/api/v1/index.json":
            return json.loads((Path(__file__).parent / "fixtures" / "index.json").read_text())
        return None

    monkeypatch.setattr(client, "fetch_json", fake_fetch)
    assert client.discover_feed_path() == "/api/v1/feed.json"