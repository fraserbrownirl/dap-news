from __future__ import annotations

from collections import defaultdict

from news_channel.models import PulseStory


def rank_stories(
    stories: list[PulseStory],
    *,
    limit_min: int,
    limit_max: int,
) -> list[PulseStory]:
    """Score stories: cross-topic presence weights highest, then engagement."""
    if not stories:
        return []

    by_key: dict[str, PulseStory] = {}
    topic_sets: dict[str, set[str]] = defaultdict(set)

    for story in stories:
        key = story.dedupe_key
        topic_sets[key].update(story.topics)
        existing = by_key.get(key)
        if existing is None or story.engagement_score > existing.engagement_score:
            by_key[key] = story

    scored: list[tuple[float, PulseStory]] = []
    for key, story in by_key.items():
        cross_topic = len(topic_sets[key])
        score = cross_topic * 1000.0 + story.engagement_score
        scored.append((score, story))

    scored.sort(key=lambda row: row[0], reverse=True)
    ranked = [s for _, s in scored]
    if len(ranked) <= limit_max:
        return ranked
    return ranked[:limit_max]