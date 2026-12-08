"""Pipeline: model-text parsing, beat coverage validation, beat-ID derivation,
and the write/localize orchestration used by the CLI."""

from __future__ import annotations

import json
import re
from typing import Protocol

from .types import BroadcastDocument, LocalizedBeat, Story, VisualBeat
from .worker import WorkerError

# Two marker forms occur in the wild:
#   - the runtime-separated form <|thinking|>...<|/thinking|>
#   - the recorded Qwen smoke output form .
_THINKING_BLOCK = re.compile(
    r"\s*(?:<\|thinking\|>|\u003cthink\u003e)\s*(.*?)\s*(?:<\|/thinking\|>|\u003c/think\u003e)\s*",
    re.DOTALL,
)


def strip_leading_reasoning_block(text: str) -> str:
    """Strip one leading completed Qwen reasoning block, if present."""
    match = _THINKING_BLOCK.match(text)
    if match:
        return text[match.end() :].lstrip()
    return text.strip()


def parse_model_json(text: str) -> dict:
    """Parse the model's JSON object, tolerating stray surrounding whitespace."""
    stripped = strip_leading_reasoning_block(text)
    try:
        data = json.loads(stripped)
    except json.JSONDecodeError as err:
        # Fall back to the outermost brace-delimited object, if any.
        start, end = stripped.find("{"), stripped.rfind("}")
        if start == -1 or end <= start:
            raise ValueError(f"malformed JSON from model: {err.msg} at char {err.pos}") from err
        data = json.loads(stripped[start : end + 1])
    if not isinstance(data, dict):
        raise TypeError("model JSON is not an object")
    return data


class Worker(Protocol):
    def request(self, payload: dict, timeout: float | None = None) -> dict: ...


def request_json(worker: Worker, payload: dict, timeout: float | None = None) -> dict:
    """Send a request; on malformed/structurally invalid model output, retry
    exactly once with a concise validation error. Second failure raises."""
    previous_error: str | None = None
    last_error = "unknown"
    for _attempt in range(2):
        message = dict(payload)
        if previous_error is not None:
            message["previous_error"] = previous_error
        response = worker.request(message, timeout=timeout)
        if not isinstance(response, dict) or not response.get("ok"):
            error = response.get("error") if isinstance(response, dict) else None
            raise WorkerError(str(error or "worker reported failure"))
        text = response["result"]["text"]
        try:
            data = parse_model_json(text)
            if payload.get("op") == "write":
                data = normalize_write_payload(data)
                validate_write_payload(data)
            else:
                validate_localize_payload(data)
            return data
        except (ValueError, TypeError) as err:
            previous_error = str(err)
            last_error = previous_error
    raise ValueError(f"model output still invalid after one retry: {last_error}")


def normalize_write_payload(data: dict) -> dict:
    """Flatten beats that carry their own sentences into the flat form.

    The writer returns ``beats: [{sentences: [...], visual_brief}]`` so coverage
    and order are structural. Python derives ``sentences`` and the inclusive
    ``sentence_start``/``sentence_end`` ranges; the flat form passes through.
    """
    beats = data.get("beats")
    if "sentences" in data or not isinstance(beats, list) or not beats:
        return data
    sentences: list = []
    flat = []
    for beat in beats:
        own = beat.get("sentences") if isinstance(beat, dict) else None
        if not isinstance(own, list) or not own:
            raise ValueError("each beat needs a non-empty sentences list")
        start = len(sentences)
        sentences.extend(own)
        flat.append(
            {
                "sentence_start": start,
                "sentence_end": len(sentences) - 1,
                "visual_brief": beat.get("visual_brief"),
            }
        )
    return {**data, "sentences": sentences, "beats": flat}


def validate_write_payload(data: dict) -> None:
    if not isinstance(data.get("headline"), str) or not data["headline"].strip():
        raise ValueError("headline missing or not a string")
    if not isinstance(data.get("caption"), str) or not data["caption"].strip():
        raise ValueError("caption missing or not a string")
    sentences = data.get("sentences")
    if (
        not isinstance(sentences, list)
        or not sentences
        or not all(isinstance(s, str) and s.strip() for s in sentences)
    ):
        raise ValueError("sentences must be a non-empty list of strings")
    beats = data.get("beats")
    if not isinstance(beats, list) or not beats:
        raise ValueError("beats must be a non-empty list")
    for beat in beats:
        if not isinstance(beat, dict):
            raise TypeError("each beat must be an object")
        for key in ("sentence_start", "sentence_end"):
            if not isinstance(beat.get(key), int):
                raise TypeError(f"beat {key} must be an integer")
        if not isinstance(beat.get("visual_brief"), str):
            raise TypeError("beat visual_brief must be a string")
    validate_beat_coverage(sentences, beats)


def validate_localize_payload(data: dict) -> None:
    if not isinstance(data.get("headline"), str) or not data["headline"].strip():
        raise ValueError("localized headline missing or not a string")
    if not isinstance(data.get("caption"), str) or not data["caption"].strip():
        raise ValueError("localized caption missing or not a string")
    beats = data.get("beats")
    if not isinstance(beats, list) or not beats:
        raise ValueError("localized beats must be a non-empty list")
    for beat in beats:
        if (
            not isinstance(beat, dict)
            or not isinstance(beat.get("text"), str)
            or not beat["text"].strip()
        ):
            raise ValueError("each localized beat needs a non-empty text string")


def validate_beat_coverage(sentences: list[str], beats: list[dict]) -> None:
    """Beats must be contiguous, ordered, inclusive zero-based ranges that
    cover every sentence exactly once."""
    n = len(sentences)
    covered = [0] * n
    prev_end = -1
    for beat in beats:
        start, end = beat["sentence_start"], beat["sentence_end"]
        if start < 0 or end < start or end >= n:
            raise ValueError(f"beat range [{start}, {end}] is outside the {n} sentences")
        if start != prev_end + 1:
            raise ValueError(
                f"beat coverage gap or overlap: beat starts at {start}, "
                f"previous beat ended at {prev_end}"
            )
        for i in range(start, end + 1):
            covered[i] += 1
        prev_end = end
    if prev_end != n - 1:
        raise ValueError(f"beats cover only up to sentence {prev_end}, not {n - 1}")
    for i, count in enumerate(covered):
        if count != 1:
            raise ValueError(f"sentence {i} is covered {count} times, must be exactly once")


def beat_id(story_id: str, index: int) -> str:
    """Deterministic beat ID derived in Python, never asked from the model."""
    return f"{story_id}-b{index}"


def build_english_document(story: Story, write_data: dict) -> BroadcastDocument:
    sentences = write_data["sentences"]
    beats = [
        VisualBeat(
            id=beat_id(story.id, i),
            sentence_start=beat["sentence_start"],
            sentence_end=beat["sentence_end"],
            text=" ".join(sentences[beat["sentence_start"] : beat["sentence_end"] + 1]),
            visual_brief=beat["visual_brief"],
        )
        for i, beat in enumerate(write_data["beats"])
    ]
    return BroadcastDocument(
        story_id=story.id,
        url=story.url,
        headline=write_data["headline"],
        caption=write_data["caption"],
        language="en",
        beats=beats,
    )


def build_localized_document(
    story: Story,
    english: BroadcastDocument,
    localize_data: dict,
    language: str,
) -> BroadcastDocument:
    localized = localize_data["beats"]
    if len(localized) != len(english.beats):
        raise ValueError(
            f"localization returned {len(localized)} beats, expected "
            f"{len(english.beats)} (no reordering, merging, or splitting allowed)"
        )
    beats = [
        LocalizedBeat(
            id=en.id,  # Python attaches the existing deterministic beat IDs
            sentence_start=en.sentence_start,
            sentence_end=en.sentence_end,
            text=loc["text"],
        )
        for en, loc in zip(english.beats, localized)
    ]
    return BroadcastDocument(
        story_id=story.id,
        url=story.url,
        headline=localize_data["headline"],
        caption=localize_data["caption"],
        language=language,
        beats=beats,  # type: ignore[arg-type]
    )


def build_spanish_document(story, english, localize_data):
    return build_localized_document(story, english, localize_data, "es")


def localize_document(story, english, worker, language, timeout=None):
    data = request_json(
        worker,
        {
            "op": "localize",
            "language": language,
            "headline": english.headline,
            "caption": english.caption,
            "beats": [{"text": beat.text} for beat in english.beats],
        },
        timeout=timeout,
    )
    return build_localized_document(story, english, data, language)


def produce(story: Story, worker: Worker, language: str = "es", timeout: float | None = None):
    """Full write + localize pipeline. Returns (English, localized) documents."""
    write_data = request_json(
        worker,
        {
            "op": "write",
            "story": {
                "id": story.id,
                "title": story.title,
                "synopsis": story.synopsis,
                "whyItMatters": story.why_it_matters,
                "url": story.url,
                "pulse": story.pulse,
                "room": story.room,
            },
        },
        timeout=timeout,
    )
    english = build_english_document(story, write_data)

    localized = localize_document(story, english, worker, language, timeout)
    return english, localized
