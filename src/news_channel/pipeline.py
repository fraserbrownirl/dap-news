from __future__ import annotations

import json
import logging
import shutil
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from news_channel.clips.shorts import render_story_clips
from news_channel.config import ensure_dirs, load_config, project_paths
from news_channel.distribute.enqueue import enqueue_clips_safely
from news_channel.encode.captions import write_webvtt
from news_channel.encode.mux import mux_multilingual_bulletin
from news_channel.ingest.news_pulse import fetch_ranked_stories, fetch_unseen_stories
from news_channel.ingest.seen_store import SeenStore
from news_channel.media.settle import settle_rendered
from news_channel.models import LanguageTrack
from news_channel.rundown import build_wheel
from news_channel.script.writer import write_bulletin_script
from news_channel.stream.air import promote_bulletin
from news_channel.translate.translator import translate_all
from news_channel.tts.router import synthesize_bulletin
from news_channel.visuals.bulletin_renderer import render_primary_visual

log = logging.getLogger(__name__)


def run_hourly(
    config_path: str | Path | None = None,
    *,
    dry_run: bool = False,
    promote: bool = True,
) -> dict[str, Any]:
    cfg = load_config(config_path)
    paths = project_paths(cfg)
    ensure_dirs(paths["work"], paths["bulletins"], paths["logs"], paths["current"], paths["hls"])

    bulletin_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%MZ") + "-" + uuid.uuid4().hex[:8]
    artifact_dir = paths["bulletins"] / bulletin_id
    work_dir = paths["work"] / bulletin_id
    artifact_dir.mkdir(parents=True, exist_ok=True)
    work_dir.mkdir(parents=True, exist_ok=True)

    result: dict[str, Any] = {"bulletin_id": bulletin_id, "ok": False}

    try:
        seen = SeenStore(paths["seen"], int(cfg.get("ingest", {}).get("seen_retention_days", 14)))
        primary_lang = next(
            (
                str(x.get("code"))
                for x in (cfg.get("translate", {}).get("languages") or [])
                if x.get("primary")
            ),
            "en",
        )
        aired_keys: list[str] = []
        if cfg.get("rooms"):
            stories = fetch_unseen_stories(cfg, seen)
            primary_script, aired_keys = build_wheel(stories, cfg, language=primary_lang)
            if not any(seg.kind == "story" for seg in primary_script.segments):
                raise RuntimeError("No fresh stories for the wheel")
        else:
            stories = fetch_ranked_stories(cfg, seen)
            if len(stories) < int(cfg.get("ingest", {}).get("story_count_min", 5)):
                raise RuntimeError(f"Not enough fresh stories: {len(stories)}")
            primary_script = write_bulletin_script(stories, cfg, language=primary_lang)
            aired_keys = [s.dedupe_key for s in stories]
        scripts = translate_all(primary_script, cfg)

        script_paths: dict[str, str] = {}
        for lang, script in scripts.items():
            p = artifact_dir / f"script_{lang}.json"
            p.write_text(json.dumps(script.to_json(), indent=2), encoding="utf-8")
            script_paths[lang] = str(p)

        # Primary language drives visuals timing.
        audio_primary, duration, timings = synthesize_bulletin(primary_script, work_dir, cfg)
        intro_end = timings[0].start_sec if timings else duration * 0.1
        outro_start = timings[-1].end_sec if timings else duration * 0.9

        video_only = render_primary_visual(
            primary_script,
            timings,
            duration,
            work_dir / "video_only.mp4",
            cfg,
        )

        tracks: list[LanguageTrack] = []
        for lang, script in scripts.items():
            if lang == primary_lang:
                audio_path = audio_primary
                lang_timings = timings
            else:
                audio_path, _, lang_timings = synthesize_bulletin(script, work_dir, cfg)

            vtt = artifact_dir / f"captions_{lang}.vtt"
            write_webvtt(
                script,
                lang_timings,
                vtt,
                intro_end=intro_end,
                outro_start=outro_start,
            )
            tracks.append(
                LanguageTrack(
                    language=lang,
                    audio_path=str(audio_path),
                    subtitle_path=str(vtt),
                )
            )

        bulletin_mp4 = artifact_dir / "bulletin.mp4"
        hls_staging = artifact_dir / "hls"
        artifact = mux_multilingual_bulletin(
            bulletin_id=bulletin_id,
            primary_video=video_only,
            tracks=tracks,
            timings=timings,
            script_paths=script_paths,
            duration=duration,
            output_mp4=bulletin_mp4,
            hls_dir=hls_staging,
            cfg=cfg,
        )

        enqueued = 0
        if cfg.get("clips", {}).get("enabled", True):
            rendered = render_story_clips(
                bulletin_mp4=bulletin_mp4,
                scripts=scripts,
                timings=timings,
                bulletin_id=bulletin_id,
                cfg=cfg,
            )
            try:
                locations = settle_rendered(rendered, cfg)
            except Exception:
                log.exception("clip settle failed")
                locations = {}
            enqueued = enqueue_clips_safely(
                scripts=scripts,
                bulletin_id=bulletin_id,
                scores={s.id: s.engagement_score for s in stories},
                source_urls={s.id: s.source_url for s in stories},
                cfg=cfg,
                locations=locations,
            )

        seen.mark_many(aired_keys)
        (artifact_dir / "artifact.json").write_text(
            json.dumps(
                {
                    "bulletin_id": artifact.bulletin_id,
                    "duration_sec": artifact.duration_sec,
                    "video_path": artifact.video_path,
                    "master_path": artifact.master_path,
                },
                indent=2,
            ),
            encoding="utf-8",
        )

        if promote and not dry_run:
            promote_bulletin(artifact_dir, paths["current"], bulletin_id=bulletin_id)

        result.update(
            {
                "ok": True,
                "artifact": str(artifact_dir),
                "duration_sec": duration,
                "clips_enqueued": enqueued,
            }
        )
        return result

    except Exception as exc:
        log.exception("Bulletin run failed: %s", exc)
        failed = paths["logs"] / f"failed_{bulletin_id}.log"
        failed.write_text(str(exc), encoding="utf-8")
        # Leave output/current untouched — stream keeps last good bulletin.
        result["error"] = str(exc)
        return result
    finally:
        if shutil.which("rm"):
            shutil.rmtree(work_dir, ignore_errors=True)