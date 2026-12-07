from news_channel.models import PulseStory
from news_channel.rundown import build_wheel

ROOMS = {
    "rooms": [
        {"id": "desk", "name": "Desk", "anchor": "Alice", "role": "desk", "pulses": ["top-20"]},
        {"id": "world", "name": "World", "anchor": "Lena", "role": "room", "pulses": ["world-news"]},
        {
            "id": "technology",
            "name": "Technology",
            "anchor": "Noah",
            "role": "room",
            "pulses": ["ai-industry"],
        },
        {
            "id": "security",
            "name": "Security",
            "anchor": "Marcus",
            "role": "room",
            "interrupt": True,
            "pulses": ["cybersecurity"],
        },
    ],
    "ingest": {"stories_per_room": 4},
}


def _story(sid: str, pulse: str, url: str, score: float = 1) -> PulseStory:
    return PulseStory(
        id=sid,
        headline=sid,
        summary="A fact.",
        source_name="Wire",
        source_url=url,
        topics=[pulse],
        engagement_score=score,
    )


def test_topic_rooms_air_before_the_desk_refers():
    stories = [
        _story("top-ai", "top-20", "https://ex/ai", 50),
        _story("ai", "ai-industry", "https://ex/ai", 10),
        _story("world", "world-news", "https://ex/world", 5),
    ]
    script, aired = build_wheel(stories, ROOMS)
    kinds = [(seg.room_id, seg.kind, seg.story_id) for seg in script.segments]
    assert ("technology", "story", "ai") in kinds
    assert ("desk", "story", "top-ai") not in kinds
    referral = next(seg for seg in script.segments if seg.kind == "referral")
    assert "Technology room" in referral.spoken
    assert "https://ex/ai" in aired
    assert kinds.index(("world", "handoff", "handoff-world")) < kinds.index(
        ("desk", "referral", "referral-top-ai")
    )


def test_security_interrupts_when_it_leads_top_20():
    stories = [
        _story("top-cyber", "top-20", "https://ex/cyber", 90),
        _story("cyber", "cybersecurity", "https://ex/cyber", 20),
        _story("world", "world-news", "https://ex/world", 5),
    ]
    script, _aired = build_wheel(stories, ROOMS)
    handoffs = [seg.room_id for seg in script.segments if seg.kind == "handoff"]
    assert handoffs[0] == "security"


def test_quiet_room_is_named_and_skipped():
    stories = [_story("world", "world-news", "https://ex/world", 5)]
    script, _aired = build_wheel(stories, ROOMS)
    assert "Quiet this hour" in script.intro
    assert "Technology" in script.intro
    assert all(seg.room_id != "technology" for seg in script.segments)
