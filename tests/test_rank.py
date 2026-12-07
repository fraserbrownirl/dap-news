from news_channel.ingest.rank import rank_stories
from news_channel.models import PulseStory


def _story(sid: str, topics: list[str], engagement: float = 0) -> PulseStory:
    return PulseStory(
        id=sid,
        headline=sid,
        summary="",
        source_name="Src",
        source_url=f"https://ex/{sid}",
        topics=topics,
        engagement_score=engagement,
    )


def test_cross_topic_scores_higher():
    stories = [
        _story("a", ["ai"], 500),
        _story("b", ["ai", "robotics"], 50),
        _story("c", ["world"], 1000),
    ]
    ranked = rank_stories(stories, limit_min=2, limit_max=3)
    assert ranked[0].id == "b"