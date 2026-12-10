"""One-off studio transition pack generator and permanent-storage publisher.

Generates empty wide shots of the six DAP newsrooms with FLUX.2 Klein, walks
out of and backward from each still with ABot-World, reverses the backward walk
so every arrival lands on the exact destination still, joins the 12 source clips
offline into silent ordered room-pair MP4s (2 pairs for a Desk <-> Technology
pilot, 30 pairs for all six rooms), and publishes the versioned pack under
permanent ``keep/studio/`` R2 storage via the dedicated studio upload routes.
"""

from __future__ import annotations

import hashlib
import json
import logging
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from .broadcast import IMAGE_STEPS, MediaError, encode_webp, image_seed
from .media_worker import QvacMediaWorker
from .publisher import PublishError, media_type


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()

log = logging.getLogger(__name__)

STUDIO_WIDTH = 832
STUDIO_HEIGHT = 480
STUDIO_FPS = 16
STUDIO_CROSSFADE_SEC = 0.35
DEFAULT_DEPARTURE_TAPE = [["W"], ["W", "L"], ["W"]]
DEFAULT_BACKWARD_TAPE = [["S"], ["S", "J"], ["S"]]

STUDIO_ROOMS: dict[str, dict[str, str]] = {
    "desk": {
        "name": "Desk",
        "still_prompt": (
            "Wide architectural photograph of an empty modern broadcast newsroom central desk, "
            "warm walnut table, brushed steel trim, glass corridor leading to adjacent studios, "
            "soft tungsten and slate blue architectural lighting, calm empty room, no people, "
            "no text, no logos, no letters, no screens with words, 35mm documentary photography"
        ),
        "world_prompt": (
            "| interior | An empty modern broadcast newsroom central desk with warm walnut wood, "
            "glass studio corridors, soft architectural lighting, no people, no text."
        ),
    },
    "world": {
        "name": "World",
        "still_prompt": (
            "Wide architectural photograph of an empty international affairs newsroom studio, "
            "tall frosted glass walls, warm limestone columns, subtle amber map-free light panels, "
            "quiet wood gallery table, no people, no text, no letters, no screens with words, "
            "35mm documentary photography"
        ),
        "world_prompt": (
            "| interior | An empty international affairs studio with frosted glass walls, "
            "limestone columns, and soft amber light panels, no people, no text."
        ),
    },
    "technology": {
        "name": "Technology",
        "still_prompt": (
            "Wide architectural photograph of an empty technology research broadcast studio, "
            "brushed aluminum workbenches, dark teal acoustic slat walls, glass partition to a "
            "clean corridor, crisp daylight and cool cyan architectural accents, no people, "
            "no text, no screens with words, 35mm documentary photography"
        ),
        "world_prompt": (
            "| interior | An empty technology studio with brushed aluminum benches, "
            "dark teal acoustic slats, and glass corridors, no people, no text."
        ),
    },
    "markets": {
        "name": "Markets",
        "still_prompt": (
            "Wide architectural photograph of an empty financial newsroom studio, "
            "dark oak paneling, warm brass desk lamps, tall glass windows overlooking a twilight "
            "cityscape, quiet curved studio console, no people, no text, no tickers, "
            "no screens with numbers, 35mm documentary photography"
        ),
        "world_prompt": (
            "| interior | An empty financial newsroom with dark oak paneling, brass lamps, "
            "and glass windows overlooking a twilight skyline, no people, no text."
        ),
    },
    "security": {
        "name": "Security",
        "still_prompt": (
            "Wide architectural photograph of an empty security and defense briefing studio, "
            "charcoal concrete walls, matte steel console, subtle warm crimson accent strip along "
            "a glass corridor door, quiet dramatic lighting, no people, no text, "
            "no screens with words, 35mm documentary photography"
        ),
        "world_prompt": (
            "| interior | An empty security briefing room with charcoal concrete walls, "
            "matte steel console, and subtle crimson corridor lighting, no people, no text."
        ),
    },
    "planet": {
        "name": "Planet",
        "still_prompt": (
            "Wide architectural photograph of an empty science and climate broadcast studio, "
            "pale cedar acoustic ribs, botanical glass atrium corridor, soft natural skylight "
            "and deep forest green architectural accents, no people, no text, "
            "no screens with words, 35mm documentary photography"
        ),
        "world_prompt": (
            "| interior | An empty climate and science studio with pale cedar ribs, "
            "glass atrium corridor, and natural skylight, no people, no text."
        ),
    },
}

ROOM_ORDER = ("desk", "world", "technology", "markets", "security", "planet")


def parse_room_selection(value: str | list[str] | None) -> list[str]:
    if value is None or value == "all":
        return list(ROOM_ORDER)
    items = value.split(",") if isinstance(value, str) else list(value)
    rooms: list[str] = []
    for raw in items:
        slug = raw.strip().lower()
        if not slug:
            continue
        if slug == "all":
            return list(ROOM_ORDER)
        if slug not in STUDIO_ROOMS:
            raise ValueError(f"unknown studio room: {slug!r} (valid: {', '.join(ROOM_ORDER)})")
        if slug not in rooms:
            rooms.append(slug)
    if len(rooms) < 2:
        raise ValueError("studio transitions require at least two distinct rooms")
    return rooms


def probe_duration(path: Path) -> float:
    ffprobe = shutil.which("ffprobe")
    if ffprobe is None:
        raise MediaError("ffprobe not found; cannot measure studio clip duration")
    result = subprocess.run(
        [
            ffprobe,
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "csv=p=0",
            str(path),
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    )
    value = float(result.stdout.strip())
    if value <= 0:
        raise MediaError(f"invalid non-positive duration for {path}")
    return round(value, 3)


def generate_studio_stills(
    media_worker,
    rooms: list[str],
    output_dir: Path,
    *,
    width: int = STUDIO_WIDTH,
    height: int = STUDIO_HEIGHT,
    timeout: float | None = None,
) -> dict[str, dict[str, Path]]:
    """Generate empty wide-shot PNG + WebP stills for each requested newsroom."""
    stills_dir = output_dir / "stills"
    stills_dir.mkdir(parents=True, exist_ok=True)
    result: dict[str, dict[str, Path]] = {}
    for room in rooms:
        png_path = stills_dir / f"{room}.png"
        webp_path = stills_dir / f"{room}.webp"
        if not (png_path.is_file() and png_path.stat().st_size > 0):
            response = media_worker.request(
                {
                    "op": "plate",
                    "prompt": STUDIO_ROOMS[room]["still_prompt"],
                    "output": str(png_path),
                    "width": width,
                    "height": height,
                    "steps": IMAGE_STEPS,
                    "seed": image_seed(f"studio-{room}"),
                },
                timeout=timeout,
            )
            produced = Path(response["result"]["path"])
            if not produced.is_file() or produced.stat().st_size == 0:
                raise MediaError(f"still worker returned empty image for {room}")
            png_path = produced
        if not (webp_path.is_file() and webp_path.stat().st_size > 0):
            encoded = encode_webp(png_path, webp_path)
            still_web = encoded
        else:
            still_web = webp_path
        result[room] = {"png": png_path, "web": still_web}
    return result


def generate_room_walks(
    media_worker,
    rooms: list[str],
    stills: dict[str, dict[str, Path]],
    output_dir: Path,
    *,
    width: int = STUDIO_WIDTH,
    height: int = STUDIO_HEIGHT,
    blocks: int = 3,
    timeout: float | None = None,
) -> dict[str, dict[str, Path]]:
    """Generate departure and backward ABot-World frame sequences per room."""
    walks_root = output_dir / "walks"
    dep_tape = (DEFAULT_DEPARTURE_TAPE * ((blocks // len(DEFAULT_DEPARTURE_TAPE)) + 1))[:blocks]
    back_tape = (DEFAULT_BACKWARD_TAPE * ((blocks // len(DEFAULT_BACKWARD_TAPE)) + 1))[:blocks]
    walks: dict[str, dict[str, Path]] = {}
    for room in rooms:
        room_walks: dict[str, Path] = {}
        for kind, tape in (("departure", dep_tape), ("backward", back_tape)):
            frames_dir = walks_root / room / kind
            existing = sorted(frames_dir.glob("frame-*.jpg")) if frames_dir.is_dir() else []
            if not existing:
                frames_dir.mkdir(parents=True, exist_ok=True)
                media_worker.request(
                    {
                        "op": "world_walk",
                        "image": str(stills[room]["png"]),
                        "prompt": STUDIO_ROOMS[room]["world_prompt"],
                        "outputDir": str(frames_dir),
                        "tape": tape,
                        "width": width,
                        "height": height,
                        "seed": image_seed(f"studio-{room}-{kind}"),
                    },
                    timeout=timeout,
                )
                existing = sorted(frames_dir.glob("frame-*.jpg"))
                if not existing:
                    raise MediaError(f"world_walk produced no frames for {room}/{kind}")
            room_walks[kind] = frames_dir
        walks[room] = room_walks
    return walks


def encode_room_clip(
    frames_dir: Path,
    output: Path,
    *,
    reverse: bool = False,
    end_still: Path | None = None,
    width: int = STUDIO_WIDTH,
    height: int = STUDIO_HEIGHT,
    fps: int = STUDIO_FPS,
) -> Path:
    """Encode a room walk frame sequence into a silent H.264 clip.

    For arrival clips (``reverse=True``), frames are reversed and ``end_still``
    is appended as the final frame so the camera settles cleanly on the exact
    destination still.
    """
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        raise MediaError("ffmpeg not found; cannot assemble studio clips")
    frames = sorted(frames_dir.glob("frame-*.jpg"))
    if not frames:
        raise MediaError(f"no frames found in {frames_dir}")
    ordered = list(reversed(frames)) if reverse else list(frames)
    if end_still is not None:
        ordered.append(end_still)
    output.parent.mkdir(parents=True, exist_ok=True)
    concat_file = output.with_suffix(".concat.txt")
    frame_duration = 1.0 / fps
    lines: list[str] = []
    for frame in ordered:
        escaped = str(frame.resolve()).replace("'", "'\\''")
        lines.append(f"file '{escaped}'")
        lines.append(f"duration {frame_duration:.6f}")
    # Repeat final entry so ffmpeg's concat demuxer preserves the last frame's duration.
    escaped_last = str(ordered[-1].resolve()).replace("'", "'\\''")
    lines.append(f"file '{escaped_last}'")
    concat_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

    partial = output.with_name(output.name + ".part")
    vf = f"scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height},fps={fps}"
    command = [
        ffmpeg,
        "-nostdin",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "concat",
        "-safe",
        "0",
        "-i",
        str(concat_file),
        "-an",
        "-vf",
        vf,
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-profile:v",
        "main",
        "-preset",
        "fast",
        "-crf",
        "22",
        "-movflags",
        "+faststart",
        "-f",
        "mp4",
        str(partial),
    ]
    try:
        subprocess.run(command, check=True, capture_output=True, timeout=300)
        if not partial.is_file() or partial.stat().st_size == 0:
            raise MediaError(f"ffmpeg wrote an empty clip for {output}")
        partial.replace(output)
    except (OSError, subprocess.SubprocessError, MediaError) as err:
        partial.unlink(missing_ok=True)
        raise MediaError(f"failed to encode room clip {output}: {err}") from err
    finally:
        concat_file.unlink(missing_ok=True)
    return output


def join_transition_pair(
    departure_clip: Path,
    arrival_clip: Path,
    output: Path,
    *,
    crossfade: float = STUDIO_CROSSFADE_SEC,
    fps: int = STUDIO_FPS,
) -> tuple[Path, float]:
    """Join one room's departure clip and another room's arrival clip into one MP4."""
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        raise MediaError("ffmpeg not found; cannot join studio transition clips")
    output.parent.mkdir(parents=True, exist_ok=True)
    dep_duration = probe_duration(departure_clip)
    arr_duration = probe_duration(arrival_clip)
    fade = min(crossfade, dep_duration * 0.4, arr_duration * 0.4)
    offset = max(0.0, dep_duration - fade)
    partial = output.with_name(output.name + ".part")
    if fade >= 0.05:
        filter_complex = (
            f"[0:v]fps={fps},format=yuv420p,settb=AVTB[v0];"
            f"[1:v]fps={fps},format=yuv420p,settb=AVTB[v1];"
            f"[v0][v1]xfade=transition=fade:duration={fade:.3f}:offset={offset:.3f},format=yuv420p[v]"
        )
    else:
        filter_complex = (
            f"[0:v]fps={fps},format=yuv420p[v0];"
            f"[1:v]fps={fps},format=yuv420p[v1];"
            "[v0][v1]concat=n=2:v=1:a=0,format=yuv420p[v]"
        )
    command = [
        ffmpeg,
        "-nostdin",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(departure_clip),
        "-i",
        str(arrival_clip),
        "-filter_complex",
        filter_complex,
        "-map",
        "[v]",
        "-an",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-profile:v",
        "main",
        "-preset",
        "fast",
        "-crf",
        "22",
        "-movflags",
        "+faststart",
        "-f",
        "mp4",
        str(partial),
    ]
    try:
        subprocess.run(command, check=True, capture_output=True, timeout=300)
        if not partial.is_file() or partial.stat().st_size == 0:
            raise MediaError(f"ffmpeg wrote an empty pair clip for {output}")
        partial.replace(output)
    except (OSError, subprocess.SubprocessError, MediaError) as err:
        partial.unlink(missing_ok=True)
        raise MediaError(f"failed to join transition {output}: {err}") from err
    return output, probe_duration(output)


def build_studio_pack(
    output_dir: str | Path,
    *,
    rooms: list[str] | str | None = None,
    version: str | None = None,
    media_worker=None,
    width: int = STUDIO_WIDTH,
    height: int = STUDIO_HEIGHT,
    fps: int = STUDIO_FPS,
    blocks: int = 3,
    crossfade: float = STUDIO_CROSSFADE_SEC,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Build stills, ABot-World walks, ordered room-pair MP4s, and versioned manifest."""
    selected = parse_room_selection(rooms)
    root = Path(output_dir)
    root.mkdir(parents=True, exist_ok=True)
    owned_worker = media_worker is None
    worker = media_worker if media_worker is not None else QvacMediaWorker()
    if owned_worker:
        worker.start()
    try:
        stills = generate_studio_stills(
            worker, selected, root, width=width, height=height, timeout=timeout
        )
        worker.request({"op": "release", "family": "image"}, timeout=timeout)
        walks = generate_room_walks(
            worker, selected, stills, root, width=width, height=height, blocks=blocks, timeout=timeout
        )
        worker.request({"op": "release", "family": "world"}, timeout=timeout)
    finally:
        if owned_worker:
            worker.close()

    raw_dir = root / "clips" / "raw"
    pairs_dir = root / "pairs"
    departures: dict[str, Path] = {}
    arrivals: dict[str, Path] = {}
    for room in selected:
        departures[room] = encode_room_clip(
            walks[room]["departure"],
            raw_dir / f"{room}-depart.mp4",
            reverse=False,
            width=width,
            height=height,
            fps=fps,
        )
        arrivals[room] = encode_room_clip(
            walks[room]["backward"],
            raw_dir / f"{room}-arrive.mp4",
            reverse=True,
            end_still=stills[room]["png"],
            width=width,
            height=height,
            fps=fps,
        )

    transitions: dict[str, dict[str, Any]] = {}
    durations: list[float] = []
    digest = hashlib.sha256()
    for source_room in selected:
        for dest_room in selected:
            if source_room == dest_room:
                continue
            pair_name = f"{source_room}-to-{dest_room}.mp4"
            pair_path = pairs_dir / pair_name
            _, duration = join_transition_pair(
                departures[source_room],
                arrivals[dest_room],
                pair_path,
                crossfade=crossfade,
                fps=fps,
            )
            durations.append(duration)
            digest.update(sha256_file(pair_path).encode("ascii"))
            transitions[f"{source_room}->{dest_room}"] = {
                "from": source_room,
                "to": dest_room,
                "video": f"pairs/{pair_name}",
                "still": f"stills/{stills[dest_room]['web'].name}",
                "duration": duration,
            }

    pack_version = version or f"studio-{datetime.now(UTC).strftime('%Y%m%d')}-{digest.hexdigest()[:8]}"
    rooms_meta = {
        room: {
            "name": STUDIO_ROOMS[room]["name"],
            "still": f"stills/{stills[room]['web'].name}",
        }
        for room in selected
    }
    manifest = {
        "version": pack_version,
        "generatedAt": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "fps": fps,
        "width": width,
        "height": height,
        "defaultDuration": round(sum(durations) / len(durations), 3) if durations else 0.0,
        "rooms": rooms_meta,
        "transitions": transitions,
    }
    manifest_path = root / "manifest.json"
    tmp = manifest_path.with_suffix(".json.part")
    tmp.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    tmp.replace(manifest_path)
    return manifest


class StudioPublisher:
    """Publishes a studio pack into permanent ``keep/studio/<version>/`` storage."""

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        timeout: float = 120.0,
        transport=None,
    ):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout
        self.transport = transport

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"}

    def _upload_file(self, client: httpx.Client, version: str, rel_path: str, local_path: Path) -> str:
        if not local_path.is_file():
            raise PublishError(f"missing studio asset: {local_path}")
        size = local_path.stat().st_size
        digest = sha256_file(local_path)
        upload_url = f"{self.base_url}/api/studio/media/{version}/{rel_path}"
        with local_path.open("rb") as fh:
            response = client.put(
                upload_url,
                content=fh,
                headers={
                    **self._headers(),
                    "Content-Type": media_type(local_path.name),
                    "Content-Length": str(size),
                    "X-Content-SHA256": digest,
                },
            )
        if response.status_code not in (200, 201):
            raise PublishError(f"studio upload {upload_url} failed ({response.status_code}): {response.text[:200]}")
        public_url = response.json()["url"]
        check = client.head(public_url, params={"verify": digest[:12]})
        if check.status_code != 200 or int(check.headers.get("Content-Length", "-1")) != size:
            raise PublishError(f"studio verification failed for {public_url} ({check.status_code})")
        return public_url

    def publish(self, pack_dir: str | Path, *, version: str | None = None) -> dict[str, Any]:
        root = Path(pack_dir)
        manifest_path = root / "manifest.json"
        if not manifest_path.is_file():
            raise PublishError(f"missing studio manifest: {manifest_path}")
        local_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        pack_version = version or local_manifest["version"]
        remote_manifest = json.loads(json.dumps(local_manifest))
        remote_manifest["version"] = pack_version

        uploaded: dict[str, str] = {}
        with httpx.Client(timeout=self.timeout, transport=self.transport) as client:
            for info in remote_manifest.get("rooms", {}).values():
                rel = info["still"]
                if rel not in uploaded:
                    uploaded[rel] = self._upload_file(client, pack_version, rel, root / rel)
                info["still"] = uploaded[rel]
            for item in remote_manifest.get("transitions", {}).values():
                for field in ("video", "still"):
                    rel = item.get(field)
                    if not rel:
                        continue
                    if rel not in uploaded:
                        uploaded[rel] = self._upload_file(client, pack_version, rel, root / rel)
                    item[field] = uploaded[rel]
            response = client.put(
                f"{self.base_url}/api/studio/manifest",
                json=remote_manifest,
                headers=self._headers(),
            )
            if response.status_code not in (200, 201):
                raise PublishError(
                    f"studio manifest publish failed ({response.status_code}): {response.text[:200]}"
                )
        return remote_manifest
