import json
import shutil
import subprocess
from pathlib import Path

import pytest

from news_channel.models import PulseStory
from news_channel.pipeline import run_hourly

FIXTURE = Path(__file__).parent / "fixtures" / "stories.json"


def _stories() -> list[PulseStory]:
    rows = json.loads(FIXTURE.read_text(encoding="utf-8"))
    return [
        PulseStory(
            id=row["id"],
            headline=row["headline"],
            summary=row["summary"],
            source_name=row["source_name"],
            source_url=row["source_url"],
            topics=row["topics"],
        )
        for row in rows
    ]


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is required")
def test_pipeline_encodes_and_promotes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        """
news_pulse:
  base_url: "https://example.test"
  prefer_json: true
ingest:
  story_count_min: 5
  story_count_max: 8
  topics: [world-news]
  seen_store_path: "data/seen.json"
translate:
  languages:
    - { code: en, primary: true }
script:
  llm: { model: gpt-4o-mini, api_key_env: OPENAI_API_KEY }
tts:
  sample_rate: 24000
  voices:
    en: { engine: mock }
visuals:
  width: 640
  height: 360
  waveform: false
  brand_name: "Alice News"
  anchor_still_path: "assets/anchor/still.jpg"
encode:
  preset: ultrafast
  crf: 30
clips:
  enabled: true
  width: 360
  height: 640
  output_dir: "output/clips"
stream:
  bulletin_current_dir: "output/current"
  output_dir: "output/hls"
  hls_audio_groups: true
  segment_duration_sec: 2
paths:
  work_dir: "output/work"
  bulletins_dir: "output/bulletins"
  logs_dir: "output/logs"
""",
        encoding="utf-8",
    )
    still = tmp_path / "assets" / "anchor"
    still.mkdir(parents=True)
    # Solid JPEG large enough for scale. ffmpeg can read the repo still if present;
    # otherwise a generated color frame written here.
    repo_still = Path(__file__).resolve().parents[1] / "assets" / "anchor" / "still.jpg"
    if repo_still.is_file():
        (still / "still.jpg").write_bytes(repo_still.read_bytes())
    else:
        subprocess_jpeg = still / "still.jpg"
        import subprocess

        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "color=c=0x1a2744:s=640x360",
                "-frames:v",
                "1",
                str(subprocess_jpeg),
            ],
            check=True,
            capture_output=True,
        )

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr("news_channel.pipeline.fetch_ranked_stories", lambda *_a, **_k: _stories())

    result = run_hourly(cfg, promote=True)
    assert result["ok"] is True, result.get("error")

    current = tmp_path / "output" / "current"
    bulletin = current / "bulletin.mp4"
    assert bulletin.is_file() and bulletin.stat().st_size > 1000
    manifest = json.loads((current / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["bulletin_id"] == result["bulletin_id"]
    assert Path(manifest["master"]).is_file()
    master = Path(manifest["master"]).read_text(encoding="utf-8")
    assert "#EXTM3U" in master
    clips = list((tmp_path / "output" / "clips").rglob("*.ts"))
    assert len(clips) == 5
    assert list((tmp_path / "output" / "clips").rglob("*.mp4")) == []


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is required")
def test_wheel_switches_rooms(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        """
news_pulse:
  base_url: "https://example.test"
  prefer_json: true
ingest:
  stories_per_room: 2
  seen_store_path: "data/seen.json"
translate:
  languages:
    - { code: en, primary: true }
tts:
  sample_rate: 24000
  voices:
    en: { engine: mock }
visuals:
  width: 360
  height: 640
  brand_name: "Alice News"
encode:
  preset: ultrafast
  crf: 30
clips:
  enabled: false
stream:
  bulletin_current_dir: "output/current"
  hls_audio_groups: false
paths:
  work_dir: "output/work"
  bulletins_dir: "output/bulletins"
  logs_dir: "output/logs"
rooms:
  - { id: desk, name: Desk, anchor: Alice, role: desk, pulses: [top-20], color: "0x142033" }
  - { id: world, name: World, anchor: Lena, role: room, pulses: [world-news], color: "0x1C3048" }
""",
        encoding="utf-8",
    )
    desk = Path(__file__).resolve().parents[1] / "assets" / "rooms" / "desk.jpg"
    world = Path(__file__).resolve().parents[1] / "assets" / "rooms" / "world.jpg"
    if desk.is_file() and world.is_file():
        text = cfg.read_text(encoding="utf-8")
        text = text.replace(
            "pulses: [top-20], color: \"0x142033\" }",
            f'pulses: [top-20], color: "0x142033", still: "{desk}" }}',
        )
        text = text.replace(
            "pulses: [world-news], color: \"0x1C3048\" }",
            f'pulses: [world-news], color: "0x1C3048", still: "{world}" }}',
        )
        cfg.write_text(text, encoding="utf-8")
    stories = [
        PulseStory(
            id="w",
            headline="Talks resume",
            summary="Markets rose.",
            source_name="AP",
            source_url="https://ex/w",
            topics=["world-news"],
        ),
        PulseStory(
            id="t",
            headline="Talks resume",
            summary="Markets rose.",
            source_name="AP",
            source_url="https://ex/w",
            topics=["top-20"],
            engagement_score=5,
        ),
    ]
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr("news_channel.pipeline.fetch_unseen_stories", lambda *_a, **_k: stories)
    result = run_hourly(cfg, promote=True)
    assert result["ok"] is True, result.get("error")
    script = json.loads(next((tmp_path / "output" / "bulletins").rglob("script_en.json")).read_text())
    assert any(seg["room_id"] == "world" and seg["kind"] == "story" for seg in script["segments"])
    assert any(seg["kind"] == "referral" for seg in script["segments"])
    probe = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-show_entries",
            "stream=width,height",
            "-of",
            "csv=p=0",
            str(tmp_path / "output" / "current" / "bulletin.mp4"),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    width, height = probe.stdout.strip().split(",")
    assert int(height) > int(width)
