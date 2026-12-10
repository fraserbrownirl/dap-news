"""Pipeline: model-text parsing, beat coverage validation, beat-ID derivation,
and the write/localize orchestration used by the CLI."""

from __future__ import annotations

import json
import re
from typing import Protocol

from .sources import SourceEntry
from .types import BroadcastDocument, LocalizedBeat, Story, VisualBeat
from .worker import WorkerError

# Keep each Qwen chunk/localize call well within the 8192-token context window
# while supporting arbitrarily long verbatim posts and linked pages.
MAX_CHUNK_WINDOW_SENTENCES = 24
MAX_LOCALIZE_BATCH_BEATS = 4
MAX_LOCALIZE_BATCH_CHARS = 1400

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
            elif payload.get("op") == "chunk":
                sentences = (payload.get("source") or {}).get("sentences") or []
                validate_chunk_payload(data, sentences)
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


def validate_chunk_payload(data: dict, sentences: list[str]) -> None:
    if not isinstance(data.get("headline"), str) or not data["headline"].strip():
        raise ValueError("chunk headline missing or not a string")
    if not isinstance(data.get("caption"), str) or not data["caption"].strip():
        raise ValueError("chunk caption missing or not a string")
    chunks = data.get("chunks")
    if not isinstance(chunks, list) or not chunks:
        raise ValueError("chunks must be a non-empty list")
    for chunk in chunks:
        if not isinstance(chunk, dict):
            raise TypeError("each chunk must be an object")
        for key in ("sentence_start", "sentence_end"):
            if not isinstance(chunk.get(key), int) or isinstance(chunk.get(key), bool):
                raise TypeError(f"chunk {key} must be an integer")
        if not isinstance(chunk.get("visual_brief"), str) or not chunk["visual_brief"].strip():
            raise ValueError("each chunk needs a non-empty visual_brief")
    validate_beat_coverage(sentences, chunks)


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
            author=en.author,
            url=en.url,
            source_kind=en.source_kind,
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


def _localize_batches(beats: list[VisualBeat]) -> list[list[VisualBeat]]:
    batches: list[list[VisualBeat]] = []
    current: list[VisualBeat] = []
    chars = 0
    for beat in beats:
        length = len(beat.text)
        if current and (
            len(current) >= MAX_LOCALIZE_BATCH_BEATS
            or chars + length > MAX_LOCALIZE_BATCH_CHARS
        ):
            batches.append(current)
            current = []
            chars = 0
        current.append(beat)
        chars += length
    if current:
        batches.append(current)
    return batches


def chunk_source_entries(
    story: Story,
    entries: list[SourceEntry],
    worker: Worker,
    timeout: float | None = None,
) -> BroadcastDocument:
    """Cut verbatim source entries into unbounded visual chunks.

    Qwen only groups each source's exact sentences into contiguous ranges and
    writes a wordless visual brief per chunk. Python slices the original
    verbatim sentences and binds each chunk to its source author, kind, and URL.
    """
    if not entries:
        raise ValueError(f"story {story.id!r} has no source entries to chunk")
    headline = story.title
    caption = story.title[:60]
    beats: list[VisualBeat] = []
    sentence_offset = 0

    for entry_index, entry in enumerate(entries):
        sentences = list(entry.sentences)
        if not sentences:
            continue
        author_label = entry.author or entry.handle
        for win_start in range(0, len(sentences), MAX_CHUNK_WINDOW_SENTENCES):
            window = sentences[win_start : win_start + MAX_CHUNK_WINDOW_SENTENCES]
            chunk_data = request_json(
                worker,
                {
                    "op": "chunk",
                    "source": {
                        "author": author_label,
                        "title": entry.title,
                        "url": entry.url,
                        "kind": entry.kind,
                        "sentences": window,
                    },
                },
                timeout=timeout,
            )
            if entry_index == 0 and win_start == 0:
                headline = chunk_data["headline"]
                caption = chunk_data["caption"]
            for chunk in chunk_data["chunks"]:
                start = chunk["sentence_start"]
                end = chunk["sentence_end"]
                verbatim = " ".join(window[start : end + 1])
                beats.append(
                    VisualBeat(
                        id=beat_id(story.id, len(beats)),
                        sentence_start=sentence_offset + win_start + start,
                        sentence_end=sentence_offset + win_start + end,
                        text=verbatim,
                        visual_brief=chunk["visual_brief"],
                        author=author_label,
                        url=entry.url,
                        source_kind=entry.kind,
                    )
                )
        sentence_offset += len(sentences)

    if not beats:
        raise ValueError(f"story {story.id!r} produced no verbatim beats")
    return BroadcastDocument(
        story_id=story.id,
        url=story.url,
        headline=headline,
        caption=caption,
        language="en",
        beats=beats,
    )


def localize_document(story, english, worker, language, timeout=None):
    batches = _localize_batches(list(english.beats))
    localized_beats: list[dict] = []
    headline = english.headline
    caption = english.caption
    for index, batch in enumerate(batches):
        data = request_json(
            worker,
            {
                "op": "localize",
                "language": language,
                "headline": english.headline,
                "caption": english.caption,
                "beats": [{"text": beat.text} for beat in batch],
            },
            timeout=timeout,
        )
        if index == 0:
            headline = data["headline"]
            caption = data["caption"]
        if len(data["beats"]) != len(batch):
            raise ValueError(
                f"localization batch {index} returned {len(data['beats'])} beats, "
                f"expected {len(batch)}"
            )
        localized_beats.extend(data["beats"])
    return build_localized_document(
        story,
        english,
        {"headline": headline, "caption": caption, "beats": localized_beats},
        language,
    )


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
