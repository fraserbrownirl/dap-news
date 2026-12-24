import httpx
import pytest

from news_channel.live.editions import parse_latest, write_source_documents
from news_channel.live.publisher import CloudflarePublisher, PublishError


def bundle(tmp_path):
    audio = tmp_path / "audio.wav"
    image = tmp_path / "image.png"
    audio.write_bytes(b"wav")
    image.write_bytes(b"png")
    timeline = {
        "duration": 1,
        "beats": [
            {"audio": "media/audio.wav", "image": "media/image.png"},
            {"audio": "media/audio.wav", "image": "media/image.png"},
        ],
    }
    return {
        "media": {"media/audio.wav": str(audio), "media/image.png": str(image)},
        "channels": {"en": timeline, "es": __import__("copy").deepcopy(timeline)},
    }


def test_publisher_uploads_verifies_and_rewrites_all_languages(tmp_path):
    calls = []
    sizes = {}

    def handler(request):
        calls.append((request.method, request.url.path))
        if request.method == "PUT":
            sizes[request.url.path.rsplit("/", 1)[-1]] = len(request.content)
            return httpx.Response(
                200,
                json={
                    "key": "k",
                    "url": f"{request.url.scheme}://{request.url.host}/media/{request.url.path.split('/api/media/')[1]}",
                },
            )
        if request.method == "HEAD":
            assert request.url.params["verify"]
            return httpx.Response(
                200,
                headers={"Content-Length": str(sizes[request.url.path.rsplit("/", 1)[-1]])},
            )
        return httpx.Response(200, json={"ok": True})

    publisher = CloudflarePublisher(
        "https://staging.example", "secret", transport=httpx.MockTransport(handler)
    )
    remote = publisher.publish(bundle(tmp_path), "generation-1")
    for timeline in remote["channels"].values():
        for beat in timeline["beats"]:
            assert beat["audio"].startswith("https://staging.example/media/editions/generation-1/")
            assert beat["image"].startswith("https://staging.example/media/editions/generation-1/")
    assert calls[-1] == ("POST", "/api/publish")


def test_permanent_upload_failure_never_publishes_generation(tmp_path):
    calls = []

    def handler(request):
        calls.append(request.method)
        return httpx.Response(401, json={"error": "unauthorized"})

    publisher = CloudflarePublisher(
        "https://staging.example", "wrong", transport=httpx.MockTransport(handler)
    )
    with pytest.raises(PublishError):
        publisher.publish(bundle(tmp_path), "generation-1")
    assert "POST" not in calls


def test_publisher_includes_source_documents_and_asset_digests(tmp_path):
    edition = parse_latest(
        {
            "items": [
                {
                    "id": "a",
                    "pulse": "robotics",
                    "editionAt": "2026-12-07T12:00:00Z",
                    "title": "A",
                    "synopsis": "Summary",
                    "url": "https://example.test/a",
                }
            ]
        }
    )[0]
    source = bundle(tmp_path)
    source["artifact_path"] = str(tmp_path)
    write_source_documents(edition, tmp_path)
    sizes = {}
    publications = []

    def handler(request):
        if request.method == "PUT":
            sizes[request.url.path.rsplit("/", 1)[-1]] = len(request.content)
            return httpx.Response(
                200,
                json={
                    "url": f"https://staging.example/media/{request.url.path.split('/api/media/')[1]}"
                },
            )
        if request.method == "HEAD":
            return httpx.Response(
                200,
                headers={"Content-Length": str(sizes[request.url.path.rsplit("/", 1)[-1]])},
            )
        publications.append(request.read())
        return httpx.Response(200, json={"ok": True})

    publisher = CloudflarePublisher(
        "https://staging.example", "secret", transport=httpx.MockTransport(handler)
    )
    publisher.publish(source, edition.id, edition=edition)

    import json

    published = json.loads(publications[0])
    assert published["editionAt"] == "2026-12-07T12:00:00+00:00"
    assert published["pulse"] == "robotics"
    assert published["sourceNotes"].endswith("/source-notes.json")
    assert published["sourceSnapshot"].endswith("/source.json")
    assert published["editionDocument"].endswith("/edition.json")
    assert len(published["assets"]) == 2
    assert all(len(asset["sha256"]) == 64 for asset in published["assets"])
    notes = json.loads((tmp_path / "source-notes.json").read_text())
    assert notes["editionAt"] == "2026-12-07T12:00:00+00:00"


def test_public_verification_uses_range_total_when_head_length_is_absent():
    calls = []

    def handler(request):
        calls.append(request.method)
        if request.method == "HEAD":
            return httpx.Response(200)
        assert request.headers["Range"] == "bytes=0-0"
        return httpx.Response(206, headers={"Content-Range": "bytes 0-0/1113"})

    publisher = CloudflarePublisher(
        "https://staging.example", "secret", transport=httpx.MockTransport(handler)
    )
    publisher._verify("https://staging.example/media/editions/g/edition.json", 1113)
    assert calls == ["HEAD", "GET"]


def test_publisher_uploads_verifies_and_rewrites_optional_beat_video(tmp_path):
    content_types = {}
    sizes = {}

    def handler(request):
        if request.method == "PUT":
            name = request.url.path.rsplit("/", 1)[-1]
            content_types[name] = request.headers.get("Content-Type")
            sizes[name] = len(request.content)
            return httpx.Response(
                200,
                json={
                    "key": "k",
                    "url": f"{request.url.scheme}://{request.url.host}/media/{request.url.path.split('/api/media/')[1]}",
                },
            )
        if request.method == "HEAD":
            name = request.url.path.rsplit("/", 1)[-1]
            return httpx.Response(200, headers={"Content-Length": str(sizes[name])})
        return httpx.Response(200, json={"ok": True})

    source = bundle(tmp_path)
    clip = tmp_path / "beat0.mp4"
    clip.write_bytes(b"mp4-data")
    source["media"]["media/beat0.mp4"] = str(clip)
    for timeline in source["channels"].values():
        timeline["beats"][0]["video"] = "media/beat0.mp4"

    publisher = CloudflarePublisher(
        "https://staging.example", "secret", transport=httpx.MockTransport(handler)
    )
    remote = publisher.publish(source, "generation-video")
    assert content_types["beat0.mp4"] == "video/mp4"
    for timeline in remote["channels"].values():
        assert timeline["beats"][0]["video"] == (
            "https://staging.example/media/editions/generation-video/beat0.mp4"
        )
        assert "video" not in timeline["beats"][1]


@pytest.mark.parametrize(
    ("status", "error", "permanent"),
    [
        (409, "stale edition", True),
        (409, "generation ID was already used for different content", True),
        (400, "invalid generation", True),
        (409, "pending edition already scheduled", False),
        (401, "unauthorized", False),
    ],
)
def test_only_verdicts_on_the_edition_are_permanent(status, error, permanent):
    from news_channel.live.publisher import PublishRejected

    publisher = CloudflarePublisher(
        "https://staging.example",
        "secret",
        transport=httpx.MockTransport(lambda _r: httpx.Response(status, json={"error": error})),
    )
    with pytest.raises(PublishError) as caught:
        publisher._request("POST", "/api/publish", json={})
    assert isinstance(caught.value, PublishRejected) is permanent
