"""Worker timeout and child-process cleanup tests against a real subprocess."""

import subprocess
import sys

import pytest

from news_channel.live.worker import QvacWorker, WorkerError

STUB = """
import json, sys
for line in sys.stdin:
    request = json.loads(line)
    if request["op"] == "hang":
        continue  # never answer
    print(json.dumps({"id": request["id"], "ok": True, "result": {"text": "{}"}}), flush=True)
"""


def stub_client(tmp_path):
    script = tmp_path / "stub_worker.py"
    script.write_text(STUB)
    return QvacWorker(node_binary=sys.executable, worker_path=script, timeout=5)


def test_timeout_terminates_child(tmp_path):
    """The deadline fires and the unresponsive child is terminated."""
    client = stub_client(tmp_path)
    client.start()
    proc = client._proc
    with pytest.raises(WorkerError, match="timed out"):
        client.request({"op": "hang"}, timeout=0.5)
    assert proc.poll() is not None, "child process was not cleaned up"
    client.close()


def test_requests_after_a_timeout_reach_a_fresh_child(tmp_path):
    """A killed child's closing sentinel must not answer the next request."""
    client = stub_client(tmp_path)
    try:
        with pytest.raises(WorkerError, match="timed out"):
            client.request({"op": "hang"}, timeout=0.5)
        for _ in range(3):
            assert client.request({"op": "write"})["ok"] is True
    finally:
        client.close()


def test_close_terminates_child():
    client = QvacWorker(node_binary=sys.executable, worker_path=None)
    client.start = lambda: setattr(
        client,
        "_proc",
        subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ),
    )
    client.start()
    proc = client._proc
    assert proc.poll() is None, "child should be running"
    client.close()
    assert proc.poll() is not None, "close() must terminate the child"
