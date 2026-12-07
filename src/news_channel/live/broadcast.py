from __future__ import annotations

import wave
from pathlib import Path

from .presentation import build_timeline
from .types import BroadcastDocument, Story
from .worker import WorkerError


class MediaError(RuntimeError):
    pass


def concatenate_wavs(paths: list[Path], output: Path) -> float:
    if not paths:
        raise MediaError("no WAV files to concatenate")
    frames: list[bytes] = []
    sample_rate = None
    for path in paths:
        try:
            with wave.open(str(path), "rb") as wav_file:
                if wav_file.getsampwidth() != 2 or wav_file.getnchannels() != 1:
                    raise MediaError(f"{path}: expected 16-bit mono PCM")
                if sample_rate is None:
                    sample_rate = wav_file.getframerate()
                elif wav_file.getframerate() != sample_rate:
                    raise MediaError(f"{path}: inconsistent sample rate")
                frames.append(wav_file.readframes(wav_file.getnframes()))
        except (OSError, wave.Error) as err:
            raise MediaError(f"cannot read WAV {path}: {err}") from err
    output.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(output), "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(sample_rate)
        wav_file.writeframes(b"".join(frames))
    return sum(len(part) for part in frames) / 2 / sample_rate


def narrate_beats(
    media_worker,
    document: BroadcastDocument,
    assets_dir: Path,
    timeout: float | None = None,
    language: str = "en",
    release: bool = True,
) -> tuple[list[Path], list[float], Path]:
    if not document.beats:
        raise MediaError("document has no beats to narrate")
    assets_dir.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []
    durations: list[float] = []
    for i, beat in enumerate(document.beats):
        wav_path = assets_dir / f"{document.story_id}-{language}-b{i}.wav"
        response = media_worker.request(
            {
                "op": "speak",
                "text": beat.text,
                "language": language,
                "output": str(wav_path),
            },
            timeout=timeout,
        )
        result = response["result"]
        duration = result.get("durationSeconds")
        if not isinstance(duration, (int, float)) or duration <= 0:
            raise MediaError(f"beat {i}: no usable decoded duration")
        paths.append(Path(result["path"]))
        durations.append(float(duration))
    if release:
        media_worker.request({"op": "release", "family": "speech"}, timeout=timeout)
    combined = assets_dir / f"{document.story_id}-{language}-narration.wav"
    concatenate_wavs(paths, combined)
    return paths, durations, combined


def generate_images(
    media_worker,
    document: BroadcastDocument,
    assets_dir: Path,
    fallback_path: Path,
    timeout: float | None = None,
    release: bool = True,
) -> list[Path]:
    assets_dir.mkdir(parents=True, exist_ok=True)
    if not fallback_path.is_file():
        raise MediaError(f"fallback still does not exist: {fallback_path}")
    images: list[Path] = []
    for i, beat in enumerate(document.beats):
        output = assets_dir / f"{beat.id}.png"
        prompt = f"{beat.visual_brief}\nEditorial illustration, no lettering, no watermark."
        try:
            response = media_worker.request(
                {
                    "op": "plate",
                    "prompt": prompt,
                    "output": str(output),
                    "width": 768,
                    "height": 768,
                    "steps": 20,
                    "seed": 42 + i,
                },
                timeout=timeout,
            )
            path = Path(response["result"]["path"])
            if not path.is_file() or path.stat().st_size == 0:
                raise MediaError("image worker returned an empty or missing file")
            images.append(path)
        except (WorkerError, MediaError):
            images.append(fallback_path)
    if release:
        media_worker.request({"op": "release", "family": "image"}, timeout=timeout)
    return images


def build_preview_bundle(
    document: BroadcastDocument,
    durations: list[float],
    image_paths: list[Path],
    narration_path: Path,
    room: str = "",
) -> dict:
    if len(image_paths) != len(durations):
        raise ValueError("every beat needs an image path")
    image_urls = [f"media/{path.name}" for path in image_paths]
    audio_url = f"media/{narration_path.name}"
    timeline = build_timeline(
        document.to_dict(),
        durations=durations,
        images=image_urls,
        room=room,
        audios=[audio_url] * len(durations),
    )
    timeline["url"] = document.url
    media = {audio_url: str(narration_path)}
    media.update({url: str(path) for url, path in zip(image_urls, image_paths)})
    return {
        "timeline": timeline,
        "story": {
            "story_id": document.story_id,
            "title": document.headline,
            "caption": document.caption,
            "room": room,
            "language": document.language,
            "url": document.url,
        },
        "media": media,
    }


def combine_story_bundles(story_bundles: list[dict], narration_path: Path) -> dict:
    if not story_bundles:
        raise ValueError("a channel needs at least one story")
    audio_url = f"media/{narration_path.name}"
    beats = []
    stories = []
    media = {audio_url: str(narration_path)}
    cursor = 0.0
    for bundle in story_bundles:
        source = bundle["timeline"]
        story = {
            "story_id": source["story_id"],
            "headline": source["headline"],
            "caption": source["caption"],
            "room": source.get("room", ""),
            "url": source.get("url", ""),
            "start": cursor,
            "end": cursor + source["duration"],
        }
        stories.append(story)
        for beat in source["beats"]:
            beats.append(
                {
                    **beat,
                    "start": cursor + beat["start"],
                    "end": cursor + beat["end"],
                    "audio": audio_url,
                    "story": story,
                }
            )
        for url, path in bundle["media"].items():
            if url != source["beats"][0]["audio"]:
                media[url] = path
        cursor += source["duration"]
    first = stories[0]
    return {
        "timeline": {
            "story_id": first["story_id"],
            "language": story_bundles[0]["timeline"].get("language", "en"),
            "headline": first["headline"],
            "caption": first["caption"],
            "room": first["room"],
            "url": first["url"],
            "duration": cursor,
            "stories": stories,
            "beats": beats,
        },
        "story": {
            "story_id": first["story_id"],
            "title": first["headline"],
            "caption": first["caption"],
            "room": first["room"],
            "language": story_bundles[0]["timeline"].get("language", "en"),
            "url": first["url"],
        },
        "media": media,
    }


def build_multilingual_story(
    media_worker,
    documents: dict[str, BroadcastDocument],
    story: Story,
    assets_dir: Path,
    fallback_path: Path,
    timeout: float | None = None,
) -> dict[str, dict]:
    narrated = {}
    for language, document in documents.items():
        paths, durations, _combined = narrate_beats(
            media_worker,
            document,
            assets_dir,
            timeout=timeout,
            language=language,
            release=False,
        )
        narrated[language] = (paths, durations)
    media_worker.request({"op": "release", "family": "speech"}, timeout=timeout)

    narration_paths = {}
    for language, (paths, _durations) in narrated.items():
        narration = assets_dir / f"{story.id}-{language}-shared.wav"
        concatenate_wavs(paths, narration)
        narration_paths[language] = narration

    images = generate_images(
        media_worker,
        documents["en"],
        assets_dir,
        fallback_path,
        timeout=timeout,
        release=True,
    )
    return {
        language: build_preview_bundle(
            document,
            durations=narrated[language][1],
            image_paths=images,
            narration_path=narration_paths[language],
            room=story.room,
        )
        for language, document in documents.items()
    }
