"""Desk-and-rooms wheel. Topic rooms air first. The desk refers to stories already told."""

from __future__ import annotations

from news_channel.models import BulletinScript, PulseStory, ScriptSegment


def _room_stories(stories: list[PulseStory], pulses: list[str], cap: int) -> list[PulseStory]:
    allowed = {p.lower() for p in pulses}
    matched = [s for s in stories if allowed.intersection(s.topics)]
    matched.sort(key=lambda s: s.engagement_score, reverse=True)
    picked: list[PulseStory] = []
    seen: set[str] = set()
    for story in matched:
        if story.dedupe_key in seen:
            continue
        seen.add(story.dedupe_key)
        picked.append(story)
        if len(picked) >= cap:
            break
    return picked


def _segment(
    *,
    story_id: str,
    headline: str,
    spoken: str,
    caption: str,
    source: str,
    room: dict,
    kind: str,
) -> ScriptSegment:
    return ScriptSegment(
        story_id=story_id,
        headline=headline,
        spoken=spoken,
        caption=caption,
        source=source,
        room_id=str(room.get("id", "")),
        room_name=str(room.get("name", "")),
        anchor=str(room.get("anchor", "")),
        kind=kind,
    )


def _home_room(url: str, rooms: list[tuple[dict, list[PulseStory]]]) -> str:
    for room, told in rooms:
        if any(s.dedupe_key == url for s in told):
            return str(room.get("name", "the room"))
    return "another room"


def build_wheel(
    stories: list[PulseStory],
    cfg: dict,
    *,
    language: str = "en",
) -> tuple[BulletinScript, list[str]]:
    """Return the wheel script and the dedupe keys that were aired."""
    rooms_cfg = list(cfg.get("rooms") or [])
    if not rooms_cfg:
        raise ValueError("rooms config is empty")
    cap = int(cfg.get("ingest", {}).get("stories_per_room", 4))
    desk = next((r for r in rooms_cfg if r.get("role") == "desk"), rooms_cfg[0])
    topic_rooms = [r for r in rooms_cfg if r.get("id") != desk.get("id")]

    desk_list = _room_stories(stories, list(desk.get("pulses") or []), cap)
    security = next((r for r in topic_rooms if r.get("interrupt")), None)
    order = list(topic_rooms)
    if security and desk_list:
        sec_urls = {
            s.dedupe_key
            for s in stories
            if {p.lower() for p in security.get("pulses") or []}.intersection(s.topics)
        }
        if desk_list[0].dedupe_key in sec_urls:
            order = [security] + [r for r in order if r.get("id") != security.get("id")]

    told: list[tuple[dict, list[PulseStory]]] = []
    segments: list[ScriptSegment] = []
    quiet: list[str] = []
    aired: list[str] = []

    for room in order:
        fresh = _room_stories(stories, list(room.get("pulses") or []), cap)
        fresh = [s for s in fresh if s.dedupe_key not in {t.dedupe_key for _, batch in told for t in batch}]
        if not fresh:
            quiet.append(str(room.get("name", room.get("id", "room"))))
            continue
        anchor = str(room.get("anchor", "the anchor"))
        name = str(room.get("name", "the room"))
        segments.append(
            _segment(
                story_id=f"handoff-{room.get('id')}",
                headline=name,
                spoken=f"We're going to the {name} room. {anchor} has the briefing.",
                caption=f"{name} · {anchor}",
                source=anchor,
                room=room,
                kind="handoff",
            )
        )
        for story in fresh:
            segments.append(
                _segment(
                    story_id=story.id,
                    headline=story.headline[:120],
                    spoken=(
                        f"{story.headline}. {story.summary or 'Reports continue to develop.'} "
                        f"According to {story.source_name}."
                    ),
                    caption=story.headline[:80],
                    source=story.source_name,
                    room=room,
                    kind="story",
                )
            )
            aired.append(story.dedupe_key)
        told.append((room, fresh))

    told_urls = {s.dedupe_key for _, batch in told for s in batch}
    for story in desk_list:
        if story.dedupe_key in told_urls:
            home = _home_room(story.dedupe_key, told)
            segments.append(
                _segment(
                    story_id=f"referral-{story.id}",
                    headline=story.headline[:120],
                    spoken=f"We already covered this in the {home} room. {story.headline}.",
                    caption=f"Already in the {home} room",
                    source=story.source_name,
                    room=desk,
                    kind="referral",
                )
            )
            aired.append(story.dedupe_key)
            continue
        segments.append(
            _segment(
                story_id=story.id,
                headline=story.headline[:120],
                spoken=(
                    f"{story.headline}. {story.summary or 'Reports continue to develop.'} "
                    f"According to {story.source_name}."
                ),
                caption=story.headline[:80],
                source=story.source_name,
                room=desk,
                kind="story",
            )
        )
        aired.append(story.dedupe_key)

    visiting = [str(room.get("name")) for room, _ in told]
    intro = "This is Alice's News."
    if visiting:
        intro += " This hour we go to " + ", ".join(visiting) + "."
    if quiet:
        intro += " Quiet this hour: " + ", ".join(quiet) + "."
    if not segments:
        intro += " The rooms are quiet, so we are holding the last briefing."

    script = BulletinScript(
        language=language,
        intro=intro,
        outro="That's the wheel. The rooms stay up until the next edition.",
        segments=segments,
    )
    return script, aired