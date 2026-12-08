import httpx

from news_channel.live.editions import fetch_editions, load_edition, parse_latest, parse_topic_rss


def row(item_id, pulse="robotics", rank=None, edition="2026-12-07T08:00:00Z"):
    return {
        "id": item_id,
        "pulse": pulse,
        "editionAt": edition,
        "rank": rank,
        "title": f"Title {item_id}",
        "synopsis": f"Summary {item_id}",
        "url": f"https://example.test/{item_id}",
    }


def test_latest_groups_complete_editions_and_preserves_source_order_without_full_ranks():
    data = {"items": [row("b", rank=1), row("a", rank=None), row("w", "world-news", 1)]}
    editions = parse_latest(data)
    assert [edition.pulse for edition in editions] == ["robotics", "world-news"]
    assert [item.id for item in editions[0].items] == ["b", "a"]
    assert len(editions[0].items) == 2


def test_latest_uses_unique_ranks_and_stable_identity():
    data = {"items": [row("b", rank=2), row("a", rank=1)]}
    first = parse_latest(data)[0]
    second = parse_latest(data)[0]
    assert [item.id for item in first.items] == ["a", "b"]
    assert first.id == second.id
    assert first.edition_at.isoformat() == "2026-12-07T08:00:00+00:00"


def test_topic_rss_retains_room_and_order():
    xml = """
    <rss><channel><lastBuildDate>Mon, 07 Dec 2026 08:00:00 GMT</lastBuildDate>
    <item><guid>guid-a</guid><title>A</title><link>https://example.test/a</link><description>Alpha</description></item>
    <item><guid>guid-b</guid><title>B</title><link>https://example.test/b</link><description>Beta</description></item>
    </channel></rss>
    """
    edition = parse_topic_rss(xml, "robotics")
    assert edition.room == "technology"
    assert [item.title for item in edition.items] == ["A", "B"]
    assert edition.edition_at.isoformat() == "2026-12-07T08:00:00+00:00"


def test_saved_edition_round_trip(tmp_path):
    edition = parse_latest({"items": [row("a"), row("b")]})[0]
    from news_channel.live.editions import save_edition

    path = tmp_path / "edition.json"
    save_edition(edition, path)
    restored = load_edition(path)
    assert restored.id == edition.id
    assert [item.id for item in restored.items] == ["a", "b"]
    assert restored.raw == edition.raw


def test_latest_outage_falls_back_to_topic_rss_and_records_source_notes(monkeypatch):
    requests = []
    xml = """
    <rss><channel><lastBuildDate>Mon, 07 Dec 2026 08:00:00 GMT</lastBuildDate>
    <item><guid>guid-a</guid><title>A</title><link>https://example.test/a</link></item>
    </channel></rss>
    """

    class Response:
        def __init__(self, status=200, data=None, text=""):
            self.status_code = status
            self._data = data or {}
            self.text = text

        def json(self):
            return self._data

        def raise_for_status(self):
            if self.status_code >= 400:
                raise httpx.HTTPError(str(self.status_code))

    class Client:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def get(self, url):
            requests.append(url)
            if url.endswith("/api/v1/index.json"):
                return Response(data={"license": "Exact license wording"})
            if url.endswith("/api/v1/latest.json"):
                raise httpx.ConnectError("JSON unavailable")
            if url.endswith("/feeds/robotics.xml"):
                return Response(text=xml)
            return Response(status=404)

    monkeypatch.setattr("news_channel.live.editions.httpx.Client", Client)
    editions = fetch_editions({"news_pulse": {"base_url": "https://source.test"}})

    assert len(editions) == 1
    assert editions[0].pulse == "robotics"
    assert editions[0].raw["index"]["license"] == "Exact license wording"
    assert editions[0].raw["retrievedAt"]
    assert "https://source.test/feeds/robotics.xml" in requests


def test_room_mapping_respects_configured_rooms_exclusively():
    config = {"rooms": [{"id": "custom", "pulses": ["robotics"]}]}
    data = {"items": [row("a", "robotics"), row("b", "world-news")]}
    editions = parse_latest(data, config=config)
    assert [(e.pulse, e.room) for e in editions] == [("robotics", "custom")]


def test_topic_rss_rejects_doctype_and_oversized_payloads():
    import pytest

    from news_channel.live.editions import MAX_RSS_BYTES

    dtd = '<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY x "a">]><rss><channel></channel></rss>'
    with pytest.raises(ValueError, match="DOCTYPE"):
        parse_topic_rss(dtd, "robotics")

    oversized = "<rss><channel>" + ("a" * (MAX_RSS_BYTES + 1)) + "</channel></rss>"
    with pytest.raises(ValueError, match="maximum size"):
        parse_topic_rss(oversized, "robotics")
