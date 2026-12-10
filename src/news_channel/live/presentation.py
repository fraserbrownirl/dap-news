"""Presentation timeline: the deterministic mapping from program time to the
story state a player should show. Built from measured narration durations so
text and image changes land on real audio boundaries, not animation timers."""

from __future__ import annotations


def build_timeline(
    document: dict,
    durations: list[float],
    images: list[str],
    room: str = "",
    audios: list[str] | None = None,
    videos: list[str | None] | None = None,
) -> dict:
    """Assemble the JSON timeline served to the player.

    ``durations[i]`` is the decoded narration duration of beat ``i`` (seconds);
    ``images[i]`` is the media URL (or path) shown during that beat;
    ``audios[i]`` (optional) is the narration audio URL for that beat. Beat
    boundaries accumulate from those durations, so unequal beats are handled
    exactly and seeking is a pure function of program time.
    """
    beats = document["beats"]
    if len(durations) != len(beats):
        raise ValueError(f"got {len(durations)} durations for {len(beats)} beats")
    if len(images) != len(beats):
        raise ValueError(f"got {len(images)} images for {len(beats)} beats; every beat needs one")
    if audios is not None and len(audios) != len(beats):
        raise ValueError(f"got {len(audios)} audio URLs for {len(beats)} beats")
    if videos is not None and len(videos) != len(beats):
        raise ValueError(f"got {len(videos)} video URLs for {len(beats)} beats")
    for i, d in enumerate(durations):
        if not isinstance(d, (int, float)) or d <= 0:
            raise ValueError(f"beat {i} duration must be a positive number, got {d!r}")

    timeline_beats = []
    cursor = 0.0
    for i, (beat, duration, image) in enumerate(zip(beats, durations, images)):
        start = cursor
        end = cursor + float(duration)
        entry = {
            "id": beat["id"],
            "start": start,
            "end": end,
            "text": beat["text"],
            "image": image,
        }
        for field in ("author", "url", "source_kind"):
            if beat.get(field):
                entry[field] = beat[field]
        if audios is not None:
            entry["audio"] = audios[i]
        if videos is not None and videos[i]:
            entry["video"] = videos[i]
        timeline_beats.append(entry)
        cursor = end
    return {
        "story_id": document["story_id"],
        "language": document["language"],
        "headline": document["headline"],
        "caption": document["caption"],
        "room": room,
        "duration": cursor,
        "beats": timeline_beats,
    }


def presentation_at(timeline: dict, program_time: float) -> dict:
    """Return the story state to display at ``program_time``.

    Pure function of (timeline, program_time): the player calls this from the
    audio element's position, never from an independent timer. Times before the
    first beat and after the last clamp to the first/last beat so the final
    line stays readable when playback ends.
    """
    beats = timeline["beats"]
    if not beats:
        raise ValueError("timeline has no beats")
    t = float(program_time)
    if t <= beats[0]["start"]:
        chosen = beats[0]
    else:
        chosen = beats[-1]
        for beat in beats:
            if beat["start"] <= t < beat["end"]:
                chosen = beat
                break
    return {
        "beat_id": chosen["id"],
        "beat_text": chosen["text"],
        "image": chosen["image"],
        "headline": timeline["headline"],
        "caption": timeline["caption"],
        "room": timeline.get("room", ""),
        "program_time": max(0.0, min(t, timeline["duration"])),
    }
