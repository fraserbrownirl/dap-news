import wave
from pathlib import Path

import pytest

from news_channel.live.broadcast import (
    build_preview_bundle,
    generate_images,
    narrate_beats,
)
from news_channel.live.types import BroadcastDocument, VisualBeat
from news_channel.live.worker import WorkerError


def document():
    return BroadcastDocument(
        story_id="robotics-04",
        url="https://example.test/original",
        headline="Warehouse robot trial",
        caption="Robot trial",
        language="en",
        beats=[
            VisualBeat("robotics-04-b0", 0, 0, "First point.", "First illustration"),
            VisualBeat("robotics-04-b1", 1, 1, "Second point.", "Second illustration"),
        ],
    )


def write_wav(path: Path, samples: int, sample_rate: int = 24000) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(sample_rate)
        output.writeframes(b"\0\0" * samples)


class FakeMedia:
    def __init__(self, fail_plate=()):
        self.requests = []
        self.fail_plate = set(fail_plate)
        self.plate_count = 0

    def request(self, payload, timeout=None):
        self.requests.append(payload)
        op = payload["op"]
        if op == "speak":
            language = payload.get("language")
            samples = (
                24000
                if len(
                    [
                        r
                        for r in self.requests
                        if r["op"] == "speak" and r.get("language") == language
                    ]
                )
                == 1
                else 12000
            )
            if samples == 24000 and payload.get("language") == "es":
                samples = 28800
            elif samples == 24000 and payload.get("language") == "fr":
                samples = 19200
            path = Path(payload["output"])
            write_wav(path, samples)
            return {
                "ok": True,
                "result": {
                    "path": str(path),
                    "durationSeconds": samples / 24000,
                },
            }
        if op == "plate":
            index = self.plate_count
            self.plate_count += 1
            if index in self.fail_plate:
                raise WorkerError("simulated image failure")
            path = Path(payload["output"])
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"png")
            return {"ok": True, "result": {"path": str(path)}}
        if op == "release":
            return {"ok": True, "result": {"released": payload["family"]}}
        raise AssertionError(op)


def test_narration_measures_beats_and_packages_one_continuous_wav(tmp_path):
    media = FakeMedia()
    _paths, durations, narration = narrate_beats(media, document(), tmp_path)
    assert durations == [1.0, 0.5]
    assert narration.is_file()
    with wave.open(str(narration), "rb") as wav_file:
        assert wav_file.getnframes() == 36000
    assert media.requests[-1] == {"op": "release", "family": "speech"}


def test_image_failure_uses_still_and_bundle_shares_continuous_audio(tmp_path):
    media = FakeMedia(fail_plate=[1])
    fallback = tmp_path / "technology.jpg"
    fallback.write_bytes(b"jpeg")
    images = generate_images(media, document(), tmp_path, fallback)
    assert images[0].name == "robotics-04-b0.png"
    assert images[1] == fallback
    assert media.requests[-1] == {"op": "release", "family": "image"}

    narration = tmp_path / "robotics-04-en-narration.wav"
    write_wav(narration, 36000)
    bundle = build_preview_bundle(document(), [1.0, 0.5], images, narration, "technology")
    beats = bundle["timeline"]["beats"]
    assert [beat["start"] for beat in beats] == [0.0, 1.0]
    assert [beat["end"] for beat in beats] == [1.0, 1.5]
    assert beats[0]["image"] != beats[1]["image"]
    assert beats[0]["audio"] == beats[1]["audio"]
    assert bundle["timeline"]["url"] == "https://example.test/original"


def test_combines_stories_into_one_uninterrupted_channel(tmp_path):
    from copy import deepcopy

    from news_channel.live.broadcast import combine_story_bundles

    image = tmp_path / "image.png"
    image.write_bytes(b"png")
    first_audio = tmp_path / "first.wav"
    second_audio = tmp_path / "second.wav"
    write_wav(first_audio, 36000)
    write_wav(second_audio, 36000)
    first = build_preview_bundle(document(), [1.0, 0.5], [image, image], first_audio, "technology")
    second = deepcopy(first)
    second["timeline"]["story_id"] = "climate-02"
    second["timeline"]["headline"] = "Storm defenses"
    channel_audio = tmp_path / "channel.wav"
    write_wav(channel_audio, 72000)

    channel = combine_story_bundles([first, second], channel_audio)
    timeline = channel["timeline"]
    assert len(timeline["stories"]) == 2
    assert len(timeline["beats"]) == 4
    assert timeline["duration"] == 3.0
    assert timeline["beats"][2]["start"] == 1.5
    assert timeline["beats"][2]["story"]["story_id"] == "climate-02"
    assert all(beat["audio"] == "media/channel.wav" for beat in timeline["beats"])


def test_multilingual_story_preserves_natural_speech_and_shared_images(tmp_path):
    from dataclasses import replace

    from news_channel.live.broadcast import build_multilingual_story
    from news_channel.live.types import Story

    media = FakeMedia()
    english = document()
    documents = {
        "en": english,
        "es": replace(english, language="es"),
        "fr": replace(english, language="fr"),
    }
    story = Story("robotics-04", "Robot", "Summary", "https://example.test/original")
    fallback = tmp_path / "technology.jpg"
    fallback.write_bytes(b"jpeg")
    bundles = build_multilingual_story(media, documents, story, tmp_path, fallback)
    assert bundles["en"]["timeline"]["duration"] == pytest.approx(1.5)
    assert bundles["es"]["timeline"]["duration"] == pytest.approx(1.7)
    assert bundles["fr"]["timeline"]["duration"] == pytest.approx(1.3)
    assert bundles["en"]["timeline"]["beats"][1]["start"] == 1.0
    assert bundles["es"]["timeline"]["beats"][1]["start"] == 1.2
    assert bundles["fr"]["timeline"]["beats"][1]["start"] == 0.8
    assert len({bundle["timeline"]["beats"][0]["image"] for bundle in bundles.values()}) == 1
    assert len({bundle["timeline"]["beats"][0]["audio"] for bundle in bundles.values()}) == 3
