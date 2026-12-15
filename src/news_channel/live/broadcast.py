from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import subprocess
import unicodedata
import wave
from pathlib import Path

from .anchors import anchor_desk_prompt, anchor_motion_prompt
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
# Optional Wan 2.1 I2V 14B beat animation settings (832x480, 49 frames @ 16 fps).
VIDEO_WIDTH = 832
VIDEO_HEIGHT = 480
VIDEO_FRAMES = 49
VIDEO_FPS = 16
VIDEO_STEPS = 20


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if raw.isdigit():
        val = int(raw)
        if val > 0:
            return val
    return default


def image_profile() -> tuple[str, int, int]:
    """Return (engine, size, steps) based on QVAC_IMAGE_ENGINE (flux2|flux3)."""
    engine = os.environ.get("QVAC_IMAGE_ENGINE", "flux2").strip().lower() or "flux2"
    if engine == "flux3":
        return (
            "flux3",
            _env_int("QVAC_IMAGE_SIZE", 1024),
            _env_int("QVAC_IMAGE_STEPS", 16),
        )
    return (
        engine,
        _env_int("QVAC_IMAGE_SIZE", IMAGE_SIZE),
        _env_int("QVAC_IMAGE_STEPS", IMAGE_STEPS),
    )


def video_profile() -> tuple[str, int, int, int, int, int]:
    """Return (engine, width, height, frames, fps, steps) based on QVAC_VIDEO_ENGINE."""
    engine = os.environ.get("QVAC_VIDEO_ENGINE", "wan").strip().lower() or "wan"
    if engine == "ltx":
        # LTX-2.3 supports native 1:1 square multiples of 32 and (8*k+1) frames @ 24 fps.
        size = _env_int("QVAC_VIDEO_SIZE", 512)
        return (
            "ltx",
            _env_int("QVAC_VIDEO_WIDTH", size),
            _env_int("QVAC_VIDEO_HEIGHT", size),
            _env_int("QVAC_VIDEO_FRAMES", 145),  # 145 frames @ 24 fps = 6.0s
            _env_int("QVAC_VIDEO_FPS", 24),
            _env_int("QVAC_VIDEO_STEPS", 8),
        )
    return (
        engine,
        _env_int("QVAC_VIDEO_WIDTH", VIDEO_WIDTH),
        _env_int("QVAC_VIDEO_HEIGHT", VIDEO_HEIGHT),
        _env_int("QVAC_VIDEO_FRAMES", VIDEO_FRAMES),
        _env_int("QVAC_VIDEO_FPS", VIDEO_FPS),
        _env_int("QVAC_VIDEO_STEPS", VIDEO_STEPS),
    )
# Viewers download AAC: about a tenth of the WAV's size with no audible loss for speech.
AAC_BITRATE = "64k"
# Distilled FLUX.2 Klein 4B runs at cfgScale=1 (no negative prompt). Mentioning
# "no text/logo/headline/map" activates those exact text tokens ("pink elephant"),
# so keep style cues purely positive, physical, and uncluttered.
IMAGE_STYLE = (
    "Single-frame 35mm documentary photograph, natural lighting, shallow depth of field, "
    "clean uncluttered physical composition with blank smooth surfaces."
)
MOTION_STYLE = (
    "Subtle natural camera drift and gentle atmospheric motion in a clean physical scene."
)

# Deterministic scrubber that removes text-magnet props (screens, overlays, maps,
# phones, signage, quoted strings, and pink-elephant "no text/logo" clauses) before
# FLUX.2 Klein 4B sees a visual brief.
_QUOTED_TEXT_RE = re.compile(r'["“”][^"“”]{1,120}["“”]')
_PINK_ELEPHANT_RE = re.compile(
    r"\b(?:no|without|avoid(?:ing)?|never)\s+(?:any\s+)?(?:written\s+)?"
    r"(?:text|words?|letters?|lettering|headlines?|captions?|titles?|labels?|signs?|"
    r"signage|banners?|slogans?|logos?|tickers?|maps?|charts?|graphs?|diagrams?|"
    r"infographics?|overlays?|lower-?thirds?|huds?|watermarks?|screens?|documents?|"
    r"split\s+panels?|flicker)\b[^.,;]*[.,;]?",
    re.IGNORECASE,
)
_OVERLAY_CLAUSE_RE = re.compile(
    r"(?:,?\s*(?:followed\s+by|transitioning\s+to|cutting\s+to|with|showing)\s+"
    r"(?:a|an|the)?\s*(?:close-?up\s+of\s+(?:a|an|the)?\s*)?"
    r"(?:graphic\s+overlay|weather\s+map|weather\s+radar|radar\s+screen|map\s+of|"
    r"interactive\s+map|news\s+ticker|lower-?third|hud|infographic|bar\s+chart|"
    r"line\s+chart|stock\s+chart|dashboard|spreadsheet|webpage|social\s+media\s+post|"
    r"tweet|newspaper\s+front\s+page|alert\s+on\s+a\s+smartphone)[^.]*)",
    re.IGNORECASE,
)
_TEXT_PROP_SUBS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"\b(?:weather\s+)?(?:radar\s+)?(?:computer\s+|laptop\s+|tablet\s+|"
            r"smartphone\s+|phone\s+|mobile\s+|led\s+|digital\s+|tv\s+|video\s+|"
            r"display\s+|data\s+)?(?:screens?|monitors?|displays?|dashboards?|"
            r"smartphones?|tablets?|laptops?)\b",
            re.IGNORECASE,
        ),
        "architectural glass surface",
    ),
    (
        re.compile(
            r"\b(?:billboards?|street\s+signs?|road\s+signs?|neon\s+signs?|"
            r"signage|banners?|posters?|whiteboards?|chalkboards?|newspapers?|"
            r"magazines?|documents?|blueprints?|maps?|charts?|graphs?|diagrams?|"
            r"infographics?|logos?|headlines?|captions?|tickers?|overlays?)\b",
            re.IGNORECASE,
        ),
        "clean minimalist architecture",
    ),
)


def sanitize_visual_brief(visual_brief: str) -> str:
    """Scrub text-magnet props and pink-elephant negations from a FLUX visual brief."""
    cleaned = str(visual_brief or "").strip()
    cleaned = _QUOTED_TEXT_RE.sub("", cleaned)
    cleaned = _OVERLAY_CLAUSE_RE.sub("", cleaned)
    cleaned = _PINK_ELEPHANT_RE.sub("", cleaned)
    for pattern, replacement in _TEXT_PROP_SUBS:
        cleaned = pattern.sub(replacement, cleaned)
    cleaned = re.sub(r"\s+([,.;:])", r"\1", cleaned)
    cleaned = re.sub(r"([,;:])\s*([,.;:])+", r"\2", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" ,;:-")
    if len(cleaned) < 12:
        return "Wide atmospheric 35mm documentary photograph of a sunlit modern city street"
    return cleaned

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
    return f"{sanitize_visual_brief(visual_brief)}\n{IMAGE_STYLE}"


def motion_prompt(visual_brief: str) -> str:
    return f"{sanitize_visual_brief(visual_brief)}. {MOTION_STYLE}"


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


def decode_still_to_png(still: Path, output: Path, width: int, height: int) -> Path:
    """Decode a WebP beat still into a clean PNG at the target video aspect ratio."""
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        raise MediaError("ffmpeg not found; cannot decode WebP still for video")
    partial = output.with_name(output.name + ".part")
    vf = f"scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height}"
    command = [
        ffmpeg,
        "-nostdin",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(still),
        "-frames:v",
        "1",
        "-vf",
        vf,
        "-f",
        "image2",
        "-c:v",
        "png",
        str(partial),
    ]
    try:
        subprocess.run(command, check=True, capture_output=True, timeout=60)
        if not partial.is_file() or partial.stat().st_size == 0:
            raise MediaError("ffmpeg wrote an empty PNG file")
        partial.replace(output)
    except (OSError, subprocess.SubprocessError, MediaError) as err:
        partial.unlink(missing_ok=True)
        raise MediaError(f"cannot decode still {still} to PNG: {err}") from err
    return output


def encode_h264_mp4(raw_video: Path, output: Path) -> Path | None:
    """Transcode raw I2V output into a silent faststart H.264 MP4 for browsers.

    Returns ``None`` if ffmpeg is unavailable or fails so the beat falls back
    cleanly to its still image.
    """
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        log.warning("ffmpeg not found; keeping still image instead of animated beat")
        return None
    partial = output.with_name(output.name + ".part")
    command = [ffmpeg, "-nostdin", "-loglevel", "error", "-y", "-i", str(raw_video)]
    command += ["-an", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-profile:v", "main"]
    command += ["-preset", "fast", "-crf", "23", "-movflags", "+faststart", "-f", "mp4"]
    command += [str(partial)]
    try:
        subprocess.run(command, check=True, capture_output=True, timeout=300)
        if not partial.is_file() or partial.stat().st_size == 0:
            raise MediaError("ffmpeg wrote an empty MP4 file")
        partial.replace(output)
    except (OSError, subprocess.SubprocessError, MediaError) as err:
        partial.unlink(missing_ok=True)
        log.warning("H.264 encoding failed for %s; falling back to still: %s", raw_video, err)
        return None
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


_WS_RE = re.compile(r"\s+")
_UNSUPPORTED_CHAR_RE = re.compile(r"unsupported character U\+(\d+)")
_TYPOGRAPHY_MAP = str.maketrans(
    {
        "\u2018": "'",
        "\u2019": "'",
        "\u201a": "'",
        "\u201b": "'",
        "\u201c": '"',
        "\u201d": '"',
        "\u201e": '"',
        "\u201f": '"',
        "\u00ab": '"',
        "\u00bb": '"',
        "\u2013": "-",
        "\u2014": "-",
        "\u2015": "-",
        "\u2212": "-",
        "\u2026": "...",
        "\u00a0": " ",
    }
)
_SAFE_PUNCT = set(".,!?;:'\"()-/%$€£¥&+@#¡¿。、！？：；，「」『』（）؟،")


def sanitize_for_speech(text: str) -> str:
    """Normalize typography and strip symbols/emojis/arrows that crash Supertonic TTS.

    Preserves letters, accents/diacritics, digits, and safe punctuation across all
    31+ Supertonic scripts while stripping emojis (So), math/arrows (Sm like U+8593),
    and rare punctuation (like double bar U+8214).
    """
    normalized = text.translate(_TYPOGRAPHY_MAP)
    out: list[str] = []
    for ch in normalized:
        code = ord(ch)
        if 0xFE00 <= code <= 0xFE0F or 0xE0100 <= code <= 0xE01EF:
            continue
        if ch in _SAFE_PUNCT or ch.isspace():
            out.append(" " if ch.isspace() else ch)
            continue
        cat = unicodedata.category(ch)
        if cat[0] == "L" or cat in ("Nd", "Mn", "Mc"):
            out.append(ch)
        else:
            out.append(" ")
    cleaned = _WS_RE.sub(" ", "".join(out)).strip()
    return cleaned or "News update."


def narrate_beats(
    media_worker,
    document: BroadcastDocument,
    assets_dir: Path,
    timeout: float | None = None,
    language: str = "en",
    *,
    voices: list[str] | None = None,
) -> tuple[list[Path], list[float]]:
    """Narrate each beat, reusing any WAV already made from the same text."""
    if not document.beats:
        raise MediaError("document has no beats to narrate")
    assets_dir.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []
    durations: list[float] = []
    for index, beat in enumerate(document.beats):
        spoken = sanitize_for_speech(beat.text)
        voice = voices[index] if voices and index < len(voices) and voices[index] else "F1"
        wav_path: Path | None = None
        for _attempt in range(4):
            key = (
                content_key(language, SPEECH_SAMPLE_RATE, spoken)
                if voice == "F1"
                else content_key(language, SPEECH_SAMPLE_RATE, voice, spoken)
            )
            candidate = assets_dir / f"{beat.id}-{language}-{key}.wav"
            if candidate.is_file():
                wav_path = candidate
                break
            try:
                req: dict[str, object] = {
                    "op": "speak",
                    "text": spoken,
                    "language": language,
                    "sampleRate": SPEECH_SAMPLE_RATE,
                    "output": str(candidate),
                }
                if voice != "F1":
                    req["voice"] = voice
                response = media_worker.request(req, timeout=timeout)
                wav_path = Path(response["result"]["path"])
                break
            except WorkerError as err:
                match = _UNSUPPORTED_CHAR_RE.search(str(err))
                if not match:
                    raise
                bad_code = int(match.group(1))
                bad_char = chr(bad_code)
                log.warning(
                    "Stripping unsupported TTS char U+%d (%r) from beat %s and retrying",
                    bad_code,
                    bad_char,
                    beat.id,
                )
                spoken = _WS_RE.sub(" ", spoken.replace(bad_char, " ")).strip() or "News update."
        if wav_path is None:
            raise MediaError(f"failed to synthesize beat {beat.id} after stripping unsupported chars")
        paths.append(wav_path)
        durations.append(wav_duration(wav_path))
    return paths, durations


def generate_images(
    media_worker,
    document: BroadcastDocument,
    assets_dir: Path,
    fallback_path: Path,
    timeout: float | None = None,
    *,
    opening_anchor_room: str | None = None,
) -> list[Path]:
    """One image per beat, reusing any image made from the same prompt.

    When ``opening_anchor_room`` is provided, Beat 0 renders that room's
    signature presenter at the studio desk with the story's scene on the
    backdrop; every subsequent beat renders full-screen story artwork.
    A failed or empty image falls back to the room still for that beat; the
    fallback is not cached, so a later run tries the image again.
    """
    assets_dir.mkdir(parents=True, exist_ok=True)
    if not fallback_path.is_file():
        raise MediaError(f"fallback still does not exist: {fallback_path}")
    engine, size, steps = image_profile()
    images: list[Path] = []
    for index, beat in enumerate(document.beats):
        if opening_anchor_room and index == 0:
            prompt = anchor_desk_prompt(opening_anchor_room, beat.visual_brief)
        else:
            prompt = image_prompt(beat.visual_brief)
        key = content_key(prompt, steps, size, engine) if engine != "flux2" else content_key(prompt, steps, size)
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
            req = {
                "op": "plate",
                "prompt": prompt,
                "output": str(output),
                "width": size,
                "height": size,
                "steps": steps,
                "seed": image_seed(beat.id),
            }
            if engine != "flux2":
                req["engine"] = engine
            response = media_worker.request(req, timeout=timeout)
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


def animate_beats(
    media_worker,
    document: BroadcastDocument,
    image_paths: list[Path],
    assets_dir: Path,
    *,
    budget: int | None = None,
    every: int = 1,
    timeout: float | None = None,
    opening_anchor_room: str | None = None,
) -> list[Path | None]:
    """Optionally animate generated beat stills via QVAC image-to-video.

    Clips are content-hashed silent H.264 MP4s shared across languages. Any
    fallback still, failure, skipped cadence beat (when ``every > 1``), or beat
    beyond ``budget`` returns ``None`` so the still remains poster and fallback.
    """
    assets_dir.mkdir(parents=True, exist_ok=True)
    engine, width, height, frames, fps, steps = video_profile()
    cadence = max(1, int(every))
    clips: list[Path | None] = []
    remaining = None if budget is None or budget < 0 else budget
    for index, (beat, still) in enumerate(zip(document.beats, image_paths)):
        if remaining is not None and remaining <= 0:
            clips.append(None)
            continue
        if cadence > 1 and index % cadence != 0:
            clips.append(None)
            continue
        # Only animate beats with a generated still (skip fallback room stills).
        if still.parent != assets_dir or not still.is_file():
            clips.append(None)
            continue
        if opening_anchor_room and index == 0:
            prompt = anchor_motion_prompt(opening_anchor_room)
        else:
            prompt = motion_prompt(beat.visual_brief)
        key_parts = (
            (still.name, prompt, frames, fps, width, height, steps, engine)
            if engine != "wan"
            else (still.name, prompt, frames, fps, width, height, steps)
        )
        key = content_key(*key_parts)
        mp4_path = assets_dir / f"{beat.id}-{key}.mp4"
        if mp4_path.is_file() and mp4_path.stat().st_size > 0:
            clips.append(mp4_path)
            if remaining is not None:
                remaining -= 1
            continue
        raw_path = assets_dir / f"{beat.id}-{key}.avi"
        temp_png: Path | None = None
        try:
            init_image = still
            if engine == "ltx" or still.suffix.lower() not in {".png", ".jpg", ".jpeg"}:
                temp_png = assets_dir / f"{beat.id}-{key}.init.png"
                init_image = decode_still_to_png(still, temp_png, width, height)
            req = {
                "op": "animate",
                "image": str(init_image),
                "prompt": prompt,
                "output": str(raw_path),
                "width": width,
                "height": height,
                "frames": frames,
                "fps": fps,
                "steps": steps,
                "seed": image_seed(beat.id),
            }
            if engine != "wan":
                req["engine"] = engine
            response = media_worker.request(req, timeout=timeout)
            produced = Path(response["result"]["path"])
            if produced.is_dir():
                frames_list = sorted(produced.glob("frame-*.jpg"))
                if not frames_list:
                    raise MediaError("video worker returned an empty frames directory")
                from .studio import encode_room_clip

                encoded = encode_room_clip(
                    produced,
                    mp4_path,
                    reverse=False,
                    width=width,
                    height=height,
                    fps=fps,
                )
                shutil.rmtree(produced, ignore_errors=True)
            else:
                if not produced.is_file() or produced.stat().st_size == 0:
                    raise MediaError("video worker returned an empty or missing file")
                encoded = encode_h264_mp4(produced, mp4_path)
                produced.unlink(missing_ok=True)
            clips.append(encoded)
            if encoded is not None and remaining is not None:
                remaining -= 1
        except (WorkerError, MediaError):
            raw_path.unlink(missing_ok=True)
            clips.append(None)
        finally:
            if temp_png is not None:
                temp_png.unlink(missing_ok=True)
    return clips


def build_preview_bundle(
    document: BroadcastDocument,
    durations: list[float],
    image_paths: list[Path],
    narration_path: Path,
    room: str = "",
    video_paths: list[Path | None] | None = None,
) -> dict:
    if len(image_paths) != len(durations):
        raise ValueError("every beat needs an image path")
    if video_paths is not None and len(video_paths) != len(durations):
        raise ValueError("video_paths length must match beats")
    image_urls = [f"media/{path.name}" for path in image_paths]
    video_urls = (
        [f"media/{path.name}" if path is not None else None for path in video_paths]
        if video_paths is not None
        else None
    )
    audio_url = f"media/{narration_path.name}"
    timeline = build_timeline(
        document.to_dict(),
        durations=durations,
        images=image_urls,
        room=room,
        audios=[audio_url] * len(durations),
        videos=video_urls,
    )
    timeline["url"] = document.url
    media = {audio_url: str(narration_path)}
    media.update({url: str(path) for url, path in zip(image_urls, image_paths)})
    if video_paths and video_urls:
        for url, path in zip(video_urls, video_paths):
            if url and path is not None:
                media[url] = str(path)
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
