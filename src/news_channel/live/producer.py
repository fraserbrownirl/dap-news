from __future__ import annotations

import json
from pathlib import Path

from .broadcast import (
    build_multilingual_story,
    combine_story_bundles,
    concatenate_wavs,
)
from .cli import write_english
from .media_worker import QvacMediaWorker
from .pipeline import localize_document
from .types import Story
from .worker import QvacWorker


def produce_stories(
    stories: list[Story],
    assets_dir: str | Path,
    languages: list[str],
    *,
    worker_path: str | None = None,
    media_worker_path: str | None = None,
    timeout: float | None = None,
) -> dict:
    if languages[0] != "en":
        raise ValueError("English must be the first language")
    assets_dir = Path(assets_dir)
    assets_dir.mkdir(parents=True, exist_ok=True)
    story_documents = []
    text_worker = QvacWorker(worker_path=worker_path, timeout=timeout or 600.0)
    try:
        text_worker.start()
        for story in stories:
            english = write_english(story, text_worker, timeout)
            documents = {"en": english}
            for language in languages[1:]:
                documents[language] = localize_document(
                    story, english, text_worker, language, timeout
                )
            story_documents.append(documents)
    finally:
        text_worker.close()

    localized_stories = {language: [] for language in languages}
    media = QvacMediaWorker(worker_path=media_worker_path, timeout=timeout or 600.0)
    try:
        media.start()
        for story, documents in zip(stories, story_documents):
            fallback = Path("assets/rooms") / f"{story.room or 'desk'}.jpg"
            bundles = build_multilingual_story(
                media,
                documents,
                story,
                assets_dir,
                fallback,
                timeout=timeout,
            )
            for language, story_bundle in bundles.items():
                localized_stories[language].append(story_bundle)
    finally:
        media.close()

    channel_bundles = {}
    for language, bundles in localized_stories.items():
        story_narrations = [
            Path(bundle["media"][bundle["timeline"]["beats"][0]["audio"]]) for bundle in bundles
        ]
        narration_path = assets_dir / f"channel-{language}-narration.wav"
        concatenate_wavs(story_narrations, narration_path)
        channel_bundles[language] = combine_story_bundles(bundles, narration_path)
    bundle = channel_bundles["en"]
    bundle["channels"] = {
        language: channel["timeline"] for language, channel in channel_bundles.items()
    }
    for channel in channel_bundles.values():
        bundle["media"].update(channel["media"])
    bundle["artifact_path"] = str(assets_dir)
    (assets_dir / "timeline.json").write_text(
        json.dumps(bundle["timeline"], ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    (assets_dir / "channel.json").write_text(
        json.dumps(
            {"default": "en", "channels": bundle["channels"]},
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return bundle
