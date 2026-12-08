from __future__ import annotations

import hashlib
import logging
import shutil
import subprocess
import wave
from pathlib import Path

from .presentation import build_timeline
from .types import BroadcastDocument
from .worker import WorkerError

# Narration carries nothing audible above 12 kHz, so 24 kHz halves the WAVs.
SPEECH_SAMPLE_RATE = 24000
# FLUX.2 [klein] 4B is step-distilled; its model card samples in 4 steps.
IMAGE_STEPS = 4
IMAGE_SIZE = 768
# Viewers download WebP: ~10x smaller than raw 768x768 PNGs with sharp editorial detail.
IMAGE_QUALITY = 82
# Viewers download AAC: about a tenth of the WAV's size with no audible loss for speech.
AAC_BITRATE = "64k"
# The model renders readable lettering poorly, so ask for a wordless scene.
IMAGE_STYLE = (
    "Single-scene editorial illustration. No headline, caption, title, label, sign or logo text."
)

log = logging.getLogger(__name__)


class MediaError(RuntimeError):
    pass


def content_key(*parts: object) -> str:
    """Short digest naming an artifact after the content that produced it.

    Media file names include this key, so an existing file is a valid cached
    result for exactly that content and an interrupted edition can resume.
    """
    digest = hashlib.sha256("\x1f".join(str(part) for part in parts).encode("utf-8"))
    return digest.hexdigest()[:12]


def image_prompt(visual_brief: str) -> str:
    return f"{visual_brief}\n{IMAGE_STYLE}"


def image_seed(beat_id: str) -> int:
    """A stable per-beat seed, so different stories do not share a composition."""
    return int.from_bytes(hashlib.sha256(beat_id.encode("utf-8")).digest()[:4], "big") & 0x7FFFFFFF


def wav_duration(path: Path) -> float:
    """Duration from the decoded sample count of a 16-bit mono PCM WAV."""
    try:
        with wave.open(str(path), "rb") as wav_file:
            if wav_file.getsampwidth() != 2 or wav_file.getnchannels() != 1:
                raise MediaError(f"{path}: expected 16-bit mono PCM")
            frames, rate = wav_file.getnframes(), wav_file.getframerate()
    except (OSError, EOFError, wave.Error) as err:
        raise MediaError(f"cannot read WAV {path}: {err}") from err
    if frames <= 0 or rate <= 0:
        raise MediaError(f"{path}: no decoded samples")
    return frames / rate


def encode_aac(wav: Path, output: Path) -> Path:
    """Write an AAC copy of a channel WAV and return the file viewers should get.

    The WAV remains the timing source. The MP4 edit list trims the encoder's
    start delay, so the AAC decodes to the WAV's exact duration. If ffmpeg is
    missing or fails, the WAV itself is returned and published.
    """
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        log.warning("ffmpeg not found; publishing WAV narration")
        return wav
    partial = output.with_name(output.name + ".part")
    command = [ffmpeg, "-nostdin", "-loglevel", "error", "-y", "-i", str(wav)]
    command += ["-c:a", "aac", "-b:a", AAC_BITRATE, "-movflags", "+faststart"]
    command += ["-f", "mp4", str(partial)]
    try:
        subprocess.run(command, check=True, capture_output=True, timeout=600)
        partial.replace(output)
    except (OSError, subprocess.SubprocessError) as err:
        partial.unlink(missing_ok=True)
        log.warning("AAC encoding failed for %s; publishing WAV: %s", wav, err)
        return wav
    return output


def encode_webp(image: Path, output: Path) -> Path:
    """Write a WebP copy of a beat PNG and return the file viewers should get.

    If ffmpeg or libwebp is missing or encoding fails, the original PNG is
    returned and published unchanged.
    """
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        log.warning("ffmpeg not found; publishing PNG image")
        return image
    partial = output.with_name(output.name + ".part")
    command = [ffmpeg, "-nostdin", "-loglevel", "error", "-y", "-i", str(image)]
    command += ["-frames:v", "1", "-c:v", "libwebp", "-quality", str(IMAGE_QUALITY)]
    command += ["-f", "webp", str(partial)]
    try:
        subprocess.run(command, check=True, capture_output=True, timeout=120)
        if not partial.is_file() or partial.stat().st_size == 0:
            raise MediaError("ffmpeg wrote an empty WebP file")
        partial.replace(output)
    except (OSError, subprocess.SubprocessError, MediaError) as err:
        partial.unlink(missing_ok=True)
        log.warning("WebP encoding failed for %s; publishing PNG: %s", image, err)
        return image
    return output


def concatenate_wavs(paths: list[Path], output: Path) -> float:
    """Join 16-bit mono WAVs, streaming one input at a time to the output."""
    if not paths:
        raise MediaError("no WAV files to concatenate")
    output.parent.mkdir(parents=True, exist_ok=True)
    partial = output.with_name(output.name + ".part")
    frames = 0
    sample_rate = None
    try:
        with wave.open(str(partial), "wb") as out:
            out.setnchannels(1)
            out.setsampwidth(2)
            for path in paths:
                with wave.open(str(path), "rb") as wav_file:
                    if wav_file.getsampwidth() != 2 or wav_file.getnchannels() != 1:
                        raise MediaError(f"{path}: expected 16-bit mono PCM")
                    if sample_rate is None:
                        sample_rate = wav_file.getframerate()
                        out.setframerate(sample_rate)
                    elif wav_file.getframerate() != sample_rate:
                        raise MediaError(f"{path}: inconsistent sample rate")
                    count = wav_file.getnframes()
                    out.writeframes(wav_file.readframes(count))
                    frames += count
    except (OSError, EOFError, wave.Error) as err:
        partial.unlink(missing_ok=True)
        raise MediaError(f"cannot concatenate WAVs into {output}: {err}") from err
    except MediaError:
        partial.unlink(missing_ok=True)
        raise
    partial.replace(output)
    return frames / sample_rate


def narrate_beats(
    media_worker,
    document: BroadcastDocument,
    assets_dir: Path,
    timeout: float | None = None,
    language: str = "en",
) -> tuple[list[Path], list[float]]:
    """Narrate each beat, reusing any WAV already made from the same text."""
    if not document.beats:
        raise MediaError("document has no beats to narrate")
    assets_dir.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []
    durations: list[float] = []
    for beat in document.beats:
        key = content_key(language, SPEECH_SAMPLE_RATE, beat.text)
        wav_path = assets_dir / f"{beat.id}-{language}-{key}.wav"
        if not wav_path.is_file():
            response = media_worker.request(
                {
                    "op": "speak",
                    "text": beat.text,
                    "language": language,
                    "sampleRate": SPEECH_SAMPLE_RATE,
                    "output": str(wav_path),
                },
                timeout=timeout,
            )
            wav_path = Path(response["result"]["path"])
        paths.append(wav_path)
        durations.append(wav_duration(wav_path))
    return paths, durations


def generate_images(
    media_worker,
    document: BroadcastDocument,
    assets_dir: Path,
    fallback_path: Path,
    timeout: float | None = None,
) -> list[Path]:
    """One image per beat, reusing any image made from the same prompt.

    A failed or empty image falls back to the room still for that beat; the
    fallback is not cached, so a later run tries the image again.
    """
    assets_dir.mkdir(parents=True, exist_ok=True)
    if not fallback_path.is_file():
        raise MediaError(f"fallback still does not exist: {fallback_path}")
    images: list[Path] = []
    for beat in document.beats:
        prompt = image_prompt(beat.visual_brief)
        key = content_key(prompt, IMAGE_STEPS, IMAGE_SIZE)
        output = assets_dir / f"{beat.id}-{key}.png"
        webp_output = assets_dir / f"{beat.id}-{key}.webp"
        if webp_output.is_file() and webp_output.stat().st_size > 0:
            images.append(webp_output)
            continue
        if output.is_file() and output.stat().st_size > 0:
            encoded = encode_webp(output, webp_output)
            if encoded != output:
                output.unlink(missing_ok=True)
            images.append(encoded)
            continue
        try:
            response = media_worker.request(
                {
                    "op": "plate",
                    "prompt": prompt,
                    "output": str(output),
                    "width": IMAGE_SIZE,
                    "height": IMAGE_SIZE,
                    "steps": IMAGE_STEPS,
                    "seed": image_seed(beat.id),
                },
                timeout=timeout,
            )
            path = Path(response["result"]["path"])
            if not path.is_file() or path.stat().st_size == 0:
                raise MediaError("image worker returned an empty or missing file")
            encoded = encode_webp(path, webp_output)
            if encoded != path:
                path.unlink(missing_ok=True)
            images.append(encoded)
        except (WorkerError, MediaError):
            images.append(fallback_path)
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
