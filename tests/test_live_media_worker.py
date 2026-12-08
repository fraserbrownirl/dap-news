"""Tests for the media worker client and the preview HTTP layer.

Uses real subprocesses with fake node stand-ins (no model weights, no QVAC
server) so protocol semantics — request correlation, stdout noise tolerance,
deadlines, child cleanup — are verified deterministically.
"""

import subprocess
import sys

import pytest

from news_channel.live.media_worker import QvacMediaWorker
from news_channel.live.preview import PreviewServer
from news_channel.live.worker import WorkerError


def _fake_worker(node_source: str):
    """QvacMediaWorker whose node binary is the local python running a fake script.

    Returns (client, monkeypatch-ready popen factory). The fake script is a
    plain python program speaking the same line-JSON protocol, so we can test
    noise tolerance, deadlines, and cleanup without QVAC or model weights.
    """
    import pathlib
    import tempfile

    tmp = pathlib.Path(tempfile.mkdtemp(prefix="media-worker-test-"))
    fake = tmp / "fake_node.py"
    fake.write_text(node_source)
    client = QvacMediaWorker(worker_path=fake, node_binary=sys.executable)
    original_popen = subprocess.Popen

    def popen_factory(args, **kwargs):
        return original_popen([sys.executable, str(fake)], **kwargs)

    return client, popen_factory


FAKE_NODE_NOISE = r"""
import json, sys, time

line = sys.stdin.readline()
req = json.loads(line)
# Native progress bars land on stdout between protocol messages.
sys.stdout.write("Downloading model weights: 12% ( 48.2 MB / 391.1 MB, 5.2 MB/s)\n")
sys.stdout.write("\n")
sys.stdout.write(json.dumps({"id": req["id"], "ok": True, "result": {"path": "/tmp/fake.wav"}}) + "\n")
sys.stdout.flush()
time.sleep(30)
"""

FAKE_NODE_SILENT = "import time\ntime.sleep(60)\n"

FAKE_NODE_BAD_RESULT = r"""
import json, sys, time
line = sys.stdin.readline()
req = json.loads(line)
sys.stdout.write(json.dumps({"id": req["id"], "ok": True, "result": {}}) + "\n")
sys.stdout.flush()
time.sleep(30)
"""


def test_noise_lines_do_not_break_protocol(monkeypatch):
    client, popen_factory = _fake_worker(FAKE_NODE_NOISE)
    monkeypatch.setattr(subprocess, "Popen", popen_factory)
    client.start()
    try:
        response = client.request({"op": "speak"}, timeout=10)
        assert response["ok"] is True
        assert response["result"]["path"] == "/tmp/fake.wav"
    finally:
        client.close()


def test_timeout_terminates_child(monkeypatch):
    # A fake that never responds must hit the deadline.
    client, popen_factory = _fake_worker(FAKE_NODE_SILENT)
    monkeypatch.setattr(subprocess, "Popen", popen_factory)
    client.start()
    try:
        with pytest.raises(WorkerError, match="timed out"):
            client.request({"op": "speak"}, timeout=0.5)
        # Child must be reaped, not left running.
        assert client._proc is None or client._proc.poll() is not None
    finally:
        client.close()


def test_missing_result_path_is_error(monkeypatch):
    client, popen_factory = _fake_worker(FAKE_NODE_BAD_RESULT)
    monkeypatch.setattr(subprocess, "Popen", popen_factory)
    client.start()
    try:
        with pytest.raises(WorkerError, match="result.path"):
            client.request({"op": "speak"}, timeout=10)
    finally:
        client.close()


def test_close_kills_child(monkeypatch):
    client, popen_factory = _fake_worker(FAKE_NODE_SILENT)
    monkeypatch.setattr(subprocess, "Popen", popen_factory)
    client.start()
    proc = client._proc
    assert proc is not None and proc.poll() is None
    client.close()
    assert proc.poll() is not None


FAKE_NODE_HANG_THEN_ANSWER = r"""
import json, sys, time
for line in sys.stdin:
    req = json.loads(line)
    if req["op"] == "hang":
        time.sleep(60)
    sys.stdout.write(json.dumps({"id": req["id"], "ok": True, "result": {"path": "/tmp/ok.png"}}) + "\n")
    sys.stdout.flush()
"""


def test_requests_after_a_timeout_reach_a_fresh_media_child(monkeypatch):
    client, popen_factory = _fake_worker(FAKE_NODE_HANG_THEN_ANSWER)
    monkeypatch.setattr(subprocess, "Popen", popen_factory)
    try:
        with pytest.raises(WorkerError, match="timed out"):
            client.request({"op": "hang"}, timeout=0.3)
        for _ in range(3):
            response = client.request({"op": "plate"}, timeout=5)
            assert response["ok"] is True
            assert response["result"]["path"] == "/tmp/ok.png"
    finally:
        client.close()


# --- preview server -------------------------------------------------------


def _bundle(tmp_path, timeline=None, media=None):
    return {
        "timeline": timeline if timeline is not None else {"beats": []},
        "story": {"title": "Robotics milestone", "slug": "robotics-04"},
        "media": media or {},
    }


def test_preview_serves_timeline_and_player(tmp_path):
    server = PreviewServer(_bundle(tmp_path, timeline={"beats": [{"id": "b1"}]}))
    server.start()
    try:
        import urllib.request

        with urllib.request.urlopen(server.url(), timeout=5) as resp:
            assert b"<html" in resp.read().lower()
        with urllib.request.urlopen(server.url() + "api/timeline", timeout=5) as resp:
            assert b'"id": "b1"' in resp.read() or b'"id":"b1"' in resp.read()
    finally:
        server.stop()


def test_preview_serves_tab_icons(tmp_path):
    server = PreviewServer(_bundle(tmp_path))
    server.start()
    try:
        import urllib.request

        with urllib.request.urlopen(server.url() + "favicon.ico", timeout=5) as resp:
            assert resp.headers["Content-Type"] == "image/x-icon"
            assert resp.read()[:4] == b"\x00\x00\x01\x00"
        with urllib.request.urlopen(server.url() + "apple-touch-icon.png", timeout=5) as resp:
            assert resp.headers["Content-Type"] == "image/png"
            assert resp.read()[:8] == b"\x89PNG\r\n\x1a\n"
    finally:
        server.stop()


def test_preview_missing_media_is_technical_error(tmp_path):
    # Media path registered but file absent on disk -> 503 with a clear error.
    bundle = _bundle(
        tmp_path, media={"/media/robotics-04-narration.wav": str(tmp_path / "gone.wav")}
    )
    server = PreviewServer(bundle)
    server.start()
    try:
        import urllib.error
        import urllib.request

        url = server.url() + "media/robotics-04-narration.wav"
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            urllib.request.urlopen(url, timeout=5)
        assert excinfo.value.code == 503
    finally:
        server.stop()


def test_preview_unknown_media_path_is_404(tmp_path):
    server = PreviewServer(_bundle(tmp_path))
    server.start()
    try:
        import urllib.error
        import urllib.request

        url = server.url() + "media/nope.wav"
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            urllib.request.urlopen(url, timeout=5)
        assert excinfo.value.code == 404
    finally:
        server.stop()


def test_preview_serves_media_file_with_range(tmp_path):
    wav = tmp_path / "robotics-04-narration.wav"
    wav.write_bytes(bytes(range(256)) * 16)
    bundle = _bundle(tmp_path, media={"/media/robotics-04-narration.wav": str(wav)})
    server = PreviewServer(bundle)
    server.start()
    try:
        import urllib.request

        url = server.url() + "media/robotics-04-narration.wav"
        req = urllib.request.Request(url, headers={"Range": "bytes=4-11"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            assert resp.status == 206
            assert resp.read() == bytes(range(4, 12))
    finally:
        server.stop()


def test_preview_status_poll_omits_full_channel_descriptor(tmp_path):
    server = PreviewServer(_bundle(tmp_path))
    server.start()
    try:
        import json
        import urllib.request

        with urllib.request.urlopen(server.url() + "api/channel?view=status", timeout=5) as resp:
            payload = json.load(resp)
        assert "channels" not in payload
        assert payload["languages"] == ["en"]
        assert payload["default"] == "en"
    finally:
        server.stop()
