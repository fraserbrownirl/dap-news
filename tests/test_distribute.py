import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from news_channel.cli import main
from news_channel.distribute.drain import drain
from news_channel.distribute.enqueue import enqueue_clips_safely, enqueue_rendered
from news_channel.distribute.plan import load_distribution, plan_posts
from news_channel.distribute.posters import (
    DAILY_CAP,
    MONTHLY_LIMIT,
    PosterError,
    RecordingPoster,
    UploadPostPoster,
    parse_upload_response,
    upload_form,
)
from news_channel.distribute.records import Budget, Channel, Clip, Post, SubmitJob
from news_channel.distribute.store import ClipQueue
from news_channel.models import BulletinScript, ScriptSegment

NOW = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
FIXTURES = Path(__file__).parent / "fixtures"


def _clip(story: str, engagement: float, lang: str = "en", when: datetime | None = None) -> Clip:
    moment = (when or NOW).isoformat()
    return Clip(
        id=f"b:{story}:{lang}",
        bulletin_id="b",
        story_id=story,
        language=lang,
        path=f"clips/{story}_{lang}.mp4",
        headline=story,
        caption=story,
        source_url=f"https://x.com/{story}",
        engagement=engagement,
        enqueued_at=moment,
    )


def _channel(name: str, cap: int, platform: str | None = None) -> Channel:
    return Channel(
        id=name,
        platform=platform or name,
        language="en",
        window_sec=86400,
        window_cap=cap,
    )


def test_higher_cap_channel_receives_more():
    clips = [_clip(f"s{i}", 100 - i) for i in range(12)]
    plan = plan_posts(
        [_channel("x", 10, "x"), _channel("tiktok", 15, "tiktok")],
        {},
        clips,
        [],
        NOW,
    )
    by_channel = {}
    for assignment in plan.assignments:
        by_channel[assignment.channel_id] = by_channel.get(assignment.channel_id, 0) + 1
    assert by_channel == {"x": 10, "tiktok": 12}


def test_rolling_day_stops_when_full_and_ignores_older_posts():
    full = [
        Post(
            clip_id=f"old{i}",
            story_id=f"old{i}",
            channel_id="tiktok",
            budget_id="",
            posted_at=(NOW - timedelta(hours=1)).isoformat(),
            target_date="2026-12-04",
            ok=True,
        )
        for i in range(15)
    ]
    plan = plan_posts([_channel("tiktok", 15)], {}, [_clip("fresh", 9)], full, NOW)
    assert plan.assignments == []
    assert plan.reasons["tiktok"] == "cap_full"

    aged = [
        Post(
            clip_id="old",
            story_id="old",
            channel_id="tiktok",
            budget_id="",
            posted_at=(NOW - timedelta(hours=25)).isoformat(),
            target_date="2026-12-03",
            ok=True,
        )
    ]
    open_plan = plan_posts([_channel("tiktok", 15)], {}, [_clip("fresh", 9)], aged, NOW)
    assert [item.story_id for item in open_plan.assignments] == ["fresh"]


def test_language_and_repeat_story_are_skipped():
    clips = [_clip("en-story", 5), _clip("es-story", 9, lang="es")]
    plan = plan_posts([_channel("x", 10, "x")], {}, clips, [], NOW)
    assert [item.story_id for item in plan.assignments] == ["en-story"]

    posted = [
        Post(
            clip_id="b:en-story:en",
            story_id="en-story",
            channel_id="x",
            budget_id="",
            posted_at=NOW.isoformat(),
            target_date="2026-12-04",
            ok=True,
        )
    ]
    again = plan_posts(
        [_channel("x", 10, "x")],
        {},
        [_clip("en-story", 5), _clip("other", 1)],
        posted,
        NOW,
    )
    assert [item.story_id for item in again.assignments] == ["other"]


def test_unset_cap_posts_nothing():
    plan = plan_posts(
        [Channel(id="linkedin", platform="linkedin", language="en")],
        {},
        [_clip("s", 1)],
        [],
        NOW,
    )
    assert plan.assignments == []
    assert plan.reasons["linkedin"] == "cap_unknown"


def test_shared_budget_is_split_across_channels():
    budgets = {"app": Budget(id="app", cap=3, kind="rolling", window_sec=86400)}
    channels = [
        Channel(
            id="x-a",
            platform="x",
            language="en",
            window_sec=900,
            window_cap=2,
            budget_id="app",
        ),
        Channel(
            id="x-b",
            platform="x",
            language="en",
            window_sec=900,
            window_cap=2,
            budget_id="app",
        ),
    ]
    clips = [_clip(f"s{i}", 10 - i) for i in range(5)]
    plan = plan_posts(channels, budgets, clips, [], NOW)
    counts = {}
    for assignment in plan.assignments:
        counts[assignment.channel_id] = counts.get(assignment.channel_id, 0) + 1
    assert counts == {"x-a": 2, "x-b": 1}


def test_negative_cap_is_rejected():
    with pytest.raises(ValueError):
        load_distribution({"distribute": {"channels": [{"id": "x", "daily_cap": -1}]}})


def test_enqueue_keeps_story_clips_and_is_idempotent(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    bulletin = "b1"
    folder = tmp_path / "output" / "clips" / bulletin
    folder.mkdir(parents=True)
    (folder / "s1_en_9x16.mp4").write_bytes(b"x")
    script = BulletinScript(
        language="en",
        intro="",
        outro="",
        segments=[
            ScriptSegment(
                headline="Hello",
                spoken="",
                caption="Hello",
                source="",
                story_id="s1",
                kind="story",
            ),
            ScriptSegment(
                headline="Desk",
                spoken="",
                caption="",
                source="",
                story_id="handoff-desk",
                kind="handoff",
            ),
        ],
    )
    cfg = {
        "distribute": {"enabled": True, "queue_path": "data/q.json"},
        "clips": {"output_dir": "output/clips"},
    }
    kwargs = {
        "scripts": {"en": script},
        "bulletin_id": bulletin,
        "scores": {"s1": 4.0},
        "source_urls": {"s1": "https://x.com/a"},
        "cfg": cfg,
        "now": NOW,
    }
    assert enqueue_rendered(**kwargs) == 1
    assert enqueue_rendered(**kwargs) == 0
    queued = ClipQueue(tmp_path / "data" / "q.json").all()
    assert [clip.story_id for clip in queued] == ["s1"]
    assert queued[0].source_url == "https://x.com/a"
    assert queued[0].engagement == 4.0


def test_enqueue_failure_does_not_raise(monkeypatch):
    def boom(**_kwargs):
        raise RuntimeError("disk")

    monkeypatch.setattr("news_channel.distribute.enqueue.enqueue_rendered", boom)
    assert (
        enqueue_clips_safely(
            scripts={},
            bulletin_id="b",
            scores={},
            source_urls={},
            cfg={"distribute": {"enabled": True}},
        )
        == 0
    )


def test_documented_upload_response_and_daily_cap():
    # Bodies copied from https://docs.upload-post.com/api/upload-video
    # and https://docs.upload-post.com/guides/limit-of-uploads
    sync = json.loads((FIXTURES / "upload_post_sync_response.json").read_text(encoding="utf-8"))
    receipt = parse_upload_response(200, sync)
    assert receipt.ok is True
    assert receipt.external_id == "https://instagram.com/p/..."

    cap = json.loads((FIXTURES / "upload_post_daily_cap.json").read_text(encoding="utf-8"))
    with pytest.raises(PosterError) as caught:
        parse_upload_response(429, cap)
    assert caught.value.code == DAILY_CAP

    monthly = {"success": False, "message": "This upload would exceed your monthly limit."}
    with pytest.raises(PosterError) as monthly_caught:
        parse_upload_response(429, monthly)
    assert monthly_caught.value.code == MONTHLY_LIMIT


def test_unconnected_platform_is_not_a_success():
    body = {
        "success": True,
        "results": {
            "linkedin": {
                "success": False,
                "skipped": True,
                "skip_reason": "profile_platform_not_configured",
                "error_code": "profile_platform_mapping_invalid",
            }
        },
    }
    with pytest.raises(PosterError) as caught:
        parse_upload_response(200, body)
    assert caught.value.code == "profile_platform_mapping_invalid"


def test_upload_form_matches_platform_fields():
    job = SubmitJob(
        channel_id="youtube-en",
        platform="youtube",
        clip_id="b:s:en",
        story_id="s",
        headline="H" * 140,
        caption="c",
        source_url="https://x.com/s",
        target_date="2026-12-04",
        path="clip.mp4",
        profile="alice",
    )
    fields = upload_form(job)
    assert fields["platform[]"] == "youtube"
    assert fields["is_ai_generated"] == "true"
    assert len(fields["youtube_title"]) == 100
    assert "https://x.com/s" in fields["description"]

    job.platform = "tiktok"
    job.channel_id = "tiktok-en"
    tiktok = upload_form(job)
    assert tiktok["disable_inbox_fallback"] == "true"
    assert len(tiktok["tiktok_title"]) <= 2200


def _dist_cfg(tmp_path: Path, platform: str = "tiktok", cap: int = 15) -> dict:
    return {
        "distribute": {
            "queue_path": str(tmp_path / "queue.json"),
            "ledger_path": str(tmp_path / "ledger.json"),
            "retain_days": 3,
            "upload_post": {"profile": "alice"},
            "channels": [
                {
                    "id": platform,
                    "platform": platform,
                    "language": "en",
                    "window_sec": 86400,
                    "window_cap": cap,
                    "poster": "upload_post",
                }
            ],
        }
    }


def _queue_clip(tmp_path: Path, cfg: dict) -> Path:
    video = tmp_path / "story.mp4"
    video.write_bytes(b"fake-mp4")
    ClipQueue(Path(cfg["distribute"]["queue_path"])).add_many(
        [
            Clip(
                id="b:s:en",
                bulletin_id="b",
                story_id="s",
                language="en",
                path=str(video),
                headline="Markets rose",
                caption="Markets rose",
                source_url="https://x.com/s",
                engagement=3,
                enqueued_at=NOW.isoformat(),
            )
        ]
    )
    return video


def test_upload_post_sends_the_file_once(tmp_path: Path):
    cfg = _dist_cfg(tmp_path)
    _queue_clip(tmp_path, cfg)
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        body = request.content.decode("latin1")
        assert request.headers["authorization"] == "Apikey sk_test"
        assert "tiktok" in body
        assert "is_ai_generated" in body
        return httpx.Response(
            200,
            json={
                "success": True,
                "results": {"tiktok": {"success": True, "url": "https://www.tiktok.com/@a/video/1"}},
            },
        )

    poster = UploadPostPoster("sk_test", "alice", transport=httpx.MockTransport(handler))
    first = drain(cfg, now=NOW, posters={"upload_post": poster})
    assert first.posted == 1
    assert calls["n"] == 1
    second = drain(cfg, now=NOW, posters={"upload_post": poster})
    assert second.posted == 0
    assert second.assignments == []
    assert calls["n"] == 1


def test_daily_cap_holds_the_channel_for_a_day(tmp_path: Path):
    cfg = _dist_cfg(tmp_path)
    _queue_clip(tmp_path, cfg)
    calls = {"n": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        body = json.loads((FIXTURES / "upload_post_daily_cap.json").read_text(encoding="utf-8"))
        body["platform"] = "tiktok"
        return httpx.Response(429, json=body)

    poster = UploadPostPoster("sk_test", "alice", transport=httpx.MockTransport(handler))
    first = drain(cfg, now=NOW, posters={"upload_post": poster})
    assert first.posted == 0
    assert first.failed == 1
    assert first.outcomes[0].reason == "server_cap"
    held = drain(cfg, now=NOW + timedelta(hours=1), posters={"upload_post": poster})
    assert held.assignments == []
    assert held.outcomes[0].reason == "server_cap"
    assert calls["n"] == 1
    later = drain(cfg, now=NOW + timedelta(hours=25), posters={"upload_post": poster})
    assert later.failed == 1
    assert calls["n"] == 2


def test_failed_post_does_not_consume_the_cap(tmp_path: Path):
    cfg = _dist_cfg(tmp_path, cap=1)
    _queue_clip(tmp_path, cfg)
    cfg["distribute"]["channels"][0]["poster"] = "record"
    failing = RecordingPoster(fail_ids={"b:s:en"})
    first = drain(cfg, now=NOW, posters={"record": failing})
    assert first.posted == 0
    assert first.failed == 1
    working = RecordingPoster()
    second = drain(cfg, now=NOW, posters={"record": working})
    assert second.posted == 1
    assert [job.story_id for job in working.sent] == ["s"]


def test_distribute_command_requires_the_key(tmp_path: Path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("UPLOAD_POST_API_KEY", raising=False)
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        """
distribute:
  upload_post:
    profile: alice
  channels:
    - id: tiktok-en
      platform: tiktok
      language: en
      window_sec: 86400
      window_cap: 15
      poster: upload_post
""",
        encoding="utf-8",
    )
    assert main(["-c", str(cfg), "distribute", "--dry-run"]) == 0
    assert "missing_api_key" in capsys.readouterr().out
    assert main(["-c", str(cfg), "distribute"]) == 1
