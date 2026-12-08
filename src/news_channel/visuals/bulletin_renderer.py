from __future__ import annotations

import logging
import shutil
import subprocess
from pathlib import Path
from typing import Any

from news_channel.models import BulletinScript, StoryTiming

log = logging.getLogger(__name__)


def _escape_drawtext(value: str) -> str:
    # Commas split an ffmpeg filtergraph even inside drawtext quotes.
    return (
        value.replace("\\", "\\\\")
        .replace(":", "\\:")
        .replace("'", "\\'")
        .replace("%", "\\%")
        .replace(",", "\\,")
        .replace(";", "\\;")
    )


def _fontfile() -> str:
    for candidate in (
        "/System/Library/Fonts/Supplemental/Arial.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    ):
        if Path(candidate).is_file():
            return _escape_drawtext(candidate)
    return ""


def _still_from_path(visuals: dict[str, Any]) -> Path:
    loop = Path(visuals.get("anchor_loop_path", "assets/anchor/idle_loop.mp4"))
    if loop.is_file():
        return loop
    still = Path(visuals.get("anchor_still_path", "assets/anchor/still.png"))
    if still.is_file():
        return still
    placeholder = Path("assets/anchor/placeholder.png")
    placeholder.parent.mkdir(parents=True, exist_ok=True)
    if not placeholder.is_file():
        # 1x1 png
        placeholder.write_bytes(
            bytes.fromhex(
                "89504e470d0a1a0a0000000d4948445200000001000000010802000000907753"
                "de0000000c4944415408d763f8ffff3f0005fe02fe0dc59c7c0000000049454e44ae426082"
            )
        )
    return placeholder


def _room_lookup(cfg: dict[str, Any]) -> dict[str, dict]:
    return {str(room.get("id")): room for room in (cfg.get("rooms") or [])}


def _wrap_read(text: str, columns: int) -> str:
    words = text.split()
    lines: list[str] = []
    current = ""
    for word in words:
        nxt = f"{current} {word}".strip()
        if current and len(nxt) > columns:
            lines.append(current)
            current = word
        else:
            current = nxt
    if current:
        lines.append(current)
    return "\n".join(lines)


def _render_wheel(
    script: BulletinScript,
    timings: list[StoryTiming],
    audio_duration: float,
    output: Path,
    cfg: dict[str, Any],
) -> Path:
    """Phone frame: the anchor's head fills the top half, the words they are reading scroll below."""
    visuals = cfg.get("visuals", {})
    w = int(visuals.get("width", 1080))
    h = int(visuals.get("height", 1920))
    output.parent.mkdir(parents=True, exist_ok=True)
    cards = output.parent / "cards"
    cards.mkdir(parents=True, exist_ok=True)
    font = _fontfile()
    font_opt = f":fontfile='{font}'" if font else ""
    rooms = _room_lookup(cfg)
    top_h = h // 2
    font_size = max(22, int(w / 16))
    columns = max(16, int((w * 0.86) / (font_size * 0.55)))

    def textfile(name: str, text: str) -> str:
        path = cards / name
        path.write_text(text, encoding="utf-8")
        return str(path)

    filters: list[str] = [
        (
            f"[0:v]scale={w}:{h},format=yuv420p,"
            f"drawbox=x=0:y={top_h}:w={w}:h={h - top_h}:color=0x101014:t=fill[base]"
        )
    ]
    still_inputs: list[str] = []
    still_index: dict[str, int] = {}
    for room in cfg.get("rooms") or []:
        still = str(room.get("still") or "")
        if still and Path(still).is_file() and still not in still_index:
            still_index[still] = len(still_inputs) + 1
            still_inputs.append(still)
    split_counts = {path: 0 for path in still_index}
    for seg in script.segments:
        still = str(rooms.get(seg.room_id, {}).get("still") or "")
        if still in split_counts:
            split_counts[still] += 1
    for path, count in split_counts.items():
        if count > 1:
            pads = "".join(f"[still{still_index[path]}_{n}]" for n in range(count))
            filters.append(f"[{still_index[path]}:v]split={count}{pads}")
    used_split = {path: 0 for path in still_index}
    last = "base"
    for idx, seg in enumerate(script.segments):
        timing = next((t for t in timings if t.story_id == seg.story_id), None)
        if not timing:
            continue
        en = f"between(t\\,{timing.start_sec:.3f}\\,{timing.end_sec:.3f})"
        span = max(0.2, timing.end_sec - timing.start_sec)
        room = rooms.get(seg.room_id, {})
        spoken = textfile(f"read{idx}.txt", _wrap_read(seg.spoken, columns))
        label = textfile(f"room{idx}.txt", f"{seg.room_name}  ·  {seg.anchor}".strip(" ·"))
        out = f"v{idx}"
        faced = last
        still = str(room.get("still") or "")
        if still in still_index:
            n = used_split[still]
            used_split[still] = n + 1
            pad = f"still{still_index[still]}_{n}" if split_counts[still] > 1 else f"{still_index[still]}:v"
            filters.append(
                f"[{pad}]scale={w}:{top_h}:force_original_aspect_ratio=increase,"
                f"crop={w}:{top_h}:(iw-{w})/2:0[head{idx}]"
            )
            filters.append(f"[{last}][head{idx}]overlay=0:0:enable='{en}'[faced{idx}]")
            faced = f"faced{idx}"
        # Draw the read on a crop of the lower half so the scroll is clipped there.
        bottom_h = h - top_h
        label_space = max(36, font_size // 2 + 28)
        visible = bottom_h - label_space - 24
        scroll = (
            f"y={label_space}-(t-{timing.start_sec:.3f})/{span:.3f}*max(text_h-{visible}\\,0)"
        )
        filters.append(f"[{faced}]split[full{idx}][cut{idx}]")
        filters.append(f"[cut{idx}]crop={w}:{bottom_h}:0:{top_h}[lower{idx}]")
        filters.append(
            f"[lower{idx}]drawtext=textfile='{label}':x=48:y=16:fontsize={max(16, font_size // 2)}:"
            f"fontcolor=0x8FB4D6{font_opt}:enable='{en}'[tagged{idx}]"
        )
        filters.append(
            f"[tagged{idx}]drawtext=textfile='{spoken}':x=48:{scroll}:fontsize={font_size}:"
            f"fontcolor=white:line_spacing=12{font_opt}:enable='{en}'[read{idx}]"
        )
        filters.append(f"[full{idx}][read{idx}]overlay=0:{top_h}:enable='{en}'[{out}]")
        last = out

    filters.append(f"[{last}]null[vout]")
    cmd = [
        "ffmpeg",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"color=c=0x0e1420:s={w}x{h}:d={audio_duration}",
        *[arg for path in still_inputs for arg in ("-loop", "1", "-i", path)],
        "-filter_complex",
        ";".join(filters),
        "-map",
        "[vout]",
        "-t",
        str(audio_duration),
        "-c:v",
        cfg.get("encode", {}).get("video_codec", "libx264"),
        "-preset",
        cfg.get("encode", {}).get("preset", "veryfast"),
        "-crf",
        str(cfg.get("encode", {}).get("crf", 23)),
        "-an",
        str(output),
    ]
    proc = subprocess.run(cmd, check=False, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg wheel failed ({proc.returncode}): {(proc.stderr or '')[-2000:]}")
    log.info("Rendered wheel %s", output)
    return output


def render_primary_visual(
    script: BulletinScript,
    timings: list[StoryTiming],
    audio_duration: float,
    output: Path,
    cfg: dict[str, Any],
) -> Path:
    """FFmpeg composite: anchor loop/still, headline cards, ticker, lower-thirds."""
    if shutil.which("ffmpeg") is None:
        raise RuntimeError("ffmpeg required for visuals")
    if any(seg.room_id for seg in script.segments):
        return _render_wheel(script, timings, audio_duration, output, cfg)

    visuals = cfg.get("visuals", {})
    w = int(visuals.get("width", 1920))
    h = int(visuals.get("height", 1080))
    source = _still_from_path(visuals)
    output.parent.mkdir(parents=True, exist_ok=True)
    cards = output.parent / "cards"
    cards.mkdir(parents=True, exist_ok=True)
    font = _fontfile()
    font_opt = f":fontfile='{font}'" if font else ""

    def textfile(name: str, text: str) -> str:
        path = cards / name
        path.write_text(text.replace("\n", " "), encoding="utf-8")
        return str(path)

    filters: list[str] = []
    if source.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}:
        base = f"[0:v]scale={w}:{h},format=yuv420p[base]"
        input_args = ["-loop", "1", "-i", str(source)]
    else:
        base = f"[0:v]scale={w}:{h},format=yuv420p[base]"
        input_args = ["-stream_loop", "-1", "-i", str(source)]

    last = "base"
    for idx, seg in enumerate(script.segments):
        timing = next((t for t in timings if t.story_id == seg.story_id), None)
        if not timing:
            continue
        en = f"between(t\\,{timing.start_sec:.3f}\\,{timing.end_sec:.3f})"
        headline = textfile(f"h{idx}.txt", seg.headline[:100])
        caption = textfile(f"c{idx}.txt", seg.caption[:80])
        out = f"v{idx}"
        filters.append(
            f"[{last}]drawbox=x=80:y={h - 220}:w={w - 160}:h=120:color=black@0.55:t=fill:"
            f"enable='{en}'[box{idx}]"
        )
        filters.append(
            f"[box{idx}]drawtext=textfile='{headline}':x=100:y={h - 200}:fontsize=36:"
            f"fontcolor=white{font_opt}:enable='{en}'[h{idx}]"
        )
        filters.append(
            f"[h{idx}]drawtext=textfile='{caption}':x=100:y={h - 140}:fontsize=28:"
            f"fontcolor=0xCCCCCC{font_opt}:enable='{en}'[{out}]"
        )
        last = out

    ticker = textfile(
        "ticker.txt",
        "  •  ".join(s.headline[:60] for s in script.segments)[:500],
    )
    brand = textfile("brand.txt", str(visuals.get("brand_name", "News")))
    filters.append(
        f"[{last}]drawtext=textfile='{ticker}':x=w-mod(t*120\\,w+tw):y=40:fontsize=30:"
        f"fontcolor=0x99DDFF{font_opt}[vtick]"
    )
    filters.append(
        f"[vtick]drawtext=textfile='{brand}':x=80:y={h - 60}:fontsize=34:fontcolor=white{font_opt}[vout]"
    )
    filter_complex = ";".join([base, *filters])

    cmd = [
        "ffmpeg",
        "-y",
        *input_args,
        "-t",
        str(audio_duration),
        "-filter_complex",
        filter_complex,
        "-map",
        "[vout]",
        "-c:v",
        cfg.get("encode", {}).get("video_codec", "libx264"),
        "-preset",
        cfg.get("encode", {}).get("preset", "veryfast"),
        "-crf",
        str(cfg.get("encode", {}).get("crf", 23)),
        "-an",
        str(output),
    ]
    proc = subprocess.run(cmd, check=False, capture_output=True, text=True)
    if proc.returncode != 0:
        tail = (proc.stderr or "")[-2000:]
        raise RuntimeError(f"ffmpeg visual failed ({proc.returncode}): {tail}")
    log.info("Rendered primary visual %s", output)
    return output