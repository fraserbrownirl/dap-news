import shutil
import subprocess
import wave
from pathlib import Path

import pytest

from news_channel.live.broadcast import (
    IMAGE_STEPS,
    IMAGE_STYLE,
    build_preview_bundle,
    encode_aac,
    encode_webp,
    generate_images,
    image_seed,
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


def test_narration_measures_decoded_samples_and_reuses_identical_text(tmp_path):
    media = FakeMedia()
    paths, durations = narrate_beats(media, document(), tmp_path)
    assert durations == [1.0, 0.5]
    assert all(path.is_file() for path in paths)
    assert [r["op"] for r in media.requests] == ["speak", "speak"]

    again = FakeMedia()
    assert narrate_beats(again, document(), tmp_path) == (paths, durations)
    assert again.requests == []  # same text, same files: nothing is re-spoken


def test_image_failure_uses_still_and_bundle_shares_continuous_audio(tmp_path):
    media = FakeMedia(fail_plate=[1])
    fallback = tmp_path / "technology.jpg"
    fallback.write_bytes(b"jpeg")
    images = generate_images(media, document(), tmp_path, fallback)
    assert images[0].name.startswith("robotics-04-b0-") and images[0].suffix == ".png"
    assert images[1] == fallback
    plates = [r for r in media.requests if r["op"] == "plate"]
    assert [r["steps"] for r in plates] == [IMAGE_STEPS, IMAGE_STEPS]
    assert plates[0]["prompt"] == f"First illustration\n{IMAGE_STYLE}"
    assert [r["seed"] for r in plates] == [image_seed("robotics-04-b0"), image_seed("robotics-04-b1")]
    assert plates[0]["seed"] != plates[1]["seed"]

    retry = FakeMedia()
    assert generate_images(retry, document(), tmp_path, fallback)[0] == images[0]
    assert [r["op"] for r in retry.requests] == ["plate"]  # only the fallback beat is retried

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


def run_producer(tmp_path, text, media):
    from news_channel.live.producer import produce_stories
    from news_channel.live.types import Story

    story = Story("robotics-04", "Robot", "Summary", "https://example.test/original", room="technology")
    return produce_stories(
        [story], tmp_path, ["en", "es", "fr"], text_worker=text, media_worker=media
    )


def text_worker():
    import json

    from tests.fakes import FakeWorker, localize_json_response

    write = json.dumps(
        {
            "headline": "Warehouse robot trial",
            "caption": "Robot trial",
            "beats": [
                {"sentences": ["First point."], "visual_brief": "A robot lifts a crate"},
                {"sentences": ["Second point."], "visual_brief": "Workers watch the robot"},
            ],
        }
    )
    localized = localize_json_response(texts=["Uno.", "Dos."])
    return FakeWorker({"write": [write], "localize": [localized, localized]})


class StartableMedia(FakeMedia):
    def start(self):
        pass

    def close(self):
        pass


def test_edition_loads_each_model_family_once_and_shares_images(tmp_path):
    media = StartableMedia()
    bundle = run_producer(tmp_path, text_worker(), media)
    channels = bundle["channels"]
    assert channels["en"]["duration"] == pytest.approx(1.5)
    assert channels["es"]["duration"] == pytest.approx(1.7)
    assert channels["fr"]["duration"] == pytest.approx(1.3)
    assert channels["es"]["beats"][1]["start"] == pytest.approx(1.2)
    assert len({channel["beats"][0]["image"] for channel in channels.values()}) == 1
    assert len({channel["beats"][0]["audio"] for channel in channels.values()}) == 3

    ops = [(r["op"], r.get("language") or r.get("family")) for r in media.requests]
    speech = [language for op, language in ops if op == "speak"]
    assert speech == ["en", "en", "es", "es", "fr", "fr"]  # one speech model per language
    assert ops.count(("release", "speech")) == 1 and ops.count(("release", "image")) == 1
    assert ops.index(("release", "speech")) < ops.index(("plate", None))
    timings = __import__("json").loads((tmp_path / "timings.json").read_text())
    assert timings["images"] == 2 and timings["image_fallbacks"] == 0
    assert not list(tmp_path.glob("*shared.wav"))
    if shutil.which("ffmpeg"):  # viewers get AAC; the joined WAV is not kept
        assert all(c["beats"][0]["audio"].endswith(".m4a") for c in channels.values())
        assert not list(tmp_path.glob("channel-*-narration.wav"))


def test_interrupted_edition_resumes_without_repeating_model_work(tmp_path):
    first = run_producer(tmp_path, text_worker(), StartableMedia())
    from tests.fakes import FakeWorker

    idle_text = FakeWorker({})
    idle_media = StartableMedia()
    second = run_producer(tmp_path, idle_text, idle_media)
    assert idle_text.requests == []
    assert [r["op"] for r in idle_media.requests] == ["release", "release"]
    assert second["channels"] == first["channels"]


@pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="ffmpeg not installed"
)
def test_aac_copy_is_smaller_and_keeps_the_wav_duration(tmp_path):
    source = tmp_path / "channel-en-narration.wav"
    write_wav(source, 24000 * 3 + 123)
    encoded = encode_aac(source, source.with_suffix(".m4a"))
    assert encoded == source.with_suffix(".m4a")
    assert encoded.stat().st_size < source.stat().st_size
    assert not list(tmp_path.glob("*.part"))
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", encoded],
        check=True,
        capture_output=True,
        text=True,
    )
    assert float(probe.stdout) == pytest.approx(3 + 123 / 24000, abs=0.001)


def test_aac_failure_publishes_the_wav(tmp_path, monkeypatch):
    from news_channel.live import broadcast

    source = tmp_path / "channel-en-narration.wav"
    write_wav(source, 2400)
    monkeypatch.setattr(broadcast.shutil, "which", lambda name: None)
    assert encode_aac(source, source.with_suffix(".m4a")) == source

    def fail(*args, **kwargs):
        raise subprocess.CalledProcessError(1, "ffmpeg")

    monkeypatch.setattr(broadcast.shutil, "which", lambda name: "/bin/ffmpeg")
    monkeypatch.setattr(broadcast.subprocess, "run", fail)
    assert encode_aac(source, source.with_suffix(".m4a")) == source
    assert sorted(path.name for path in tmp_path.iterdir()) == [source.name]


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")
def test_webp_copy_is_smaller_than_png(tmp_path):
    source = tmp_path / "beat.png"
    subprocess.run(
        [
            shutil.which("ffmpeg"),
            "-nostdin",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc2=size=256x256:duration=1:rate=1",
            "-frames:v",
            "1",
            str(source),
        ],
        check=True,
    )
    encoded = encode_webp(source, source.with_suffix(".webp"))
    assert encoded == source.with_suffix(".webp")
    data = encoded.read_bytes()
    assert data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    assert encoded.stat().st_size < source.stat().st_size
    assert not list(tmp_path.glob("*.part"))


def test_webp_failure_publishes_the_png(tmp_path, monkeypatch):
    from news_channel.live import broadcast

    source = tmp_path / "beat.png"
    source.write_bytes(b"png")
    monkeypatch.setattr(broadcast.shutil, "which", lambda name: None)
    assert encode_webp(source, source.with_suffix(".webp")) == source

    def fail(*args, **kwargs):
        raise subprocess.CalledProcessError(1, "ffmpeg")

    monkeypatch.setattr(broadcast.shutil, "which", lambda name: "/bin/ffmpeg")
    monkeypatch.setattr(broadcast.subprocess, "run", fail)
    assert encode_webp(source, source.with_suffix(".webp")) == source
    assert sorted(path.name for path in tmp_path.iterdir()) == [source.name]


def test_fallback_still_is_copied_so_load_bundle_succeeds_after_restart(tmp_path):
    from news_channel.live.preview import load_bundle

    media = StartableMedia(fail_plate=[1])
    run_producer(tmp_path, text_worker(), media)
    reloaded = load_bundle(tmp_path)
    assert reloaded["media"]
    for local_path in reloaded["media"].values():
        assert Path(local_path).is_file(), f"missing reloaded media: {local_path}"
    assert (tmp_path / "technology.jpg").is_file()
