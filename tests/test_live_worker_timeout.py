"""Worker timeout and child-process cleanup tests against a real subprocess."""

import subprocess
import sys

import pytest

from news_channel.live.worker import QvacWorker, WorkerError


def test_timeout_terminates_child():
    """Spawn a real process that never writes; the deadline must fire and
    the child must be terminated and cleaned up."""
    client = QvacWorker(node_binary=sys.executable, worker_path=None)

    def _start():
        client._proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        client._reader = __import__("threading").Thread(
            target=client._read_loop, args=(client._proc,), daemon=True
        )
        client._reader.start()

    client.start = _start  # type: ignore[method-assign]
    with pytest.raises(WorkerError, match="timed out"):
        client.request({"op": "write"}, timeout=0.5)
    # Child process must be dead after the timeout cleanup.
    proc = client._proc
    assert proc is None or proc.poll() is not None, "child process was not cleaned up"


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
