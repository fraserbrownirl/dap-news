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
from .pipeline import adapt_source_entries, chunk_source_entries, localize_document
from .sources import SourceEntry, resolve_story_sources
from .types import BroadcastDocument, Story, document_from_dict
from .worker import QvacWorker

log = logging.getLogger(__name__)


def _write_json(path: Path, data: dict) -> None:
    partial = path.with_name(path.name + ".part")
    partial.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    partial.replace(path)


def _load_text(
    path: Path,
    languages: list[str],
    *,
    expected_mode: str | None = None,
) -> tuple[dict[str, BroadcastDocument], str | None]:
    """Documents (or a recorded promo skip) checkpointed by an earlier run."""
    if not path.is_file():
        return {}, None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        saved_mode = raw.get("mode")
        if expected_mode == "adapt" and saved_mode != "adapt":
            return {}, None
        if expected_mode is not None and saved_mode is not None and saved_mode != expected_mode:
            return {}, None
        if raw.get("skipped") is True:
            return {}, str(raw.get("skip_reason") or "promotional")
        saved = raw["languages"]
        return (
            {lang: document_from_dict(saved[lang]) for lang in languages if lang in saved},
            None,
        )
    except (OSError, ValueError, KeyError, TypeError):
        return {}, None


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
    mode: str = "summary",
    allow_skip: bool = True,
    force_rebuild: bool = False,
    source_resolver=None,
    fetch_remote: bool = True,
    follow_links: bool = True,
    prior_urls: list[str] | tuple[str, ...] = (),
) -> tuple[dict[str, BroadcastDocument] | None, str | None]:
    """Produce English + localized documents for one story, checkpointed on disk.

    Modes:
    - ``adapt``: resolve primary post, linked page, and `also` posts, then adapt
      them into crisp BBC-style spoken broadcast beats via ``op="adapt"`` (may
      return ``(None, reason)`` for non-news promotional items when ``allow_skip``
      is True).
    - ``verbatim``: resolve sources and group exact source sentences into visual
      chunks via ``op="chunk"``.
    - ``summary``: legacy 1-2 beat synopsis rewrite via ``op="write"``.
    """
    path = assets_dir / f"{story.id}-text.json"
    if force_rebuild:
        documents, skipped_reason = {}, None
    else:
        documents, skipped_reason = _load_text(path, languages, expected_mode=mode)
    if skipped_reason is not None and allow_skip:
        return None, skipped_reason

    if "en" not in documents:
        if mode in ("adapt", "verbatim"):
            entries = _resolve_and_checkpoint_sources(
                story,
                assets_dir,
                source_resolver=source_resolver,
                fetch_remote=fetch_remote,
                follow_links=follow_links,
                prior_urls=prior_urls,
            )
            if mode == "adapt":
                result = adapt_source_entries(
                    story,
                    entries,
                    text_worker,
                    timeout,
                    allow_skip=allow_skip,
                )
                if result.skipped or result.document is None:
                    reason = result.skip_reason or "promotional"
                    _write_json(
                        path,
                        {"mode": mode, "skipped": True, "skip_reason": reason},
                    )
                    return None, reason
                documents = {"en": result.document}
            else:
                documents = {"en": chunk_source_entries(story, entries, text_worker, timeout)}
        else:
            documents = {"en": write_english(story, text_worker, timeout)}
    for language in languages[1:]:
        if language not in documents:
            documents[language] = localize_document(
                story, documents["en"], text_worker, language, timeout
            )
    _write_json(
        path,
        {
            "mode": mode,
            "skipped": False,
            "languages": {lang: doc.to_dict() for lang, doc in documents.items()},
        },
    )
    return documents, None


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
    broadcast_mode: str | None = None,
    source_resolver=None,
    fetch_remote: bool = True,
    follow_links: bool = True,
    prior_sources: dict[str, list[str]] | None = None,
    animate_beats_limit: int = 0,
    animate_every: int = 1,
    speech_workers: int = 1,
    speech_threads: int = 4,
    text_workers: int = 1,
    overlap_speech: bool = False,
    anchor_desk: bool = False,
) -> dict:
    """Produce one multilingual channel from complete stories.

    Text runs first with only the language model loaded. Narration then runs
    one language at a time (or in parallel across CPU workers) across every
    story, and images/video follow, so each model loads once per edition and
    only one model family is resident.
    """
    if languages[0] != "en":
        raise ValueError("English must be the first language")
    mode = broadcast_mode if broadcast_mode is not None else ("verbatim" if verbatim else "summary")
    if mode not in ("adapt", "verbatim", "summary"):
        raise ValueError(f"unsupported broadcast_mode: {mode!r}")
    assets_dir = Path(assets_dir)
    assets_dir.mkdir(parents=True, exist_ok=True)
    timings: dict[str, float | int | str] = {
        "broadcast_mode": mode,
        "stories_input": len(stories),
        "stories": len(stories),
    }
    started = clock = time.monotonic()

    def lap(name: str) -> None:
        nonlocal clock
        now = time.monotonic()
        timings[name] = round(now - clock, 1)
        clock = now

    if mode in ("adapt", "verbatim") and fetch_remote and len(stories) > 1:
        def _prefetch_one(story: Story) -> None:
            text_path = assets_dir / f"{story.id}-text.json"
            existing, skipped = _load_text(text_path, languages, expected_mode=mode)
            if skipped is not None or "en" in existing:
                return
            try:
                _resolve_and_checkpoint_sources(
                    story,
                    assets_dir,
                    source_resolver=source_resolver,
                    fetch_remote=fetch_remote,
                    follow_links=follow_links,
                    prior_urls=(prior_sources or {}).get(story.id, ()),
                )
            except (OSError, ValueError, RuntimeError) as exc:
                log.warning("Source prefetch failed for %s (%s); will retry inline", story.id, exc)

        with ThreadPoolExecutor(max_workers=min(8, len(stories))) as prefetch_pool:
            list(prefetch_pool.map(_prefetch_one, stories))
        lap("source_prefetch_seconds")

    active_stories: list[Story] = []
    story_documents: list[dict[str, BroadcastDocument]] = []
    skipped_stories: list[dict[str, str]] = []
    use_parallel_localize = (
        text_worker is None and max(1, int(text_workers)) > 1 and len(languages) > 1
    )
    en_only_languages = ["en"] if use_parallel_localize else languages
    primary_text_worker = text_worker or QvacWorker(worker_path=worker_path, timeout=timeout or 600.0)
    try:
        primary_text_worker.start()
        for story in stories:
            documents, skip_reason = _write_text(
                story,
                en_only_languages,
                primary_text_worker,
                assets_dir,
                timeout,
                mode=mode,
                allow_skip=(mode == "adapt"),
                source_resolver=source_resolver,
                fetch_remote=fetch_remote,
                follow_links=follow_links,
                prior_urls=(prior_sources or {}).get(story.id, ()),
            )
            if documents is None:
                log.info(
                    "Skipping non-news story %s (%s): %s",
                    story.id,
                    story.title,
                    skip_reason,
                )
                skipped_stories.append(
                    {
                        "id": story.id,
                        "title": story.title,
                        "url": story.url,
                        "reason": skip_reason or "promotional",
                    }
                )
                continue
            active_stories.append(story)
            story_documents.append(documents)

        # Safety floor: never let promo filtering turn an edition completely empty.
        if not active_stories and stories:
            fallback_story = stories[0]
            log.warning(
                "All %d stories were skipped as promotional; keeping top story %s as safety floor",
                len(stories),
                fallback_story.id,
            )
            documents, _reason = _write_text(
                fallback_story,
                en_only_languages,
                primary_text_worker,
                assets_dir,
                timeout,
                mode=mode,
                allow_skip=False,
                force_rebuild=True,
                source_resolver=source_resolver,
                fetch_remote=fetch_remote,
                follow_links=follow_links,
                prior_urls=(prior_sources or {}).get(fallback_story.id, ()),
            )
            if documents is None:
                raise ValueError(f"fallback story {fallback_story.id!r} produced no documents")
            active_stories.append(fallback_story)
            story_documents.append(documents)
            skipped_stories = [s for s in skipped_stories if s["id"] != fallback_story.id]

        if use_parallel_localize and active_stories:
            extra_count = min(max(1, int(text_workers)), len(languages) - 1) - 1
            extra_workers = [
                QvacWorker(worker_path=worker_path, timeout=timeout or 600.0)
                for _ in range(extra_count)
            ]
            try:
                for w in extra_workers:
                    w.start()
                worker_pool = [primary_text_worker, *extra_workers]
                # Preload any already-checkpointed target languages per story.
                for story, docs in zip(active_stories, story_documents):
                    loaded, _ = _load_text(
                        assets_dir / f"{story.id}-text.json", languages, expected_mode=mode
                    )
                    for lang, doc in loaded.items():
                        if lang not in docs:
                            docs[lang] = doc

                # Partition target languages round-robin across LLM workers.
                target_langs = list(languages[1:])
                shards: list[list[str]] = [[] for _ in worker_pool]
                for idx, lang in enumerate(target_langs):
                    shards[idx % len(worker_pool)].append(lang)

                def _localize_shard(pair: tuple[object, list[str]]) -> list[tuple[int, str, BroadcastDocument]]:
                    w, shard_langs = pair
                    produced: list[tuple[int, str, BroadcastDocument]] = []
                    for lang in shard_langs:
                        for s_idx, (story, docs) in enumerate(zip(active_stories, story_documents)):
                            if lang in docs:
                                continue
                            doc = localize_document(story, docs["en"], w, lang, timeout)
                            produced.append((s_idx, lang, doc))
                    return produced

                with ThreadPoolExecutor(max_workers=len(worker_pool)) as loc_pool:
                    for shard_results in loc_pool.map(_localize_shard, zip(worker_pool, shards)):
                        for s_idx, lang, doc in shard_results:
                            story_documents[s_idx][lang] = doc

                for story, docs in zip(active_stories, story_documents):
                    _write_json(
                        assets_dir / f"{story.id}-text.json",
                        {
                            "mode": mode,
                            "skipped": False,
                            "languages": {lang: doc.to_dict() for lang, doc in docs.items()},
                        },
                    )
            finally:
                for w in extra_workers:
                    w.close()
    finally:
        primary_text_worker.close()
    timings["stories"] = len(active_stories)
    timings["stories_skipped"] = len(skipped_stories)
    lap("text_seconds")

    narrated: dict[str, list[tuple[list[Path], list[float]]]] = {}

    def _narrate_language(lang: str) -> tuple[str, list[tuple[list[Path], list[float]]], float]:
        t_lang = time.monotonic()
        worker_env: dict[str, str] | None = None
        if speech_workers > 1 and speech_threads > 0:
            t_str = str(max(1, int(speech_threads)))
            worker_env = {
                "OMP_NUM_THREADS": t_str,
                "OPENBLAS_NUM_THREADS": t_str,
                "MKL_NUM_THREADS": t_str,
                "NUMEXPR_NUM_THREADS": t_str,
                "VECLIB_MAXIMUM_THREADS": t_str,
                "ORT_INTRA_OP_NUM_THREADS": t_str,
                "ORT_INTER_OP_NUM_THREADS": "1",
            }
        worker = QvacMediaWorker(
            worker_path=media_worker_path,
            timeout=timeout or 600.0,
            env=worker_env,
        )
        try:
            worker.start()
            result = [
                narrate_beats(worker, documents[lang], assets_dir, timeout, lang)
                for documents in story_documents
            ]
        finally:
            worker.close()
        return lang, result, round(time.monotonic() - t_lang, 1)

    run_parallel_speech = media_worker is None and (
        (speech_workers > 1 or overlap_speech) and len(languages) > 1
    )
    speech_pool: ThreadPoolExecutor | None = None
    speech_futures = []
    speech_started = time.monotonic()
    if run_parallel_speech and overlap_speech:
        # On dedicated GPU hosts with separate CPU RAM, run CPU Supertonic 3
        # concurrently while FLUX images + ABot-World video run on the GPU.
        speech_pool = ThreadPoolExecutor(max_workers=min(max(1, speech_workers), len(languages)))
        speech_futures = [speech_pool.submit(_narrate_language, lang) for lang in languages]
    elif run_parallel_speech:
        with ThreadPoolExecutor(max_workers=min(speech_workers, len(languages))) as pool:
            for lang, result, elapsed in pool.map(_narrate_language, languages):
                narrated[lang] = result
                timings[f"speech_{lang}_seconds"] = elapsed
        lap("speech_wall_seconds")

    media = media_worker or QvacMediaWorker(worker_path=media_worker_path, timeout=timeout or 600.0)
    try:
        try:
            media.start()
            if not narrated and not speech_futures:
                for language in languages:
                    narrated[language] = [
                        narrate_beats(media, documents[language], assets_dir, timeout, language)
                        for documents in story_documents
                    ]
                    lap(f"speech_{language}_seconds")
                media.request({"op": "release", "family": "speech"}, timeout=timeout)
            images = []
            for story_index, (story, documents) in enumerate(zip(active_stories, story_documents)):
                fallback = Path("assets/rooms") / f"{story.room or 'desk'}.jpg"
                opening_room = (story.room or "desk") if (anchor_desk and story_index == 0) else None
                images.append(
                    generate_images(
                        media,
                        documents["en"],
                        assets_dir,
                        fallback,
                        timeout,
                        opening_anchor_room=opening_room,
                    )
                )
            media.request({"op": "release", "family": "image"}, timeout=timeout)
            lap("image_seconds")
            videos: list[list[Path | None]] = [[None] * len(paths) for paths in images]
            if animate_beats_limit != 0:
                remaining: int | None = None if animate_beats_limit < 0 else animate_beats_limit
                videos = []
                for story_index, (story, documents, story_images) in enumerate(
                    zip(active_stories, story_documents, images)
                ):
                    opening_room = (
                        (story.room or "desk") if (anchor_desk and story_index == 0) else None
                    )
                    story_videos = animate_beats(
                        media,
                        documents["en"],
                        story_images,
                        assets_dir,
                        budget=remaining,
                        every=max(1, int(animate_every)),
                        timeout=timeout,
                        opening_anchor_room=opening_room,
                    )
                    if remaining is not None:
                        remaining -= sum(1 for clip in story_videos if clip is not None)
                    videos.append(story_videos)
                media.request({"op": "release", "family": "video"}, timeout=timeout)
                lap("video_seconds")
        finally:
            media.close()
        if speech_futures:
            for future in speech_futures:
                lang, result, elapsed = future.result()
                narrated[lang] = result
                timings[f"speech_{lang}_seconds"] = elapsed
            timings["speech_wall_seconds"] = round(time.monotonic() - speech_started, 1)
            lap("speech_overlap_tail_seconds")
    finally:
        if speech_pool is not None:
            speech_pool.shutdown(wait=True)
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

    def _encode_language(language: str) -> tuple[str, dict]:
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
                active_stories, story_documents, narrated[language], images, videos
            )
        ]
        return language, combine_story_bundles(story_bundles, audio_path)

    channel_bundles = {}
    if len(languages) > 1:
        with ThreadPoolExecutor(max_workers=min(8, len(languages))) as enc_pool:
            for language, assembled in enc_pool.map(_encode_language, languages):
                channel_bundles[language] = assembled
    else:
        for language in languages:
            lang_key, assembled = _encode_language(language)
            channel_bundles[lang_key] = assembled
    bundle = channel_bundles["en"]
    bundle["channels"] = {
        language: channel["timeline"] for language, channel in channel_bundles.items()
    }
    for channel in channel_bundles.values():
        bundle["media"].update(channel["media"])
    bundle["artifact_path"] = str(assets_dir)
    if skipped_stories:
        bundle["skipped_stories"] = skipped_stories
        _write_json(assets_dir / "skipped-stories.json", {"skipped": skipped_stories})
        source_notes_path = assets_dir / "source-notes.json"
        if source_notes_path.is_file():
            try:
                notes = json.loads(source_notes_path.read_text(encoding="utf-8"))
                if isinstance(notes, dict):
                    notes["skippedStories"] = skipped_stories
                    _write_json(source_notes_path, notes)
            except (OSError, ValueError):
                pass
    _write_json(assets_dir / "timeline.json", bundle["timeline"])
    _write_json(assets_dir / "channel.json", {"default": "en", "channels": bundle["channels"]})
    lap("assemble_seconds")
    timings["total_seconds"] = round(time.monotonic() - started, 1)
    _write_json(assets_dir / "timings.json", timings)
    log.info("Edition produced: %s", json.dumps(timings))
    return bundle
