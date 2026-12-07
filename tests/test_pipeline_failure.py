from pathlib import Path

from news_channel.pipeline import run_hourly


def test_failed_run_does_not_overwrite_current(tmp_path: Path, monkeypatch):
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        """
news_pulse:
  base_url: "https://example.test"
  prefer_json: true
ingest:
  story_count_min: 5
  story_count_max: 8
  topics: [ai]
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
  anchor_still_path: "assets/anchor/placeholder.png"
paths:
  work_dir: "output/work"
  bulletins_dir: "output/bulletins"
  logs_dir: "output/logs"
stream:
  bulletin_current_dir: "output/current"
clips:
  enabled: false
""",
        encoding="utf-8",
    )

    current = tmp_path / "output" / "current"
    current.mkdir(parents=True)
    marker = current / "bulletin.mp4"
    marker.write_bytes(b"KEEP")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("OPENAI_API_KEY", "")

    def empty_stories(*_a, **_k):
        return []

    monkeypatch.setattr("news_channel.pipeline.fetch_ranked_stories", empty_stories)

    res = run_hourly(cfg, promote=True, dry_run=False)
    assert res["ok"] is False
    assert marker.read_bytes() == b"KEEP"