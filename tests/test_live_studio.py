from __future__ import annotations

import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from news_channel.live.air import ChannelState
from news_channel.live.studio import (
    ROOM_ORDER,
    StudioPublisher,
    build_studio_pack,
    parse_room_selection,
)


def _write_test_image(path: Path, color: str = "navy") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            shutil.which("ffmpeg"),
            "-nostdin",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"color=c={color}:s=160x96:d=1",
            "-frames:v",
            "1",
            str(path),
        ],
        check=True,
    )


class FakeStudioWorker:
    def __init__(self):
        self.requests: list[dict] = []

    def request(self, payload: dict, timeout=None) -> dict:
        self.requests.append(payload)
        op = payload["op"]
        if op == "plate":
            out = Path(payload["output"])
            color = "navy" if "desk" in out.name else "teal"
            _write_test_image(out, color=color)
            return {"ok": True, "result": {"path": str(out)}}
        if op == "world_walk":
            out_dir = Path(payload["outputDir"])
            out_dir.mkdir(parents=True, exist_ok=True)
            color = "steelblue" if "departure" in str(out_dir) else "seagreen"
            for idx in range(4):
                _write_test_image(out_dir / f"frame-{idx:04d}.jpg", color=color)
            return {"ok": True, "result": {"outputDir": str(out_dir), "frames": 4}}
        if op == "release":
            return {"ok": True, "result": {"released": payload["family"]}}
        raise AssertionError(op)


def test_parse_room_selection_supports_all_and_subsets():
    assert parse_room_selection("all") == list(ROOM_ORDER)
    assert parse_room_selection("desk,technology") == ["desk", "technology"]
    with pytest.raises(ValueError):
        parse_room_selection("desk")
    with pytest.raises(ValueError):
        parse_room_selection("desk,nonexistent")


@pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="ffmpeg/ffprobe required"
)
def test_build_and_publish_desk_technology_studio_pack(tmp_path):
    worker = FakeStudioWorker()
    manifest = build_studio_pack(
        tmp_path / "pack",
        rooms="desk,technology",
        version="studio-pilot-v1",
        media_worker=worker,
        width=160,
        height=96,
        fps=8,
        blocks=2,
        crossfade=0.1,
    )
    assert manifest["version"] == "studio-pilot-v1"
    assert sorted(manifest["rooms"]) == ["desk", "technology"]
    assert sorted(manifest["transitions"]) == ["desk->technology", "technology->desk"]
    for item in manifest["transitions"].values():
        assert item["duration"] > 0
        assert (tmp_path / "pack" / item["video"]).is_file()
        assert (tmp_path / "pack" / item["still"]).is_file()

    ops = [(r["op"], r.get("family")) for r in worker.requests]
    assert ops.index(("release", "image")) < ops.index(("world_walk", None))
    assert ops.index(("world_walk", None)) < ops.index(("release", "world"))

    # Publish through the dedicated /api/studio/ endpoints.
    uploaded: dict[str, int] = {}
    published_manifest = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT":
            assert request.headers["Authorization"] == "Bearer studio-secret"
        if request.method == "PUT" and request.url.path.startswith("/api/studio/media/"):
            rel = request.url.path.split("/api/studio/media/", 1)[1]
            uploaded[rel] = len(request.content)
            return httpx.Response(
                200,
                json={
                    "key": f"keep/studio/{rel}",
                    "url": f"https://staging.example/media/keep/studio/{rel}",
                },
            )
        if request.method == "HEAD":
            rel = request.url.path.split("/media/keep/studio/", 1)[1]
            return httpx.Response(200, headers={"Content-Length": str(uploaded[rel])})
        if request.method == "PUT" and request.url.path == "/api/studio/manifest":
            published_manifest.update(__import__("json").loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"ok": True, "version": published_manifest["version"]})
        raise AssertionError(f"unexpected request: {request.method} {request.url}")

    remote = StudioPublisher(
        "https://staging.example", "studio-secret", transport=httpx.MockTransport(handler)
    ).publish(tmp_path / "pack")
    assert remote["version"] == "studio-pilot-v1"
    assert published_manifest["transitions"]["desk->technology"]["video"] == (
        "https://staging.example/media/keep/studio/studio-pilot-v1/pairs/desk-to-technology.mp4"
    )


def _bundle(room: str, duration: float = 10.0) -> dict:
    return {
        "room": room,
        "pulse": room,
        "default": "en",
        "timeline": {"room": room, "duration": duration, "beats": []},
        "channels": {"en": {"room": room, "duration": duration, "beats": []}},
        "story": {"room": room},
        "media": {},
    }


def test_loopback_channel_state_schedules_transitions_and_skips_same_room_and_replays():
    manifest = {
        "version": "v1",
        "defaultDuration": 4.0,
        "rooms": {
            "desk": {"still": "/media/studio/stills/desk.webp"},
            "technology": {"still": "/media/studio/stills/technology.webp"},
            "world": {"still": "/media/studio/stills/world.webp"},
        },
        "transitions": {
            "desk->technology": {
                "from": "desk",
                "to": "technology",
                "video": "/media/studio/pairs/desk-to-technology.mp4",
                "still": "/media/studio/stills/technology.webp",
                "duration": 5.0,
            }
        },
    }
    state = ChannelState(studio_manifest=manifest)
    t0 = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
    state.publish(_bundle("desk", duration=10.0), "gen-1", t0)

    # Replay without pending edition must never trigger a transition.
    replay_snap = state.snapshot(t0 + timedelta(seconds=12))
    assert replay_snap["replay"] is True
    assert replay_snap["transition"] is None

    # Publish technology edition during cycle 2 (which runs [10s, 20s]).
    state.publish(_bundle("technology", duration=10.0), "gen-2", t0 + timedelta(seconds=14))
    before = state.snapshot(t0 + timedelta(seconds=16))
    assert before["transition"] is None
    assert before["next"]["transitionIn"] == pytest.approx(4.0)
    assert before["next"]["in"] == pytest.approx(9.0)

    # Late viewer arriving 2s into the transition slot [20s, 25s].
    mid = state.snapshot(t0 + timedelta(seconds=22))
    assert mid["generation"] == "gen-1"
    assert mid["transition"]["active"] is True
    assert mid["transition"]["from"] == "desk"
    assert mid["transition"]["to"] == "technology"
    assert mid["transition"]["position"] == pytest.approx(2.0)
    assert mid["transition"]["remaining"] == pytest.approx(3.0)
    assert mid["transition"]["video"] == "/media/studio/pairs/desk-to-technology.mp4"

    # At narrationStart (25s), gen-2 takes over cleanly.
    after = state.snapshot(t0 + timedelta(seconds=25))
    assert after["generation"] == "gen-2"
    assert after["transition"] is None
    assert after["replay"] is False

    # Same-room handoff skips transition completely.
    state.publish(_bundle("technology", duration=10.0), "gen-3", t0 + timedelta(seconds=27))
    same_room = state.snapshot(t0 + timedelta(seconds=28))
    assert same_room["next"]["transitionStart"] == same_room["next"]["narrationStart"]

    # Missing pair clip falls back to destination still until narrationStart.
    state.snapshot(t0 + timedelta(seconds=36))  # promote gen-3
    state.publish(_bundle("world", duration=10.0), "gen-4", t0 + timedelta(seconds=38))
    mid_missing = state.snapshot(t0 + timedelta(seconds=47))
    assert mid_missing["transition"]["active"] is True
    assert mid_missing["transition"]["video"] is None
    assert mid_missing["transition"]["still"] == "/media/studio/stills/world.webp"
    assert mid_missing["transition"]["duration"] == pytest.approx(4.0)
