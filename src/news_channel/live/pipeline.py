"""Pipeline: model-text parsing, beat coverage validation, beat-ID derivation,
and the write/localize orchestration used by the CLI."""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from typing import Protocol

from .sources import SourceEntry, split_sentences
from .types import BroadcastDocument, LocalizedBeat, Story, VisualBeat
from .worker import WorkerError

log = logging.getLogger(__name__)

# Keep each Qwen adapt/chunk/localize call well within the 8192-token context
# window while supporting deep multi-source stories and long linked pages.
MAX_CHUNK_WINDOW_SENTENCES = 24
MAX_ADAPT_SOURCE_CHARS = 12_000
MAX_ADAPT_SINGLE_PAGE_CHARS = 8_000
MAX_LOCALIZE_BATCH_BEATS = 8
MAX_LOCALIZE_BATCH_CHARS = 3200
_RAW_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)


@dataclass(frozen=True)
class AdaptResult:
    """Outcome of broadcast adaptation: either a broadcast document or a promo skip."""

    document: BroadcastDocument | None
    skipped: bool = False
    skip_reason: str = ""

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
            elif payload.get("op") == "adapt":
                valid_ids = {
                    str(src.get("id"))
                    for src in (payload.get("sources") or [])
                    if isinstance(src, dict) and src.get("id")
                }
                allow_skip = payload.get("allow_skip", True) and not payload.get("continuation")
                validate_adapt_payload(data, valid_ids, allow_skip=bool(allow_skip))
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


def validate_adapt_payload(
    data: dict,
    valid_entry_ids: set[str],
    *,
    allow_skip: bool = True,
) -> None:
    skip = data.get("skip")
    if not isinstance(skip, bool):
        raise TypeError("adapt skip must be a boolean")
    if skip:
        if not allow_skip:
            raise ValueError("adapt may not skip this story; set skip=false and return beats")
        reason = data.get("skip_reason")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("skipped story needs a non-empty skip_reason")
        return
    if not isinstance(data.get("headline"), str) or not data["headline"].strip():
        raise ValueError("adapt headline missing or not a string")
    if not isinstance(data.get("caption"), str) or not data["caption"].strip():
        raise ValueError("adapt caption missing or not a string")
    beats = data.get("beats")
    if not isinstance(beats, list) or not beats:
        raise ValueError("adapt beats must be a non-empty list when skip is false")
    for beat in beats:
        if not isinstance(beat, dict):
            raise TypeError("each adapted beat must be an object")
        src_id = beat.get("source_entry_id")
        if not isinstance(src_id, str) or src_id not in valid_entry_ids:
            raise ValueError(
                f"beat source_entry_id {src_id!r} must be one of {sorted(valid_entry_ids)}"
            )
        if not isinstance(beat.get("text"), str) or not beat["text"].strip():
            raise ValueError("each adapted beat needs a non-empty text string")
        if not isinstance(beat.get("visual_brief"), str) or not beat["visual_brief"].strip():
            raise ValueError("each adapted beat needs a non-empty visual_brief")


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


def _trim_source_text(text: str, limit: int) -> str:
    cleaned = text.strip()
    if limit <= 0 or len(cleaned) <= limit:
        return cleaned
    kept: list[str] = []
    total = 0
    for paragraph in cleaned.split("\n\n"):
        paragraph = paragraph.strip()
        if not paragraph:
            continue
        if total + len(paragraph) + 2 <= limit:
            kept.append(paragraph)
            total += len(paragraph) + 2
            continue
        rem = limit - total
        partial: list[str] = []
        used = 0
        for sentence in split_sentences(paragraph):
            if used and used + len(sentence) + 1 > rem:
                break
            if not used and len(sentence) > rem and kept:
                break
            partial.append(sentence)
            used += len(sentence) + 1
        if partial:
            kept.append(" ".join(partial))
        break
    return "\n\n".join(kept) or cleaned[:limit].rstrip()


def _adapt_batches(entries: list[SourceEntry]) -> list[list[tuple[str, SourceEntry, str]]]:
    """Group resolved SourceEntries into context-safe batches for Qwen op='adapt'.

    Keeps the primary post, main linked article body, and follow-up `also`
    reactions together in one batch whenever possible so the anchor weaves a
    single coherent BBC-style story arc without repetition.
    """
    multiple = len(entries) > 1
    prepared: list[tuple[str, SourceEntry, str]] = []
    for idx, entry in enumerate(entries):
        raw = entry.text.strip() or " ".join(entry.sentences).strip()
        if not raw:
            continue
        per_entry_cap = (
            MAX_ADAPT_SINGLE_PAGE_CHARS
            if (multiple and entry.kind == "page")
            else MAX_ADAPT_SOURCE_CHARS
        )
        prepared.append((f"S{idx}", entry, _trim_source_text(raw, per_entry_cap)))

    batches: list[list[tuple[str, SourceEntry, str]]] = []
    current: list[tuple[str, SourceEntry, str]] = []
    chars = 0
    for item in prepared:
        item_len = len(item[2])
        if current and chars + item_len > MAX_ADAPT_SOURCE_CHARS:
            batches.append(current)
            current = []
            chars = 0
        current.append(item)
        chars += item_len
    if current:
        batches.append(current)
    return batches


def adapt_source_entries(
    story: Story,
    entries: list[SourceEntry],
    worker: Worker,
    timeout: float | None = None,
    *,
    allow_skip: bool = True,
) -> AdaptResult:
    """Adapt resolved source entries into crisp, spoken BBC-style broadcast beats.

    Returns ``AdaptResult(skipped=True, skip_reason=...)`` when Qwen identifies
    an item as non-news promotional material (and ``allow_skip`` is True).
    Every emitted beat is provenance-bound back to its exact SourceEntry.
    """
    if not entries:
        raise ValueError(f"story {story.id!r} has no source entries to adapt")
    batches = _adapt_batches(entries)
    if not batches:
        raise ValueError(f"story {story.id!r} has no source text to adapt")

    headline = story.title
    caption = story.title[:60]
    beats: list[VisualBeat] = []
    sentence_cursor = 0

    for batch_index, batch in enumerate(batches):
        continuation = batch_index > 0
        entry_by_id = {wire_id: entry for wire_id, entry, _text in batch}
        payload = {
            "op": "adapt",
            "allow_skip": bool(allow_skip and not continuation),
            "continuation": continuation,
            "story": {
                "id": story.id,
                "title": story.title,
                "synopsis": story.synopsis,
                "whyItMatters": story.why_it_matters,
                "url": story.url,
                "pulse": story.pulse,
                "room": story.room,
            },
            "sources": [
                {
                    "id": wire_id,
                    "kind": entry.kind,
                    "author": entry.author or entry.handle,
                    "handle": entry.handle,
                    "title": entry.title,
                    "url": entry.url,
                    "text": text,
                }
                for wire_id, entry, text in batch
            ],
        }
        data = request_json(worker, payload, timeout=timeout)
        if not continuation and data.get("skip"):
            return AdaptResult(
                document=None,
                skipped=True,
                skip_reason=str(data.get("skip_reason") or "promotional").strip(),
            )
        if batch_index == 0:
            headline = str(data["headline"]).strip()
            caption = str(data["caption"]).strip()
        for raw_beat in data["beats"]:
            entry = entry_by_id[raw_beat["source_entry_id"]]
            spoken = _RAW_URL_RE.sub("", str(raw_beat["text"])).strip()
            spoken = re.sub(r"[ \t]+", " ", spoken)
            if not spoken:
                continue
            sent_count = max(1, len(split_sentences(spoken)))
            beats.append(
                VisualBeat(
                    id=beat_id(story.id, len(beats)),
                    sentence_start=sentence_cursor,
                    sentence_end=sentence_cursor + sent_count - 1,
                    text=spoken,
                    visual_brief=str(raw_beat["visual_brief"]).strip(),
                    author=entry.author or entry.handle,
                    url=entry.url,
                    source_kind=entry.kind,
                )
            )
            sentence_cursor += sent_count

    if not beats:
        raise ValueError(f"story {story.id!r} produced no adapted broadcast beats")
    return AdaptResult(
        document=BroadcastDocument(
            story_id=story.id,
            url=story.url,
            headline=headline,
            caption=caption,
            language="en",
            beats=beats,
        ),
        skipped=False,
    )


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


def _localize_batch(
    english: BroadcastDocument,
    batch: list[VisualBeat],
    worker: Worker,
    language: str,
    timeout: float | None,
) -> dict:
    """Localize one batch, halving it when the reply stays malformed.

    A reply cut off at the token limit fails the same way on every retry, so
    smaller requests are the only recovery. A single beat that still fails raises.
    """
    try:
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
        if len(data["beats"]) != len(batch):
            raise ValueError(
                f"localization returned {len(data['beats'])} beats, expected {len(batch)}"
            )
        return data
    except ValueError as err:
        if len(batch) < 2:
            raise
        log.warning(
            "Localization of %s to %s failed for %d beats (%s); splitting the batch",
            english.story_id,
            language,
            len(batch),
            err,
        )
    middle = len(batch) // 2
    first = _localize_batch(english, batch[:middle], worker, language, timeout)
    second = _localize_batch(english, batch[middle:], worker, language, timeout)
    return {**first, "beats": [*first["beats"], *second["beats"]]}


def localize_document(story, english, worker, language, timeout=None):
    localized_beats: list[dict] = []
    headline = english.headline
    caption = english.caption
    for index, batch in enumerate(_localize_batches(list(english.beats))):
        data = _localize_batch(english, batch, worker, language, timeout)
        if index == 0:
            headline = data["headline"]
            caption = data["caption"]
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
