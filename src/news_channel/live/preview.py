"""Loopback preview server (Ticket 1): serves the player page, the timeline
JSON, and the generated media (WAV/PNG) on 127.0.0.1 using only the standard
library. Audio requests honor HTTP Range so the browser can seek.

Usage from Python::

    server = PreviewServer(bundle, host="127.0.0.1", port=0)
    server.start()
    print(server.url())
"""

from __future__ import annotations

import json
import logging
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Self
from urllib.parse import parse_qs, urlparse

log = logging.getLogger(__name__)
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1"}

# The player page lives next to this module.
_PLAYER_DIR = Path(__file__).resolve().parent / "player"
_PLAYER_ICONS = {"/favicon.ico": "image/x-icon", "/apple-touch-icon.png": "image/png"}

_CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".wav": "audio/wav",
    ".m4a": "audio/mp4",
    ".mp4": "video/mp4",
    ".png": "image/png",
    ".webp": "image/webp",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
}

_RANGE = re.compile(r"bytes=(\d+)-(\d*)$")


class PreviewServer:
    """Serves one story bundle on loopback.

    ``bundle`` is a dict with ``timeline`` (the presentation timeline),
    ``story`` (display metadata), and ``media`` (a mapping of media URL path
    to filesystem path, e.g. ``{"media/robotics-04-b0.wav": "/abs/path.wav"}``).
    """

    def __init__(self, bundle: dict, host: str = "127.0.0.1", port: int = 0) -> None:
        self._bundle = bundle
        self._host = host
        self._port = port
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        if self._host not in _LOOPBACK_HOSTS:
            log.warning(
                "PreviewServer binding to non-loopback host %s without authentication",
                self._host,
            )
        server = ThreadingHTTPServer((self._host, self._port), _make_handler(self._bundle))
        self._port = server.server_address[1]
        self._server = server
        self._thread = threading.Thread(target=server.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    def url(self) -> str:
        if self._server is None:
            raise RuntimeError("server not started")
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}/"

    def __enter__(self) -> Self:
        self.start()
        return self

    def __exit__(self, *exc) -> None:
        self.stop()


def load_bundle(directory: str | Path) -> dict:
    root = Path(directory)
    timeline = json.loads((root / "timeline.json").read_text(encoding="utf-8"))
    channel_path = root / "channel.json"
    channel = (
        json.loads(channel_path.read_text(encoding="utf-8")) if channel_path.is_file() else None
    )
    media = {}
    timelines = list(channel["channels"].values()) if channel else [timeline]
    for item in timelines:
        for beat in item["beats"]:
            for key in ("audio", "image", "video"):
                url = beat.get(key)
                if not url:
                    continue
                name = Path(url).name
                candidate = root / name
                if not candidate.is_file() and key == "image":
                    room_still = Path("assets/rooms") / name
                    if room_still.is_file():
                        candidate = room_still
                media[url] = str(candidate)
    return {
        "timeline": timeline,
        "channels": channel["channels"] if channel else None,
        "default": channel.get("default", "en") if channel else "en",
        "story": {
            "story_id": timeline["story_id"],
            "title": timeline["headline"],
            "caption": timeline["caption"],
            "room": timeline.get("room", ""),
            "language": timeline.get("language", "en"),
            "url": timeline.get("url", ""),
        },
        "media": media,
    }


def _make_handler(bundle):
    index_path = _PLAYER_DIR / "index.html"

    class PreviewHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):  # silence default stderr logging
            pass

        def _send(
            self, status: int, body: bytes, content_type: str, headers: dict | None = None
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _send_file(self, path: Path) -> None:
            """Serve a media file, honoring Range for audio/video seeking."""
            try:
                size = path.stat().st_size
            except OSError:
                self._send(404, b'{"error":"media not found"}', "application/json")
                return
            content_type = _CONTENT_TYPES.get(path.suffix.lower(), "application/octet-stream")
            range_header = self.headers.get("Range")
            if range_header:
                match = _RANGE.match(range_header.strip())
                if match:
                    start = int(match.group(1))
                    end = int(match.group(2)) if match.group(2) else size - 1
                    end = min(end, size - 1)
                    if start > end or start < 0:
                        self.send_response(416)
                        self.send_header("Content-Range", f"bytes */{size}")
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                        return
                    length = end - start + 1
                    self.send_response(206)
                    self.send_header("Content-Type", content_type)
                    self.send_header("Content-Length", str(length))
                    self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    if self.command != "HEAD":
                        with path.open("rb") as fh:
                            fh.seek(start)
                            remaining = length
                            while remaining > 0:
                                chunk = fh.read(min(65536, remaining))
                                if not chunk:
                                    break
                                self.wfile.write(chunk)
                                remaining -= len(chunk)
                    return
            with path.open("rb") as fh:
                body = fh.read()
            self._send(200, body, content_type, {"Accept-Ranges": "bytes"})

        def do_GET(self) -> None:
            self._route()

        def do_HEAD(self) -> None:
            self._route()

        def _route(self) -> None:
            request = urlparse(self.path)
            path = request.path
            if path in ("/", "/index.html"):
                try:
                    body = index_path.read_bytes()
                except OSError:
                    self._send(500, b"player page missing", "text/plain")
                    return
                self._send(200, body, _CONTENT_TYPES[".html"])
                return
            if path == "/player.js":
                try:
                    body = (_PLAYER_DIR / "player.js").read_bytes()
                except OSError:
                    self._send(500, b"player script missing", "text/plain")
                    return
                self._send(200, body, _CONTENT_TYPES[".js"])
                return
            if path in _PLAYER_ICONS:
                try:
                    body = (_PLAYER_DIR / path.lstrip("/")).read_bytes()
                except OSError:
                    self._send(404, b"icon missing", "text/plain")
                    return
                self._send(200, body, _PLAYER_ICONS[path])
                return
            current = bundle() if callable(bundle) else bundle
            timeline_json = json.dumps(current["timeline"], ensure_ascii=False).encode("utf-8")
            story_json = json.dumps(current["story"], ensure_ascii=False).encode("utf-8")
            channel_payload = {
                "default": current.get("default", "en"),
                "channels": current.get("channels")
                or {current["timeline"].get("language", "en"): current["timeline"]},
            }
            for key in ("generation", "position", "replay", "status", "next", "transition"):
                if key in current:
                    channel_payload[key] = current[key]
            channel_json = json.dumps(channel_payload, ensure_ascii=False).encode("utf-8")
            media = {Path(k): Path(v) for k, v in current.get("media", {}).items()}
            if path == "/api/channel":
                if parse_qs(request.query).get("view") == ["status"]:
                    channel_payload["languages"] = list(channel_payload["channels"])
                    channel_payload.pop("channels")
                channel_json = json.dumps(channel_payload, ensure_ascii=False).encode("utf-8")
                self._send(200, channel_json, _CONTENT_TYPES[".json"])
                return
            if path == "/api/timeline":
                self._send(200, timeline_json, _CONTENT_TYPES[".json"])
                return
            if path == "/api/story":
                self._send(200, story_json, _CONTENT_TYPES[".json"])
                return
            if path.startswith("/media/"):
                media_path = media.get(Path(path[1:])) or media.get(Path(path))
                if media_path is None:
                    self._send(404, b'{"error":"media not found"}', "application/json")
                    return
                if not media_path.exists():
                    # Missing required media: a clear technical error the player
                    # surfaces, rather than a silent hang.
                    self._send(
                        503,
                        json.dumps({"error": f"missing media file: {media_path}"}).encode("utf-8"),
                        "application/json",
                    )
                    return
                self._send_file(media_path)
                return
            self._send(404, b'{"error":"not found"}', "application/json")

    return PreviewHandler
