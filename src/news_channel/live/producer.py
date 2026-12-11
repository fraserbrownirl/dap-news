from __future__ import annotations

import json
import logging
import shutil
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .broadcast import (
    animate_beats,
    build_preview_bundle,
    combine_story_bundles,
    concatenate_wavs,
    encode_aac,
    generate_images,
    narrate_beats,
)
from .cli import write_english
from .media_worker import QvacMediaWorker
from .pipeline import chunk_source_entries, localize_document
from .sources import SourceEntry, resolve_story_sources
from .types import BroadcastDocument, Story, document_from_dict
from .worker import QvacWorker

log = logging.getLogger(__name__)


def _write_json(path: Path, data: dict) -> None:
    partial = path.with_name(path.name + ".part")
    partial.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    partial.replace(path)


def _load_text(path: Path, languages: list[str]) -> dict[str, BroadcastDocument]:
    """Documents checkpointed by an earlier, interrupted run of this edition."""
    if not path.is_file():
        return {}
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))["languages"]
        return {lang: document_from_dict(saved[lang]) for lang in languages if lang in saved}
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def _load_sources(path: Path) -> list[SourceEntry]:
    if not path.is_file():
        return []
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))["entries"]
        return [SourceEntry.from_dict(item) for item in saved]
    except (OSError, ValueError, KeyError, TypeError):
        return []


def _resolve_and_checkpoint_sources(
    story: Story,
    assets_dir: Path,
    *,
    source_resolver=None,
    fetch_remote: bool = True,
    follow_links: bool = True,
    prior_urls: list[str] | tuple[str, ...] = (),
) -> list[SourceEntry]:
    path = assets_dir / f"{story.id}-sources.json"
    entries = _load_sources(path)
    if entries:
        return entries
    if source_resolver is not None:
        entries = list(source_resolver(story))
    else:
        entries = resolve_story_sources(
            story,
            fetch_remote=fetch_remote,
            follow_links=follow_links,
            prior_urls=prior_urls,
        )
    _write_json(path, {"entries": [entry.to_dict() for entry in entries]})
    return entries


def _write_text(
    story: Story,
    languages: list[str],
    text_worker,
    assets_dir: Path,
    timeout,
    *,
    verbatim: bool = False,
    source_resolver=None,
    fetch_remote: bool = True,
    follow_links: bool = True,
    prior_urls: list[str] | tuple[str, ...] = (),
) -> dict[str, BroadcastDocument]:
    """Produce English + localized documents for one story, checkpointed on disk.

    In verbatim mode (source-first), resolves the story's primary post, linked
    pages, and `also` posts in order, then asks Qwen only to group the verbatim
    sentences into visual chunks + wordless visual briefs and translate the full
    text. Media files are named after the text they speak or draw, so reusing
    the checkpoint keeps every cached narration and image valid.
    """
    path = assets_dir / f"{story.id}-text.json"
    documents = _load_text(path, languages)
    if "en" not in documents:
        if verbatim:
            entries = _resolve_and_checkpoint_sources(
                story,
                assets_dir,
                source_resolver=source_resolver,
                fetch_remote=fetch_remote,
                follow_links=follow_links,
                prior_urls=prior_urls,
            )
            documents = {"en": chunk_source_entries(story, entries, text_worker, timeout)}
        else:
            documents = {"en": write_english(story, text_worker, timeout)}
    for language in languages[1:]:
        if language not in documents:
            documents[language] = localize_document(
                story, documents["en"], text_worker, language, timeout
            )
    _write_json(path, {"languages": {lang: doc.to_dict() for lang, doc in documents.items()}})
    return documents


def produce_stories(
    stories: list[Story],
    assets_dir: str | Path,
    languages: list[str],
    *,
    worker_path: str | None = None,
    media_worker_path: str | None = None,
    timeout: float | None = None,
    text_worker=None,
    media_worker=None,
    verbatim: bool = False,
    source_resolver=None,
    fetch_remote: bool = True,
    follow_links: bool = True,
    prior_sources: dict[str, list[str]] | None = None,
    animate_beats_limit: int = 0,
    speech_workers: int = 1,
) -> dict:
    """Produce one multilingual channel from complete stories.

    Text runs first with only the language model loaded. Narration then runs
    one language at a time across every story, and images follow, so each
    model loads once per edition and only one model family is resident.
    """
    if languages[0] != "en":
        raise ValueError("English must be the first language")
    assets_dir = Path(assets_dir)
    assets_dir.mkdir(parents=True, exist_ok=True)
    timings: dict[str, float | int] = {"stories": len(stories)}
    started = clock = time.monotonic()

    def lap(name: str) -> None:
        nonlocal clock
        now = time.monotonic()
        timings[name] = round(now - clock, 1)
        clock = now

    text_worker = text_worker or QvacWorker(worker_path=worker_path, timeout=timeout or 600.0)
    try:
        text_worker.start()
        story_documents = [
            _write_text(
                story,
                languages,
                text_worker,
                assets_dir,
                timeout,
                verbatim=verbatim,
                source_resolver=source_resolver,
                fetch_remote=fetch_remote,
                follow_links=follow_links,
                prior_urls=(prior_sources or {}).get(story.id, ()),
            )
            for story in stories
        ]
    finally:
        text_worker.close()
    lap("text_seconds")

    narrated: dict[str, list[tuple[list[Path], list[float]]]] = {}
    if media_worker is None and speech_workers > 1 and len(languages) > 1:
        # Supertonic 3 runs on CPU (~120 MB); narrate multiple languages in parallel
        # and close all speech workers before loading GPU image/video models.
        def _narrate_language(lang: str) -> tuple[str, list[tuple[list[Path], list[float]]], float]:
            t_lang = time.monotonic()
            worker = QvacMediaWorker(worker_path=media_worker_path, timeout=timeout or 600.0)
            try:
                worker.start()
                result = [
                    narrate_beats(worker, documents[lang], assets_dir, timeout, lang)
                    for documents in story_documents
                ]
            finally:
                worker.close()
            return lang, result, round(time.monotonic() - t_lang, 1)

        with ThreadPoolExecutor(max_workers=min(speech_workers, len(languages))) as pool:
            for lang, result, elapsed in pool.map(_narrate_language, languages):
                narrated[lang] = result
                timings[f"speech_{lang}_seconds"] = elapsed
        lap("speech_wall_seconds")

    media = media_worker or QvacMediaWorker(worker_path=media_worker_path, timeout=timeout or 600.0)
    try:
        media.start()
        if not narrated:
            for language in languages:
                narrated[language] = [
                    narrate_beats(media, documents[language], assets_dir, timeout, language)
                    for documents in story_documents
                ]
                lap(f"speech_{language}_seconds")
            media.request({"op": "release", "family": "speech"}, timeout=timeout)
        images = []
        for story, documents in zip(stories, story_documents):
            fallback = Path("assets/rooms") / f"{story.room or 'desk'}.jpg"
            images.append(generate_images(media, documents["en"], assets_dir, fallback, timeout))
        media.request({"op": "release", "family": "image"}, timeout=timeout)
        lap("image_seconds")
        videos: list[list[Path | None]] = [[None] * len(paths) for paths in images]
        if animate_beats_limit != 0:
            remaining: int | None = None if animate_beats_limit < 0 else animate_beats_limit
            videos = []
            for documents, story_images in zip(story_documents, images):
                story_videos = animate_beats(
                    media,
                    documents["en"],
                    story_images,
                    assets_dir,
                    budget=remaining,
                    timeout=timeout,
                )
                if remaining is not None:
                    remaining -= sum(1 for clip in story_videos if clip is not None)
                videos.append(story_videos)
            media.request({"op": "release", "family": "video"}, timeout=timeout)
            lap("video_seconds")
    finally:
        media.close()
    timings["images"] = sum(len(paths) for paths in images)
    timings["image_fallbacks"] = sum(
        1 for paths in images for path in paths if path.parent != assets_dir
    )
    if animate_beats_limit != 0:
        timings["videos"] = sum(1 for paths in videos for clip in paths if clip is not None)

    # Copy any room still fallback into assets_dir so the edition directory is
    # self-contained if load_bundle() reloads it after a restart.
    localized_images: list[list[Path]] = []
    for story_images in images:
        resolved: list[Path] = []
        for path in story_images:
            if path.parent != assets_dir:
                local_copy = assets_dir / path.name
                if not local_copy.is_file():
                    partial = local_copy.with_name(local_copy.name + ".part")
                    shutil.copyfile(path, partial)
                    partial.replace(local_copy)
                resolved.append(local_copy)
            else:
                resolved.append(path)
        localized_images.append(resolved)
    images = localized_images

    channel_bundles = {}
    for language in languages:
        narration_path = assets_dir / f"channel-{language}-narration.wav"
        concatenate_wavs(
            [path for paths, _durations in narrated[language] for path in paths], narration_path
        )
        audio_path = encode_aac(narration_path, narration_path.with_suffix(".m4a"))
        if audio_path != narration_path:
            narration_path.unlink()
        story_bundles = [
            build_preview_bundle(
                documents[language],
                durations,
                story_images,
                audio_path,
                story.room,
                video_paths=story_videos,
            )
            for story, documents, (_paths, durations), story_images, story_videos in zip(
                stories, story_documents, narrated[language], images, videos
            )
        ]
        channel_bundles[language] = combine_story_bundles(story_bundles, audio_path)
    bundle = channel_bundles["en"]
    bundle["channels"] = {
        language: channel["timeline"] for language, channel in channel_bundles.items()
    }
    for channel in channel_bundles.values():
        bundle["media"].update(channel["media"])
    bundle["artifact_path"] = str(assets_dir)
    _write_json(assets_dir / "timeline.json", bundle["timeline"])
    _write_json(assets_dir / "channel.json", {"default": "en", "channels": bundle["channels"]})
    lap("assemble_seconds")
    timings["total_seconds"] = round(time.monotonic() - started, 1)
    _write_json(assets_dir / "timings.json", timings)
    log.info("Edition produced: %s", json.dumps(timings))
    return bundle
