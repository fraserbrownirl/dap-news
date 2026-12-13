"""Client for worker/qvac-media.mjs (Ticket 1 narration + image ops).

Same line-JSON protocol and lifecycle semantics as QvacWorker (request IDs,
deadlines, child cleanup), but media ops return binary-artifact metadata
(``result.path``, ``result.durationSeconds``) rather than ``result.text``.

The QVAC native addons write download/diffusion progress bars straight to
fd 1, bypassing any JS-level redirection. The reader loop therefore skips
non-JSON lines (and whitespace-only lines) until the correlated response
arrives, and never treats noise as a protocol violation.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import threading
from pathlib import Path
from typing import Self

from .worker import DEFAULT_TIMEOUT, WorkerError, kill_process_group

DEFAULT_MEDIA_WORKER = Path(__file__).resolve().parents[3] / "worker" / "qvac-media.mjs"


class QvacMediaWorker:
    """Line-JSON protocol client for worker/qvac-media.mjs.

    Usage::

        with QvacMediaWorker() as worker:
            result = worker.request({"op": "speak", "text": ..., "output": ...})
    """

    def __init__(
        self,
        worker_path: str | os.PathLike | None = None,
        node_binary: str = "node",
        timeout: float = DEFAULT_TIMEOUT,
        env: dict | None = None,
    ) -> None:
        self._worker_path = Path(worker_path) if worker_path else DEFAULT_MEDIA_WORKER
        self._node_binary = node_binary
        self._timeout = timeout
        self._env = env
        self._proc: subprocess.Popen | None = None
        self._own_group = False
        self._responses: dict[str, threading.Event] = {}
        self._lines: dict[str, str] = {}
        self._lock = threading.Lock()
        self._next_id = 0

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            return
        if not self._worker_path.exists():
            raise WorkerError(f"media worker script not found: {self._worker_path}")
        env = dict(os.environ)
        if self._env:
            env.update(self._env)
        self._own_group = os.name == "posix"
        self._proc = subprocess.Popen(
            [self._node_binary, str(self._worker_path)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=None,  # inherit: SDK progress bars land in our log, not stdout
            text=True,
            bufsize=1,
            env=env,
            start_new_session=self._own_group,
        )
        # Each child gets its own waiter tables: a killed child's closing EOF
        # must never wipe or wake a request sent to its replacement.
        responses: dict[str, threading.Event] = {}
        lines: dict[str, str] = {}
        self._responses = responses
        self._lines = lines
        self._reader = threading.Thread(
            target=self._read_loop, args=(self._proc, responses, lines), daemon=True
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
        """Send one request and return the full correlated response dict.

        Raises WorkerError on transport failure, timeout, or ``ok: false``.
        """
        with self._lock:
            self.start()
            self._next_id += 1
            request_id = f"media-{self._next_id}"
            message = {"id": request_id, **payload}
            event = threading.Event()
            responses = self._responses
            lines = self._lines
            responses[request_id] = event
            lines[request_id] = ""
            proc = self._proc
            assert proc is not None and proc.stdin is not None
            try:
                proc.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
                proc.stdin.flush()
            except (OSError, ValueError) as err:
                self._forget(request_id, responses, lines)
                self._kill(proc)
                raise WorkerError(f"failed to write request: {err}") from err

        deadline = timeout if timeout is not None else self._timeout
        if not event.wait(timeout=deadline):
            self._forget(request_id, responses, lines)
            self._kill(proc)
            raise WorkerError(f"media worker timed out after {deadline:.0f}s")

        with self._lock:
            line = lines.pop(request_id, "")
            responses.pop(request_id, None)
        if not line:
            self._kill(proc)
            raise WorkerError("media worker closed stdout before responding")
        try:
            response = json.loads(line)
        except json.JSONDecodeError as err:
            self._kill(proc)
            raise WorkerError(f"media worker sent malformed response: {line[:200]!r}") from err
        if not isinstance(response, dict):
            self._kill(proc)
            raise WorkerError("media worker response is not a JSON object")
        if response.get("id") != request_id:
            self._kill(proc)
            raise WorkerError(
                f"response-ID mismatch: sent {request_id!r}, got {response.get('id')!r}"
            )
        if not response.get("ok"):
            raise WorkerError(str(response.get("error") or "media worker reported failure"))
        result = response.get("result")
        if payload.get("op") != "release" and (
            not isinstance(result, dict) or "path" not in result
        ):
            self._kill(proc)
            raise WorkerError("media worker response missing result.path")
        return response

    def _forget(
        self,
        request_id: str,
        responses: dict[str, threading.Event],
        lines: dict[str, str],
    ) -> None:
        with self._lock:
            responses.pop(request_id, None)
            lines.pop(request_id, None)

    # -- internals ---------------------------------------------------------

    def _read_loop(
        self,
        proc: subprocess.Popen,
        responses: dict[str, threading.Event],
        lines: dict[str, str],
    ) -> None:
        """Deliver correlated responses; ignore non-JSON noise (native
        progress bars) and whitespace-only lines from the runtime."""
        try:
            for line in proc.stdout:  # type: ignore[union-attr]
                text = line.strip()
                if not text:
                    continue
                try:
                    parsed = json.loads(text)
                except json.JSONDecodeError:
                    continue  # SDK progress-bar noise, not a protocol response
                if not isinstance(parsed, dict):
                    continue
                request_id = parsed.get("id")
                if not isinstance(request_id, str):
                    continue
                with self._lock:
                    if request_id in responses:
                        lines[request_id] = text
                        responses[request_id].set()
        except (OSError, ValueError):
            pass
        finally:
            # Worker stdout closed: wake every waiter on this child so none hangs.
            with self._lock:
                for request_id, event in list(responses.items()):
                    lines[request_id] = ""
                    event.set()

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
