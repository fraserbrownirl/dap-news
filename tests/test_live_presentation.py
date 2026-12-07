"""Ticket 1: presentation timeline — deterministic story state at program times,
plus the preview command's loopback URL."""

import json

from news_channel.live.presentation import build_timeline, presentation_at
from news_channel.live.types import Story

STORY = Story(
    id="robotics-04",
    title="Humanoid robot enters warehouse trials",
    synopsis="A robotics company has begun a warehouse trial.",
    url="https://example.test/original",
    why_it_matters="The trial tests commercial viability.",
    pulse="robotics",
    room="technology",
)

DOC = {
    "story_id": "robotics-04",
    "url": "https://example.test/original",
    "language": "en",
    "headline": "Warehouse robot trial begins",
    "caption": "Robot trial",
    "beats": [
        {
            "id": "robotics-04-b0",
            "sentence_start": 0,
            "sentence_end": 0,
            "text": "A robotics company has begun testing its humanoid robot in a commercial warehouse.",
        },
        {
            "id": "robotics-04-b1",
            "sentence_start": 1,
            "sentence_end": 1,
            "text": "The trial will examine whether the robot can sustain ordinary package-handling work.",
        },
    ],
}


def make_timeline(durations=(4.0, 2.0), images=("a.png", "b.png")):
    return build_timeline(DOC, durations=durations, images=list(images), room="technology")


# -- presentation_at --------------------------------------------------------


def test_presentation_at_start_middle_end():
    timeline = make_timeline()
    # start of story
    state = presentation_at(timeline, 0.0)
    assert state["beat_id"] == "robotics-04-b0"
    assert state["beat_text"] == DOC["beats"][0]["text"]
    assert state["image"] == "a.png"
    assert state["headline"] == "Warehouse robot trial begins"
    assert state["caption"] == "Robot trial"
    assert state["room"] == "technology"
    assert state["program_time"] == 0.0
    # middle: inside the second (unequal) beat
    state = presentation_at(timeline, 4.5)
    assert state["beat_id"] == "robotics-04-b1"
    assert state["beat_text"] == DOC["beats"][1]["text"]
    assert state["image"] == "b.png"
    # end: clamped to the last beat, still readable
    state = presentation_at(timeline, 99.0)
    assert state["beat_id"] == "robotics-04-b1"
    assert state["beat_text"] == DOC["beats"][1]["text"]


def test_presentation_at_negative_time_clamps_to_start():
    timeline = make_timeline()
    state = presentation_at(timeline, -3.0)
    assert state["beat_id"] == "robotics-04-b0"
    assert state["program_time"] == 0.0


def test_presentation_at_uses_measured_boundaries():
    """Boundaries come from decoded narration durations, not fixed intervals."""
    timeline = make_timeline(durations=(1.5, 7.25))
    assert timeline["beats"][0]["start"] == 0.0
    assert timeline["beats"][1]["start"] == 1.5
    assert timeline["duration"] == 8.75
    # just before the measured boundary and just after it
    assert presentation_at(timeline, 1.49)["beat_id"] == "robotics-04-b0"
    assert presentation_at(timeline, 1.5)["beat_id"] == "robotics-04-b1"


def test_build_timeline_requires_matching_durations():
    try:
        build_timeline(DOC, durations=(4.0,), images=["a.png"])
    except ValueError:
        pass
    else:
        raise AssertionError("expected ValueError for duration/beat count mismatch")


def test_build_timeline_requires_images_for_every_beat():
    try:
        build_timeline(DOC, durations=(4.0, 2.0), images=["a.png"])
    except ValueError:
        pass
    else:
        raise AssertionError("expected ValueError for missing image")


# -- preview URL ------------------------------------------------------------


def test_preview_url_reports_working_loopback(tmp_path):
    from news_channel.live.preview import PreviewServer

    bundle = {
        "timeline": make_timeline(),
        "story": {"title": STORY.title, "room": STORY.room, "url": STORY.url},
    }
    server = PreviewServer(bundle, host="127.0.0.1")
    try:
        server.start()
        url = server.url()
        assert url.startswith("http://127.0.0.1:")
        assert url != "http://127.0.0.1:0"
        # the loopback server actually answers a request
        import urllib.request

        with urllib.request.urlopen(url + "/api/timeline", timeout=5) as resp:
            served = json.loads(resp.read().decode("utf-8"))
        assert served["duration"] == 6.0
        assert served["story_id"] == "robotics-04"
        assert served["beats"][0]["start"] == 0.0
        with urllib.request.urlopen(url + "/api/story", timeout=5) as resp:
            story = json.loads(resp.read().decode("utf-8"))
        assert story["title"] == STORY.title
    finally:
        server.stop()
