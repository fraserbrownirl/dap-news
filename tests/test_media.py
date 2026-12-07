import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest

from news_channel.media.r2 import R2Error, R2Store
from news_channel.media.settle import mp4_for_post, settle_rendered


def _tiny_mp4(path: Path) -> None:
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "color=c=black:s=320x180:d=1",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=48000:cl=stereo",
            "-shortest",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            str(path),
        ],
        check=True,
        capture_output=True,
    )


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is required")
def test_settle_deletes_the_mp4_and_keeps_mpegts(tmp_path: Path):
    mp4 = tmp_path / "hour" / "story_en_9x16.mp4"
    mp4.parent.mkdir()
    _tiny_mp4(mp4)
    locations = settle_rendered([mp4], {})
    assert not mp4.exists()
    ts = Path(locations["story_en_9x16"])
    assert ts.is_file()
    assert ts.suffix == ".ts"
    assert ts.read_bytes()[0] == 0x47


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is required")
def test_settle_puts_ts_on_r2_and_leaves_no_local_file(tmp_path: Path):
    mp4 = tmp_path / "hour" / "story_en_9x16.mp4"
    mp4.parent.mkdir()
    _tiny_mp4(mp4)
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["url"] = str(request.url)
        seen["type"] = request.headers.get("content-type")
        seen["cache"] = request.headers.get("cache-control")
        seen["body"] = request.content
        seen["auth"] = request.headers.get("authorization")
        return httpx.Response(200, text="")

    store = R2Store(
        account_id="acct",
        access_key="AKID",
        secret_key="secret",
        bucket="clips",
        public_base="https://pub.example",
        transport=httpx.MockTransport(handler),
        sleeper=lambda _s: None,
        now=lambda: datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc),
    )
    locations = settle_rendered([mp4], {"media": {"r2": {"prefix": "clips"}}}, store=store)
    assert locations["story_en_9x16"] == "https://pub.example/clips/hour/story_en_9x16.ts"
    assert not mp4.exists()
    assert not mp4.with_suffix(".ts").exists()
    assert seen["method"] == "PUT"
    assert seen["url"] == "https://acct.r2.cloudflarestorage.com/clips/clips/hour/story_en_9x16.ts"
    assert seen["type"] == "video/mp2t"
    assert "immutable" in str(seen["cache"])
    assert str(seen["auth"]).startswith("AWS4-HMAC-SHA256")
    assert seen["body"][0] == 0x47


def test_r2_does_not_retry_a_client_error():
    calls = {"n": 0}

    def handler(_request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(403, text="denied")

    store = R2Store(
        account_id="acct",
        access_key="AKID",
        secret_key="secret",
        bucket="b",
        public_base="https://pub.example",
        transport=httpx.MockTransport(handler),
        sleeper=lambda _s: None,
    )
    with pytest.raises(R2Error) as caught:
        store.put("clips/a.ts", b"\x47", "video/mp2t")
    assert caught.value.status == 403
    assert calls["n"] == 1


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is required")
def test_post_export_deletes_the_temporary_mp4(tmp_path: Path):
    mp4 = tmp_path / "story_en_9x16.mp4"
    _tiny_mp4(mp4)
    locations = settle_rendered([mp4], {})
    ts = locations["story_en_9x16"]
    exported, cleanup = mp4_for_post(ts)
    assert exported.is_file()
    assert exported.suffix == ".mp4"
    assert exported.resolve() != Path(ts).resolve()
    cleanup()
    assert not exported.exists()
    assert Path(ts).is_file()
