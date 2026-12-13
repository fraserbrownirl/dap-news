"""Worker client: starts the Node QVAC worker, correlates responses by ID,
enforces deadlines, and cleans up the child process on every outcome."""

from __future__ import annotations

import json
import os
import queue
import signal
import subprocess
import threading
from pathlib import Path
from typing import Self


def kill_process_group(proc: subprocess.Popen, sig: int, *, own_group: bool = False) -> None:
    """Signal the worker's process group (reaping child `bare` sidecars) and proc."""
    if os.name == "posix" and own_group:
        try:
            os.killpg(proc.pid, sig)
        except OSError:
            pass
    if proc.poll() is None:
        try:
            if sig == getattr(signal, "SIGKILL", None):
                proc.kill()
            else:
                proc.terminate()
        except OSError:
            pass

DEFAULT_WORKER = Path(__file__).resolve().parents[3] / "worker" / "qvac.mjs"
DEFAULT_TIMEOUT = float(os.environ.get("NEWS_CHANNEL_WORKER_TIMEOUT", "600"))


class WorkerError(RuntimeError):
    """The worker failed, timed out, or returned an unusable response."""


class QvacWorker:
    """Line-JSON protocol client for worker/qvac.mjs.

    Usage::

        with QvacWorker() as worker:
            response = worker.request({"op": "write", "story": {...}})
    """

    def __init__(
        self,
        worker_path: str | os.PathLike | None = None,
        node_binary: str = "node",
        timeout: float = DEFAULT_TIMEOUT,
        env: dict | None = None,
    ) -> None:
        self._worker_path = Path(worker_path) if worker_path else DEFAULT_WORKER
        self._node_binary = node_binary
        self._timeout = timeout
        self._env = env
        self._proc: subprocess.Popen | None = None
        self._own_group = False
        self._responses: queue.Queue = queue.Queue()
        self._reader: threading.Thread | None = None
        self._lock = threading.Lock()
        self._next_id = 0

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            return
        if not self._worker_path.exists():
            raise WorkerError(f"worker script not found: {self._worker_path}")
        env = dict(os.environ)
        if self._env:
            env.update(self._env)
        self._own_group = os.name == "posix"
        self._proc = subprocess.Popen(
            [self._node_binary, str(self._worker_path)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=None,
            text=True,
            bufsize=1,
            env=env,
            start_new_session=self._own_group,
        )
        # Each child gets its own queue: a killed child's closing sentinel must
        # never be read as the reply to a request sent to its replacement.
        self._responses = queue.Queue()
        self._reader = threading.Thread(
            target=self._read_loop, args=(self._proc, self._responses), daemon=True
        )
        self._reader.start()

    def close(self) -> None:
        proc, self._proc = self._proc, None
        own_group = bool(getattr(self, "_own_group", False))
        self._own_group = False
        if proc is None:
            return
        try:
            if proc.stdin:
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            kill_process_group(
                proc, getattr(signal, "SIGKILL", signal.SIGTERM), own_group=own_group
            )
            proc.wait(timeout=5)
        # Reap any detached child sidecar (e.g. `bare`) still alive in the group.
        if own_group:
            kill_process_group(proc, signal.SIGTERM, own_group=True)
            kill_process_group(
                proc, getattr(signal, "SIGKILL", signal.SIGTERM), own_group=True
            )

    def __enter__(self) -> Self:
        self.start()
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # -- protocol ----------------------------------------------------------

    def request(self, payload: dict, timeout: float | None = None) -> dict:
        """Send one request and return the correlated response dict."""
        with self._lock:
            self.start()
            self._next_id += 1
            request_id = f"req-{self._next_id}"
            message = {"id": request_id, **payload}
            proc = self._proc
            responses = self._responses
            assert proc is not None and proc.stdin is not None
            try:
                proc.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
                proc.stdin.flush()
            except (OSError, ValueError) as err:
                self._kill(proc)
                raise WorkerError(f"failed to write request: {err}") from err

        deadline = timeout if timeout is not None else self._timeout
        try:
            line = responses.get(timeout=deadline)
        except queue.Empty as err:
            self._kill(proc)
            raise WorkerError(f"worker timed out after {deadline:.0f}s") from err

        if line is None:
            self._kill(proc)
            raise WorkerError("worker closed stdout before responding")
        try:
            response = json.loads(line)
        except json.JSONDecodeError as err:
            self._kill(proc)
            raise WorkerError(f"worker sent non-JSON output: {line[:200]!r}") from err
        if not isinstance(response, dict):
            self._kill(proc)
            raise WorkerError("worker response is not a JSON object")
        if response.get("id") != request_id:
            self._kill(proc)
            raise WorkerError(
                f"response-ID mismatch: sent {request_id!r}, got {response.get('id')!r}"
            )
        if not response.get("ok"):
            raise WorkerError(str(response.get("error") or "worker reported failure"))
        result = response.get("result")
        if not isinstance(result, dict) or "text" not in result:
            self._kill(proc)
            raise WorkerError("worker response missing result.text")
        return response

    # -- internals ---------------------------------------------------------

    @staticmethod
    def _read_loop(proc: subprocess.Popen, responses: queue.Queue) -> None:
        try:
            for line in proc.stdout:  # type: ignore[union-attr]
                responses.put(line)
        except (OSError, ValueError):
            pass
        finally:
            responses.put(None)  # sentinel: worker stdout closed

    def _kill(self, proc: subprocess.Popen) -> None:
        own_group = bool(getattr(self, "_own_group", False))
        kill_process_group(proc, signal.SIGTERM, own_group=own_group)
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            kill_process_group(
                proc, getattr(signal, "SIGKILL", signal.SIGTERM), own_group=own_group
            )
            proc.wait(timeout=5)
        if own_group:
            kill_process_group(
                proc, getattr(signal, "SIGKILL", signal.SIGTERM), own_group=True
            )
