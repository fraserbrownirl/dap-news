import httpx
import pytest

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

    def handler(request):
        calls.append((request.method, request.url.path))
        if request.method == "PUT":
            return httpx.Response(
                200,
                json={
                    "key": "k",
                    "url": f"{request.url.scheme}://{request.url.host}/media/{request.url.path.split('/api/media/')[1]}",
                },
            )
        if request.method == "HEAD":
            return httpx.Response(200)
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
