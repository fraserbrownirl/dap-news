"""Producer ingestion & multilingual packaging for recorded `interview/` segments.

Reads atomic interview drop-in packets exported by ``interview/server.mjs``
(``POST /api/session/export``), preserves real recorded guest/host WAV audio on
the English track, translates every turn into all configured broadcast languages
with dual-voice Supertonic 3 dubbing (host ``F1``, guest ``M1``), renders studio
and editorial visuals, and outputs the exact immutable channel bundle format used
by Cloudflare publication.
"""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
import time
import wave
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

from .anchors import anchor_desk_prompt
from .broadcast import (
    SPEECH_SAMPLE_RATE,
    MediaError,
    animate_beats,
    build_preview_bundle,
    combine_story_bundles,
    concatenate_wavs,
    content_key,
    encode_aac,
    generate_images,
    narrate_beats,
    sanitize_for_speech,
    wav_duration,
)
from .editions import Edition
from .media_worker import QvacMediaWorker
from .pipeline import beat_id, localize_document
from .types import BroadcastDocument, Story, VisualBeat, document_from_dict
from .worker import QvacWorker

log = logging.getLogger(__name__)

HOST_VOICE = "F1"
GUEST_VOICE = "M1"
VALID_ROOMS = {"desk", "world", "technology", "markets", "security", "planet"}


def _write_json(path: Path, data: dict) -> None:
    partial = path.with_name(path.name + ".part")
    partial.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    partial.replace(path)


def _parse_iso_datetime(value: str | None) -> datetime:
    if value:
        try:
            parsed = datetime.fromisoformat(str(value))
            return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
        except ValueError:
            pass
    return datetime.now(UTC)


def scan_interview_inbox(inbox_dir: str | Path) -> list[Edition]:
    """Return ready interview packets from ``inbox_dir`` as broadcast Editions."""
    root = Path(inbox_dir)
    if not root.is_dir():
        return []
    editions: list[Edition] = []
    for entry in sorted(root.iterdir()):
        if not entry.is_dir() or entry.name.startswith("."):
            continue
        manifest = entry / "interview.json"
        if not manifest.is_file():
            continue
        try:
            packet = json.loads(manifest.read_text(encoding="utf-8"))
            turns = packet.get("turns") or []
            if not isinstance(turns, list) or not turns:
                continue
            interview_id = str(packet.get("id") or entry.name).strip()
            room = str(packet.get("room") or "desk").strip().lower()
            if room not in VALID_ROOMS:
                room = "desk"
            headline = str(packet.get("headline") or f"Interview {interview_id}").strip()
            guest_name = str(packet.get("guestName") or "Guest").strip()
            source_url = str(packet.get("sourceUrl") or "https://dap.news").strip()
            created_at = _parse_iso_datetime(packet.get("createdAt"))
            story = Story(
                id=interview_id,
                title=headline,
                synopsis=str(packet.get("brief") or f"Interview with {guest_name}").strip(),
                url=source_url,
                pulse="interview",
                room=room,
                published_at=created_at.isoformat(),
            )
            editions.append(
                Edition(
                    id=interview_id,
                    pulse="interview",
                    room=room,
                    edition_at=created_at,
                    items=(story,),
                    raw={
                        "kind": "interview",
                        "packet_dir": str(entry),
                        "packet": packet,
                        "retrievedAt": datetime.now(UTC).isoformat(),
                        "index": {
                            "license": "Original DAP.news recorded interview.",
                            "siteUrl": source_url,
                        },
                    },
                )
            )
        except (OSError, ValueError, TypeError) as err:
            log.warning("Skipping unreadable interview packet %s: %s", entry, err)
    return editions


def archive_interview_packet(packet_dir: str | Path, processed_dir: str | Path) -> Path | None:
    """Move a built interview packet out of the inbox into ``processed_dir``."""
    src = Path(packet_dir)
    if not src.is_dir():
        return None
    dest_root = Path(processed_dir)
    dest_root.mkdir(parents=True, exist_ok=True)
    dest = dest_root / src.name
    if dest.exists():
        shutil.rmtree(dest, ignore_errors=True)
    shutil.move(str(src), str(dest))
    return dest


def ensure_24k_mono_wav(source_wav: Path, output_wav: Path) -> Path:
    """Ensure a recorded WAV is 16-bit mono 24 kHz PCM for exact concatenation."""
    output_wav.parent.mkdir(parents=True, exist_ok=True)
    try:
        with wave.open(str(source_wav), "rb") as wf:
            if (
                wf.getnchannels() == 1
                and wf.getsampwidth() == 2
                and wf.getframerate() == SPEECH_SAMPLE_RATE
                and wf.getnframes() > 0
            ):
                if source_wav.resolve() != output_wav.resolve():
                    partial = output_wav.with_name(output_wav.name + ".part")
                    shutil.copyfile(source_wav, partial)
                    partial.replace(output_wav)
                return output_wav
    except (OSError, wave.Error):
        pass

    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        raise MediaError(f"ffmpeg required to normalize interview WAV {source_wav}")
    partial = output_wav.with_name(output_wav.name + ".part")
    command = [
        ffmpeg,
        "-nostdin",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(source_wav),
        "-ac",
        "1",
        "-ar",
        str(SPEECH_SAMPLE_RATE),
        "-sample_fmt",
        "s16",
        "-f",
        "wav",
        str(partial),
    ]
    try:
        subprocess.run(command, check=True, capture_output=True, timeout=120)
        partial.replace(output_wav)
    except (OSError, subprocess.SubprocessError) as err:
        partial.unlink(missing_ok=True)
        raise MediaError(f"failed to normalize interview WAV {source_wav}: {err}") from err
    return output_wav


def _turn_visual_brief(room: str, speaker: str, guest_name: str, brief: str, text: str) -> str:
    topic = " ".join(str(brief or text).split()).strip()[:200]
    if speaker == "host":
        return anchor_desk_prompt(room, topic)
    return (
        f"Editorial documentary portrait of an interviewed specialist ({guest_name}) speaking "
        f"calmly from a warm sunlit studio office with subtle depth of field, relating to "
        f"{topic}. 35mm broadcast journalism photography, no text, no captions, no lower-thirds, "
        "no logos, no overlays."
    )


def _build_english_interview_document(
    edition: Edition,
) -> tuple[BroadcastDocument, list[str], list[Path | None]]:
    packet = edition.raw.get("packet") or {}
    packet_dir = Path(edition.raw.get("packet_dir") or ".")
    turns = packet.get("turns") or []
    room = edition.room or "desk"
    guest_name = str(packet.get("guestName") or "Guest").strip()
    host_name = str(packet.get("hostName") or "Alice").strip()
    source_url = str(packet.get("sourceUrl") or "https://dap.news").strip()
    brief = str(packet.get("brief") or "").strip()

    beats: list[VisualBeat] = []
    voices: list[str] = []
    recorded_wavs: list[Path | None] = []
    for idx, turn in enumerate(turns):
        speaker = "host" if str(turn.get("speaker") or "").lower() == "host" else "guest"
        name = str(turn.get("name") or (host_name if speaker == "host" else guest_name)).strip()
        body = " ".join(str(turn.get("text") or "").split()).strip()
        if not body:
            continue
        beats.append(
            VisualBeat(
                id=beat_id(edition.id, len(beats)),
                sentence_start=idx,
                sentence_end=idx,
                text=f"{name}: {body}",
                visual_brief=_turn_visual_brief(room, speaker, guest_name, brief, body),
                author=name,
                url=source_url,
                source_kind="interview",
            )
        )
        voices.append(HOST_VOICE if speaker == "host" else GUEST_VOICE)
        audio_rel = turn.get("audio")
        candidate = (packet_dir / str(audio_rel)) if audio_rel else None
        recorded_wavs.append(candidate if (candidate and candidate.is_file()) else None)

    if not beats:
        raise ValueError(f"interview {edition.id!r} contains no spoken turns")

    doc = BroadcastDocument(
        story_id=edition.id,
        url=source_url,
        headline=str(packet.get("headline") or f"Interview with {guest_name}").strip(),
        caption=str(packet.get("caption") or f"Interview with {guest_name}").strip(),
        language="en",
        beats=beats,
    )
    return doc, voices, recorded_wavs


def _narrate_english_interview(
    media_worker,
    document: BroadcastDocument,
    voices: list[str],
    recorded_wavs: list[Path | None],
    assets_dir: Path,
    timeout: float | None,
) -> tuple[list[Path], list[float]]:
    """Use real recorded guest/host WAVs when available; synthesize missing turns."""
    paths: list[Path] = []
    durations: list[float] = []
    for beat, voice, recorded in zip(document.beats, voices, recorded_wavs):
        if recorded is not None and recorded.is_file():
            key = content_key("en", "recorded", recorded.name, recorded.stat().st_size)
            out_wav = assets_dir / f"{beat.id}-en-{key}.wav"
            normalized = ensure_24k_mono_wav(recorded, out_wav)
            paths.append(normalized)
            durations.append(wav_duration(normalized))
            continue
        # Strip the "Name: " visual prefix before speaking fallback English audio.
        spoken_text = beat.text.split(": ", 1)[1] if ": " in beat.text else beat.text
        spoken = sanitize_for_speech(spoken_text)
        key = content_key("en", SPEECH_SAMPLE_RATE, voice, spoken)
        candidate = assets_dir / f"{beat.id}-en-{key}.wav"
        if not candidate.is_file():
            req: dict[str, object] = {
                "op": "speak",
                "text": spoken,
                "language": "en",
                "sampleRate": SPEECH_SAMPLE_RATE,
                "output": str(candidate),
            }
            if voice != HOST_VOICE:
                req["voice"] = voice
            response = media_worker.request(req, timeout=timeout)
            candidate = Path(response["result"]["path"])
        paths.append(candidate)
        durations.append(wav_duration(candidate))
    return paths, durations


def produce_interview_edition(
    edition: Edition,
    assets_dir: str | Path,
    languages: list[str],
    *,
    worker_path: str | None = None,
    media_worker_path: str | None = None,
    timeout: float | None = None,
    text_worker=None,
    media_worker=None,
    animate_beats_limit: int = 0,
    speech_workers: int = 1,
    overlap_speech: bool = False,
    anchor_desk: bool = True,
) -> dict:
    """Build a complete multilingual broadcast bundle from a recorded interview."""
    if languages[0] != "en":
        raise ValueError("English must be the first language")
    assets_dir = Path(assets_dir)
    assets_dir.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()

    en_doc, voices, recorded_wavs = _build_english_interview_document(edition)
    story = edition.items[0]
    checkpoint = assets_dir / f"{edition.id}-text.json"
    documents: dict[str, BroadcastDocument] = {"en": en_doc}
    if checkpoint.is_file():
        try:
            saved = json.loads(checkpoint.read_text(encoding="utf-8")).get("languages") or {}
            for lang in languages[1:]:
                if lang in saved:
                    documents[lang] = document_from_dict(saved[lang])
        except (OSError, ValueError, KeyError, TypeError):
            pass

    missing_langs = [lang for lang in languages[1:] if lang not in documents]
    if missing_langs:
        tw = text_worker or QvacWorker(worker_path=worker_path, timeout=timeout or 600.0)
        try:
            tw.start()
            for lang in missing_langs:
                documents[lang] = localize_document(story, en_doc, tw, lang, timeout)
        finally:
            tw.close()
    _write_json(
        checkpoint,
        {
            "mode": "interview",
            "languages": {lang: doc.to_dict() for lang, doc in documents.items()},
        },
    )

    narrated: dict[str, tuple[list[Path], list[float]]] = {}
    timings: dict[str, float | int | str] = {
        "broadcast_mode": "interview",
        "stories": 1,
        "turns": len(en_doc.beats),
    }

    def _narrate_lang(lang: str) -> tuple[str, tuple[list[Path], list[float]], float]:
        t0 = time.monotonic()
        worker = QvacMediaWorker(worker_path=media_worker_path, timeout=timeout or 600.0)
        try:
            worker.start()
            if lang == "en":
                result = _narrate_english_interview(
                    worker, documents["en"], voices, recorded_wavs, assets_dir, timeout
                )
            else:
                result = narrate_beats(
                    worker, documents[lang], assets_dir, timeout, lang, voices=voices
                )
        finally:
            worker.close()
        return lang, result, round(time.monotonic() - t0, 1)

    run_parallel = media_worker is None and (speech_workers > 1 or overlap_speech) and len(languages) > 1
    speech_pool: ThreadPoolExecutor | None = None
    speech_futures = []
    if run_parallel and overlap_speech:
        speech_pool = ThreadPoolExecutor(max_workers=min(max(1, speech_workers), len(languages)))
        speech_futures = [speech_pool.submit(_narrate_lang, lang) for lang in languages]
    elif run_parallel:
        with ThreadPoolExecutor(max_workers=min(speech_workers, len(languages))) as pool:
            for lang, result, elapsed in pool.map(_narrate_lang, languages):
                narrated[lang] = result
                timings[f"speech_{lang}_seconds"] = elapsed

    media = media_worker or QvacMediaWorker(worker_path=media_worker_path, timeout=timeout or 600.0)
    fallback = Path("assets/rooms") / f"{edition.room or 'desk'}.jpg"
    opening_room = (edition.room or "desk") if anchor_desk else None
    try:
        try:
            media.start()
            if not narrated and not speech_futures:
                for lang in languages:
                    if lang == "en":
                        narrated["en"] = _narrate_english_interview(
                            media, documents["en"], voices, recorded_wavs, assets_dir, timeout
                        )
                    else:
                        narrated[lang] = narrate_beats(
                            media, documents[lang], assets_dir, timeout, lang, voices=voices
                        )
                media.request({"op": "release", "family": "speech"}, timeout=timeout)
            story_images = generate_images(
                media,
                documents["en"],
                assets_dir,
                fallback,
                timeout,
                opening_anchor_room=opening_room,
            )
            media.request({"op": "release", "family": "image"}, timeout=timeout)
            story_videos: list[Path | None] = [None] * len(story_images)
            if animate_beats_limit != 0:
                story_videos = animate_beats(
                    media,
                    documents["en"],
                    story_images,
                    assets_dir,
                    budget=None if animate_beats_limit < 0 else animate_beats_limit,
                    timeout=timeout,
                    opening_anchor_room=opening_room,
                )
                media.request({"op": "release", "family": "video"}, timeout=timeout)
        finally:
            media.close()
        if speech_futures:
            for future in speech_futures:
                lang, result, elapsed = future.result()
                narrated[lang] = result
                timings[f"speech_{lang}_seconds"] = elapsed
    finally:
        if speech_pool is not None:
            speech_pool.shutdown(wait=True)

    # Keep bundle self-contained if any beat fell back to assets/rooms/<room>.jpg.
    resolved_images: list[Path] = []
    for path in story_images:
        if path.parent != assets_dir:
            local_copy = assets_dir / path.name
            if not local_copy.is_file():
                partial = local_copy.with_name(local_copy.name + ".part")
                shutil.copyfile(path, partial)
                partial.replace(local_copy)
            resolved_images.append(local_copy)
        else:
            resolved_images.append(path)

    channel_bundles = {}
    for lang in languages:
        wav_paths, durations = narrated[lang]
        narration_path = assets_dir / f"channel-{lang}-narration.wav"
        concatenate_wavs(wav_paths, narration_path)
        audio_path = encode_aac(narration_path, narration_path.with_suffix(".m4a"))
        if audio_path != narration_path:
            narration_path.unlink()
        story_bundle = build_preview_bundle(
            documents[lang],
            durations,
            resolved_images,
            audio_path,
            edition.room,
            video_paths=story_videos,
        )
        channel_bundles[lang] = combine_story_bundles([story_bundle], audio_path)

    bundle = channel_bundles["en"]
    bundle["channels"] = {lang: ch["timeline"] for lang, ch in channel_bundles.items()}
    for ch in channel_bundles.values():
        bundle["media"].update(ch["media"])
    bundle["artifact_path"] = str(assets_dir)
    _write_json(assets_dir / "timeline.json", bundle["timeline"])
    _write_json(assets_dir / "channel.json", {"default": "en", "channels": bundle["channels"]})
    timings["total_seconds"] = round(time.monotonic() - started, 1)
    _write_json(assets_dir / "timings.json", timings)
    log.info("Interview edition produced: %s", json.dumps(timings))
    return bundle
