import shutil
import subprocess
import wave
from pathlib import Path

import pytest

from news_channel.live.broadcast import (
    IMAGE_STEPS,
    IMAGE_STYLE,
    animate_beats,
    build_preview_bundle,
    encode_aac,
    encode_h264_mp4,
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
    def __init__(self, fail_plate=(), fail_animate=()):
        self.requests = []
        self.fail_plate = set(fail_plate)
        self.fail_animate = set(fail_animate)
        self.plate_count = 0
        self.animate_count = 0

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
        if op == "animate":
            index = self.animate_count
            self.animate_count += 1
            if index in self.fail_animate:
                raise WorkerError("simulated video failure")
            path = Path(payload["output"])
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"avi-bytes")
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


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg not installed")
def test_encode_h264_mp4_produces_silent_faststart_mp4(tmp_path):
    raw = tmp_path / "raw.avi"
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
            "testsrc2=size=160x96:duration=1:rate=8",
            "-c:v",
            "mjpeg",
            str(raw),
        ],
        check=True,
    )
    encoded = encode_h264_mp4(raw, tmp_path / "clip.mp4")
    assert encoded == tmp_path / "clip.mp4"
    assert encoded.stat().st_size > 0
    assert not list(tmp_path.glob("*.part"))
    if shutil.which("ffprobe"):
        streams = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "stream=codec_type,codec_name", "-of", "csv=p=0", encoded],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        assert "h264" in streams
        assert "audio" not in streams


def test_animate_beats_respects_budget_caches_and_falls_back_on_error(tmp_path, monkeypatch):
    from news_channel.live import broadcast

    assets = tmp_path / "assets"
    assets.mkdir()
    still0 = assets / "b0.png"
    still1 = assets / "b1.png"
    fallback = tmp_path / "technology.jpg"
    for p in (still0, still1, fallback):
        p.write_bytes(b"png")

    def fake_encode(raw_video: Path, output: Path) -> Path:
        output.write_bytes(b"mp4-bytes")
        return output

    monkeypatch.setattr(broadcast, "encode_h264_mp4", fake_encode)

    # Budget caps animation to first beat; second beat stays still-only.
    media = FakeMedia()
    clips = animate_beats(media, document(), [still0, still1], assets, budget=1)
    assert clips[0] is not None and clips[0].suffix == ".mp4" and clips[0].is_file()
    assert clips[1] is None
    assert [r["op"] for r in media.requests] == ["animate"]

    # Second call reuses content-hashed MP4 without calling worker again.
    again = FakeMedia()
    assert animate_beats(again, document(), [still0, still1], assets, budget=1) == clips
    assert again.requests == []

    # Fallback still (outside assets dir) is skipped, and worker errors fall back to None.
    failing = FakeMedia(fail_animate=[0])
    failed_clips = animate_beats(failing, document(), [fallback, still1], assets, budget=2)
    assert failed_clips == [None, None]
    assert len(failing.requests) == 1


def test_producer_animates_beats_after_image_release_and_shares_clips(tmp_path, monkeypatch):
    from news_channel.live import broadcast
    from news_channel.live.preview import load_bundle
    from news_channel.live.producer import produce_stories
    from news_channel.live.types import Story

    def fake_encode(raw_video: Path, output: Path) -> Path:
        output.write_bytes(b"mp4-bytes")
        return output

    monkeypatch.setattr(broadcast, "encode_h264_mp4", fake_encode)
    media = StartableMedia()
    story = Story("robotics-04", "Robot", "Summary", "https://example.test/original", room="technology")
    bundle = produce_stories(
        [story],
        tmp_path,
        ["en", "es", "fr"],
        text_worker=text_worker(),
        media_worker=media,
        animate_beats_limit=1,
    )
    channels = bundle["channels"]
    # Beat 0 gets a shared video across all languages; beat 1 stays still-only.
    videos_b0 = {c["beats"][0].get("video") for c in channels.values()}
    assert len(videos_b0) == 1
    video_url = next(iter(videos_b0))
    assert video_url and video_url.endswith(".mp4")
    assert all("video" not in c["beats"][1] for c in channels.values())

    ops = [(r["op"], r.get("family")) for r in media.requests]
    assert ops.index(("release", "image")) < ops.index(("animate", None))
    assert ops.index(("animate", None)) < ops.index(("release", "video"))

    reloaded = load_bundle(tmp_path)
    assert video_url in reloaded["media"]
    assert Path(reloaded["media"][video_url]).is_file()


def test_sanitize_for_speech_strips_emojis_and_variation_selectors_keeping_accents():
    from news_channel.live.broadcast import sanitize_for_speech

    raw = "⚠️\uFE0F Alert: 🚨 Café résumé — Acción rápida! \u200D ‖ ↑ → 日本語 العربية हिन्दी"
    cleaned = sanitize_for_speech(raw)
    assert cleaned == "Alert: Café résumé - Acción rápida! 日本語 العربية हिन्दी"
    assert "\u2016" not in cleaned and "\u2191" not in cleaned


def test_narrate_beats_retries_on_unsupported_tts_codepoint(tmp_path):
    class RejectingOnceMedia(FakeMedia):
        def __init__(self):
            super().__init__()
            self.rejected = False

        def request(self, payload, timeout=None):
            if payload["op"] == "speak" and not self.rejected and "#" in payload["text"]:
                self.rejected = True
                raise WorkerError("supertonic.synthesize: unsupported character U+35")
            return super().request(payload, timeout=timeout)

    doc = BroadcastDocument(
        story_id="s1",
        url="https://example.test/1",
        headline="H",
        caption="C",
        language="en",
        beats=[VisualBeat("s1-b0", 0, 0, "Tag #InfoSec live.", "Scene")],
    )
    media = RejectingOnceMedia()
    paths, durations = narrate_beats(media, doc, tmp_path)
    assert len(paths) == 1 and durations == [1.0]
    assert "#" not in media.requests[-1]["text"]


def test_producer_animates_all_beats_when_limit_is_negative_one(tmp_path, monkeypatch):
    from news_channel.live import broadcast
    from news_channel.live.producer import produce_stories
    from news_channel.live.types import Story

    def fake_encode(raw_video: Path, output: Path) -> Path:
        output.write_bytes(b"mp4-bytes")
        return output

    monkeypatch.setattr(broadcast, "encode_h264_mp4", fake_encode)
    media = StartableMedia()
    story = Story("robotics-04", "Robot", "Summary", "https://example.test/original", room="technology")
    bundle = produce_stories(
        [story],
        tmp_path,
        ["en", "es"],
        text_worker=text_worker(),
        media_worker=media,
        animate_beats_limit=-1,
    )
    for timeline in bundle["channels"].values():
        assert all(beat.get("video", "").endswith(".mp4") for beat in timeline["beats"])
    assert len([r for r in media.requests if r["op"] == "animate"]) == 2


def test_anchor_desk_applies_only_to_opening_beat_of_visit(tmp_path, monkeypatch):
    from news_channel.live import broadcast
    from news_channel.live.anchors import anchor_desk_prompt, anchor_motion_prompt
    from news_channel.live.producer import produce_stories
    from news_channel.live.types import Story
    from tests.fakes import FakeWorker, localize_json_response, write_json_response

    assert "live television broadcast studio" in anchor_desk_prompt("technology", "A robot arm").lower()
    assert "slow, steady television studio camera" in anchor_motion_prompt("technology").lower()

    def fake_encode(raw_video: Path, output: Path) -> Path:
        output.write_bytes(b"mp4-bytes")
        return output

    monkeypatch.setattr(broadcast, "encode_h264_mp4", fake_encode)

    s1 = Story("s1", "First", "Summary 1", "https://example.test/1", room="technology")
    s2 = Story("s2", "Second", "Summary 2", "https://example.test/2", room="technology")
    w = FakeWorker(
        {
            "write": [
                write_json_response(
                    headline="First",
                    caption="First",
                    sentences=["A.", "B."],
                    beats=[
                        {"sentence_start": 0, "sentence_end": 0, "visual_brief": "Robot in lab"},
                        {"sentence_start": 1, "sentence_end": 1, "visual_brief": "Sensor close-up"},
                    ],
                ),
                write_json_response(
                    headline="Second",
                    caption="Second",
                    sentences=["C.", "D."],
                    beats=[
                        {"sentence_start": 0, "sentence_end": 0, "visual_brief": "Solar array"},
                        {"sentence_start": 1, "sentence_end": 1, "visual_brief": "Grid room"},
                    ],
                ),
            ],
            "localize": [
                localize_json_response(texts=["A es.", "B es."]),
                localize_json_response(texts=["C es.", "D es."]),
            ],
        }
    )
    media = StartableMedia()
    produce_stories(
        [s1, s2],
        tmp_path,
        ["en", "es"],
        text_worker=w,
        media_worker=media,
        animate_beats_limit=-1,
        anchor_desk=True,
    )
    plate_prompts = [r["prompt"] for r in media.requests if r["op"] == "plate"]
    animate_prompts = [r["prompt"] for r in media.requests if r["op"] == "animate"]
    assert len(plate_prompts) == 4
    assert len(animate_prompts) == 4
    # Only Story 0 Beat 0 uses the newsroom anchor desk framing and gentle desk motion.
    assert "live television broadcast studio" in plate_prompts[0].lower()
    assert "screen" not in plate_prompts[0].lower()
    assert "no text" not in plate_prompts[0].lower()
    assert all("live television broadcast studio" not in p.lower() for p in plate_prompts[1:])
    assert "slow, steady television studio camera" in animate_prompts[0].lower()
    assert all("slow, steady television studio camera" not in p.lower() for p in animate_prompts[1:])


def test_sanitize_visual_brief_removes_screens_overlays_quotes_and_pink_elephants():
    from news_channel.live.broadcast import image_prompt, sanitize_visual_brief

    raw = (
        'Slow-motion shot of rain on an Orlando street, followed by a graphic overlay '
        'showing a map of Central Florida. A person checks a weather radar screen with '
        '"STORM ALERT" and no text, no logos, no headlines.'
    )
    cleaned = sanitize_visual_brief(raw)
    low = cleaned.lower()
    assert "rain on an orlando street" in low
    assert "graphic overlay" not in low
    assert "map" not in low
    assert "radar screen" not in low
    assert "storm alert" not in low
    assert "no text" not in low
    assert "no logos" not in low
    prompt = image_prompt(raw).lower()
    assert "no headline" not in prompt
    assert "no text" not in prompt


def test_interview_inbox_scan_and_multilingual_dual_voice_packaging(tmp_path):
    import json

    from news_channel.live.interviews import (
        archive_interview_packet,
        produce_interview_edition,
        scan_interview_inbox,
    )
    from tests.fakes import FakeWorker, localize_json_response

    inbox = tmp_path / "inbox"
    pkt = inbox / "interview-abc123"
    pkt.mkdir(parents=True)

    # Write real 24 kHz mono guest & host WAVs (1.0s each).
    for fname in ("turn-00-guest.wav", "turn-01-host.wav"):
        with wave.open(str(pkt / fname), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(24000)
            wf.writeframes(b"\0\0" * 24000)

    (pkt / "interview.json").write_text(
        json.dumps(
            {
                "id": "interview-abc123",
                "createdAt": "2026-12-13T07:00:00Z",
                "room": "technology",
                "headline": "Exclusive: Inside the Rotterdam Battery Trial",
                "caption": "Dr. Jane Doe, Grid Labs",
                "guestName": "Dr. Jane Doe",
                "hostName": "Alice",
                "sourceUrl": "https://dap.news",
                "brief": "Grid-scale solid-state storage trial.",
                "turns": [
                    {
                        "speaker": "guest",
                        "name": "Dr. Jane Doe",
                        "text": "Thermal balancing held steady below two degrees.",
                        "audio": "turn-00-guest.wav",
                    },
                    {
                        "speaker": "host",
                        "name": "Alice",
                        "text": "How quickly can utilities scale this architecture?",
                        "audio": "turn-01-host.wav",
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    editions = scan_interview_inbox(inbox)
    assert len(editions) == 1
    edition = editions[0]
    assert edition.pulse == "interview"
    assert edition.room == "technology"

    tw = FakeWorker(
        {
            "localize": [
                localize_json_response(
                    headline="Exclusiva: Prueba de baterías en Róterdam",
                    caption="Dra. Jane Doe, Grid Labs",
                    texts=[
                        "Dra. Jane Doe: El equilibrio térmico se mantuvo por debajo de dos grados.",
                        "Alice: ¿Qué tan rápido pueden escalar esta arquitectura las empresas eléctricas?",
                    ],
                )
            ]
        }
    )
    media = StartableMedia()
    out_dir = tmp_path / "out"
    bundle = produce_interview_edition(
        edition,
        out_dir,
        ["en", "es"],
        text_worker=tw,
        media_worker=media,
    )
    assert set(bundle["channels"].keys()) == {"en", "es"}
    assert len(bundle["channels"]["en"]["beats"]) == 2
    assert bundle["channels"]["en"]["beats"][0]["source_kind"] == "interview"

    # English reused the real recorded WAVs (zero `en` speak calls), while Spanish dubbed
    # guest in M1 and host in default F1!
    speak_reqs = [r for r in media.requests if r["op"] == "speak"]
    assert all(r["language"] == "es" for r in speak_reqs)
    assert len(speak_reqs) == 2
    assert speak_reqs[0].get("voice") == "M1"
    assert speak_reqs[1].get("voice", "F1") == "F1"

    archived = archive_interview_packet(pkt, tmp_path / "processed")
    assert archived is not None and archived.is_dir()
    assert not pkt.exists()
    assert scan_interview_inbox(inbox) == []


def test_flux3_and_ltx_profiles_and_selective_cadence(tmp_path, monkeypatch):
    from news_channel.live.broadcast import animate_beats, image_profile, video_profile

    monkeypatch.setenv("QVAC_IMAGE_ENGINE", "flux3")
    monkeypatch.setenv("QVAC_VIDEO_ENGINE", "ltx")
    assert image_profile() == ("flux3", 1024, 16)
    assert video_profile() == ("ltx", 512, 512, 145, 24, 8)

    doc = BroadcastDocument(
        story_id="st-cadence",
        url="https://example.com/st",
        headline="Cadence test",
        caption="Mixed video and stills",
        language="en",
        beats=[
            VisualBeat(id=f"st-cadence-b{i}", sentence_start=i, sentence_end=i, text=f"Beat {i}.", visual_brief=f"Scene {i}")
            for i in range(4)
        ],
    )
    stills = []
    for i in range(4):
        p = tmp_path / f"st-cadence-b{i}.png"
        p.write_bytes(b"fake-png")
        stills.append(p)

    seen_reqs = []

    class FakeVideoWorker:
        def request(self, req, timeout=None):
            seen_reqs.append(req)
            out = Path(req["output"])
            out.write_bytes(b"fake-avi")
            return {"result": {"path": str(out)}}

    monkeypatch.setattr(
        "news_channel.live.broadcast.decode_still_to_png",
        lambda src, dst, w, h: (dst.write_bytes(b"fake-resized-png"), dst)[1],
    )
    monkeypatch.setattr(
        "news_channel.live.broadcast.encode_h264_mp4",
        lambda src, dst: (dst.write_bytes(b"fake-mp4"), dst)[1],
    )

    clips = animate_beats(FakeVideoWorker(), doc, stills, tmp_path, budget=-1, every=2)
    assert [c is not None for c in clips] == [True, False, True, False]
    assert len(seen_reqs) == 2
    assert seen_reqs[0]["engine"] == "ltx"
    assert seen_reqs[0]["width"] == 512 and seen_reqs[0]["height"] == 512
    assert seen_reqs[0]["frames"] == 145 and seen_reqs[0]["fps"] == 24


def test_failed_translation_keeps_finished_languages_for_the_next_attempt(tmp_path, monkeypatch):
    import json

    from news_channel.live import producer
    from news_channel.live.types import Story
    from tests.fakes import localize_json_response

    calls = []
    broken = {"fr"}
    write = json.dumps(
        {
            "headline": "Trial",
            "caption": "Trial",
            "beats": [{"sentences": ["First point."], "visual_brief": "A robot lifts a crate"}],
        }
    )

    class Text:
        def __init__(self, **_kwargs):
            pass

        def start(self):
            pass

        def close(self):
            pass

        def request(self, payload, timeout=None):
            op, language = payload["op"], payload.get("language")
            calls.append((op, language))
            text = write if op == "write" else localize_json_response(texts=["Uno."])
            if language in broken:
                text = "{bad"
            return {"ok": True, "result": {"text": text}}

    monkeypatch.setattr(producer, "QvacWorker", Text)
    story = Story("robotics-04", "Robot", "Summary", "https://example.test/original", room="technology")

    def produce():
        return producer.produce_stories(
            [story], tmp_path, ["en", "es", "fr", "de"], media_worker=StartableMedia(), text_workers=2
        )

    with pytest.raises(ValueError, match="still invalid"):
        produce()
    calls.clear()
    broken.clear()
    assert set(produce()["channels"]) == {"en", "es", "fr", "de"}
    assert calls == [("localize", "fr")]


@pytest.mark.parametrize(
    ("workers", "threads", "expected"), [(1, 0, None), (1, 2, "2"), (3, 0, "4"), (3, 2, "2")]
)
def test_speech_thread_cap_reaches_the_worker(tmp_path, monkeypatch, workers, threads, expected):
    from news_channel.live import producer
    from news_channel.live.types import Story

    seen = []

    class Media(StartableMedia):
        def __init__(self, env=None, **_kwargs):
            super().__init__()
            seen.append(env)

    monkeypatch.setattr(producer, "QvacMediaWorker", Media)
    story = Story("robotics-04", "Robot", "Summary", "https://example.test/original", room="technology")
    producer.produce_stories(
        [story], tmp_path, ["en", "es", "fr"], text_worker=text_worker(),
        speech_workers=workers, speech_threads=threads, overlap_speech=True,
    )
    envs = [env for env in seen if env]
    assert len(envs) == (3 if expected else 0)
    assert all(env == {"QVAC_SPEECH_THREADS": expected} for env in envs)
