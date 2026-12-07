"""Audience audio: one encode per language, shared by every listener.

tars.dj does not give each listener a transport of their own. One 128 kbit/s
encode fills a shared burst — 10 s, 163840 bytes on that station — and Icecast
hands the burst to a new listener, then the live bytes. A listener who falls
further behind than the queue is dropped, so a slow link cannot grow memory
or stall the encode. HEAD and anyone past the client cap never touch it.

Each language is its own ffmpeg. One process with several outputs is how a
stalled branch dragged the whole mix down; the mounts stay separate.

The process reads only ``output/current/bulletin.mp4``. Replacing that file
(the hourly promote) reopens the encoder. Listeners stay connected. The
public door is a reverse proxy with response buffering off
(``deploy/Caddyfile``). The mount binds the loopback unless ``stream.bind``
says otherwise.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import socket
import subprocess
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

# 10 s of 128 kbit/s is 160000 bytes. The live tars.dj Icecast mount uses
# 163840 (deploy/stream/icecast.xml.example, burst-size). Same pre-roll.
DEFAULT_BURST_BYTES = 163840
_HEADER_LIMIT = 8192
_HEADER_TIMEOUT_SEC = 5.0


def parse_bitrate(value: str) -> int:
    """``128k`` → 128000 bits per second."""
    text = str(value).strip().lower()
    if text.endswith("k"):
        return int(float(text[:-1]) * 1000)
    if text.endswith("m"):
        return int(float(text[:-1]) * 1_000_000)
    return int(text)


def stream_settings(cfg: dict[str, Any]) -> dict[str, Any]:
    stream = cfg.get("stream") or {}
    encode = cfg.get("encode") or {}
    bitrate = str(stream.get("audio_bitrate") or encode.get("audio_bitrate") or "128k")
    burst = int(stream.get("burst_size") or max(parse_bitrate(bitrate) // 8 * 10, 4096))
    queue = int(stream.get("queue_size") or burst * 2)
    languages, primary = stream_languages(cfg)
    return {
        "bind": str(stream.get("bind") or "127.0.0.1"),
        "port": int(stream.get("port") or 8000),
        "mount": str(stream.get("mount") or "/stream"),
        "burst_size": burst,
        "queue_size": queue,
        "max_clients": int(stream.get("max_clients") or 4096),
        "bitrate": bitrate,
        "languages": languages,
        "primary": primary,
        "drain_timeout_sec": float(stream.get("drain_timeout_sec") or 30),
    }


def stream_languages(cfg: dict[str, Any]) -> tuple[list[tuple[str, int]], str]:
    """Bulletin audio-track order. Returns ``((code, index), ...), primary``."""
    entries = (cfg.get("translate") or {}).get("languages") or [
        {"code": "en", "primary": True}
    ]
    languages: list[tuple[str, int]] = []
    primary: str | None = None
    for index, entry in enumerate(entries):
        code = str(entry.get("code") or "en")
        languages.append((code, index))
        if entry.get("primary") and primary is None:
            primary = code
    if not languages:
        languages = [("en", 0)]
    if primary is None:
        primary = languages[0][0]
    return languages, primary


def audio_encode_command(bulletin: Path, *, audio_index: int, bitrate: str) -> list[str]:
    """One realtime MP3 encode of a single bulletin track, to stdout.

    MP3 at the bulletin bitrate is the audience codec: a phone can play the
    mount directly. The encode happens once per language, not once per listener.
    """
    return [
        "ffmpeg",
        "-hide_banner",
        "-nostdin",
        "-loglevel",
        "error",
        "-re",
        "-stream_loop",
        "-1",
        "-i",
        str(bulletin),
        "-map",
        f"0:a:{audio_index}",
        "-vn",
        "-c:a",
        "libmp3lame",
        "-b:a",
        bitrate,
        "-f",
        "mp3",
        "pipe:1",
    ]


def file_identity(path: Path) -> tuple[int, int, int, int] | None:
    """Identity of the promoted bulletin. Changes across an atomic replace."""
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)


class Encoder:
    """A running encode. ``close`` kills it so a blocked read returns."""

    def __init__(self, cmd: list[str]) -> None:
        self.proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )

    def read(self, n: int) -> bytes:
        assert self.proc.stdout is not None
        return self.proc.stdout.read(n)

    def close(self) -> None:
        if self.proc.poll() is None:
            self.proc.kill()
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass


@dataclass
class Client:
    language: str
    initial: bytes
    queue: asyncio.Queue[bytes | None] = field(default_factory=asyncio.Queue)
    pending: int = 0
    closed: bool = False
    writer: asyncio.StreamWriter | None = None


@dataclass
class _Mount:
    clients: list[Client] = field(default_factory=list)
    burst: bytearray = field(default_factory=bytearray)


class AudioFanout:
    """Shared burst plus a bounded per-listener queue.

    ``publish`` never waits on a listener. Call it from the server loop only.
    A listener who is already behind, and whose next slice would pass
    ``queue_size``, is dropped. A listener who is caught up always takes the
    next slice, so a single encode chunk larger than the queue does not
    disconnect everyone.
    """

    def __init__(self, *, burst_size: int, queue_size: int, max_clients: int, mount: str) -> None:
        if burst_size < 0 or queue_size < 1:
            raise ValueError("burst_size and queue_size must leave room for audio")
        self.burst_size = burst_size
        self.queue_size = queue_size
        self.max_clients = max_clients
        self.mount = mount if mount.startswith("/") else f"/{mount}"
        self.primary: str | None = None
        self._mounts: dict[str, _Mount] = {}

    def add_mount(self, language: str, *, primary: bool = False) -> None:
        self._mounts[language] = _Mount()
        if primary:
            self.primary = language

    def resolve(self, path: str) -> str | None:
        """Map a request path to a language. Query strings are not part of ``path``."""
        clean = path.rstrip("/") or "/"
        if self.primary is not None and clean == self.mount:
            return self.primary
        prefix = f"{self.mount}/"
        if not clean.startswith(prefix):
            return None
        language = clean[len(prefix) :]
        if language in self._mounts:
            return language
        return None

    def client_count(self) -> int:
        return sum(len(mount.clients) for mount in self._mounts.values())

    def attach(self, language: str) -> Client | None:
        if self.max_clients > 0 and self.client_count() >= self.max_clients:
            return None
        mount = self._mounts[language]
        client = Client(language=language, initial=bytes(mount.burst))
        mount.clients.append(client)
        return client

    def publish(self, language: str, data: bytes) -> int:
        """Append one encode slice. Returns how many listeners were dropped."""
        if not data:
            return 0
        mount = self._mounts[language]
        mount.burst.extend(data)
        extra = len(mount.burst) - self.burst_size
        if extra > 0:
            del mount.burst[:extra]
        alive: list[Client] = []
        shed = 0
        for client in mount.clients:
            if client.closed:
                shed += 1
                continue
            writer = client.writer
            if writer is not None:
                # Send on this call. A listener the kernel still accepts
                # costs nothing here; one whose buffer passes the queue is
                # dropped before the next listener is touched.
                writer.write(data)
                transport = writer.transport
                buffered = 0 if transport is None else transport.get_write_buffer_size()
                if buffered > self.queue_size:
                    self._drop(client)
                    shed += 1
                    continue
                alive.append(client)
                continue
            if client.pending > 0 and client.pending + len(data) > self.queue_size:
                self._drop(client)
                shed += 1
                continue
            client.pending += len(data)
            client.queue.put_nowait(data)
            alive.append(client)
        mount.clients = alive
        return shed

    def acknowledge(self, client: Client, n: int) -> None:
        client.pending = max(0, client.pending - n)

    def detach(self, client: Client) -> None:
        self._drop(client)
        mount = self._mounts.get(client.language)
        if mount is None:
            return
        mount.clients = [c for c in mount.clients if c is not client]

    def disconnect_all(self) -> None:
        for mount in self._mounts.values():
            for client in list(mount.clients):
                self.detach(client)

    def _drop(self, client: Client) -> None:
        already = client.closed
        client.closed = True
        if not already:
            client.queue.put_nowait(None)
        writer = client.writer
        if writer is None:
            return
        transport = writer.transport
        if transport is None or transport.is_closing():
            return
        try:
            transport.abort()
        except RuntimeError:
            return


def pump_encoder(
    *,
    path: Path,
    open_encoder: Callable[[], Any],
    publish: Callable[[bytes], None],
    stop: threading.Event,
    wait: Callable[[float], bool],
) -> None:
    """Read one encode into ``publish`` until ``stop``.

    Reopens when ``path`` is replaced, so the hourly promote reaches
    listeners without reconnecting them. A dead encoder on an unchanged
    file waits via ``wait`` instead of spinning.
    """
    while not stop.is_set():
        ident = file_identity(path)
        if ident is None:
            if wait(0.5):
                return
            continue
        try:
            encoder = open_encoder()
        except Exception:
            log.exception("audience encode did not start")
            if wait(1.0):
                return
            continue
        try:
            while not stop.is_set():
                try:
                    chunk = encoder.read(4096)
                except Exception:
                    log.exception("audience encode read failed")
                    chunk = b""
                if file_identity(path) != ident or not chunk:
                    break
                publish(chunk)
        finally:
            encoder.close()
        if stop.is_set():
            return
        if file_identity(path) != ident:
            continue
        log.warning("audience encode for %s ended; retrying", path.name)
        if wait(1.0):
            return


def _status_line(status: int) -> str:
    reason = {
        200: "OK",
        404: "Not Found",
        405: "Method Not Allowed",
        503: "Service Unavailable",
    }.get(status, "Error")
    return f"HTTP/1.1 {status} {reason}"


def response_head(status: int, *, content_type: str | None, length: int | None) -> bytes:
    lines = [_status_line(status)]
    if content_type:
        lines.append(f"Content-Type: {content_type}")
    lines.append("Cache-Control: no-store")
    lines.append("Access-Control-Allow-Origin: *")
    if length is not None:
        lines.append(f"Content-Length: {length}")
    lines.append("Connection: close")
    return ("\r\n".join(lines) + "\r\n\r\n").encode()


class AudioServer:
    """HTTP mount in front of an :class:`AudioFanout`. One thread, many sockets."""

    def __init__(
        self,
        fanout: AudioFanout,
        host: str,
        port: int,
        *,
        drain_timeout: float,
        sndbuf: int | None = None,
    ) -> None:
        self.fanout = fanout
        self.host = host
        self.port = port
        self.drain_timeout = drain_timeout
        self.sndbuf = sndbuf
        self.loop = asyncio.new_event_loop()
        self._thread: threading.Thread | None = None
        self._server: asyncio.Server | None = None
        self._ready = threading.Event()

    def start(self) -> int:
        self._thread = threading.Thread(target=self._run, name="audio-mount", daemon=True)
        self._thread.start()
        if not self._ready.wait(timeout=5):
            raise RuntimeError("audio mount did not start")
        return self.port

    def _run(self) -> None:
        asyncio.set_event_loop(self.loop)
        try:
            self.loop.run_until_complete(self._serve())
        finally:
            leftover = asyncio.all_tasks(self.loop)
            for task in leftover:
                task.cancel()
            if leftover:
                self.loop.run_until_complete(asyncio.gather(*leftover, return_exceptions=True))
            self.loop.close()

    async def _serve(self) -> None:
        self._server = await asyncio.start_server(
            self._handle, self.host, self.port, limit=_HEADER_LIMIT
        )
        sock = self._server.sockets[0]
        self.port = sock.getsockname()[1]
        self._ready.set()
        try:
            await self._server.serve_forever()
        except asyncio.CancelledError:
            pass
        finally:
            self._server.close()
            await self._server.wait_closed()

    def call(self, fn: Callable[[], Any]) -> Any:
        """Run ``fn`` on the server loop and return its result."""
        done = threading.Event()
        box: list[Any] = []

        def _run() -> None:
            try:
                box.append(fn())
            finally:
                done.set()

        self.loop.call_soon_threadsafe(_run)
        if not done.wait(timeout=5):
            raise TimeoutError("audio mount loop did not run")
        return box[0]

    def publish(self, language: str, data: bytes) -> int:
        return self.call(lambda: self.fanout.publish(language, data))

    def close(self) -> None:
        if self._thread is not None and not self.loop.is_closed():
            self.loop.call_soon_threadsafe(self._request_stop)
        thread = self._thread
        if thread is not None:
            thread.join(timeout=5)

    def _request_stop(self) -> None:
        self.fanout.disconnect_all()
        if self._server is not None:
            self._server.close()

    async def _handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        sock = writer.get_extra_info("socket")
        if sock is not None:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            if self.sndbuf:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, self.sndbuf)
        try:
            raw = await asyncio.wait_for(
                reader.readuntil(b"\r\n\r\n"),
                timeout=_HEADER_TIMEOUT_SEC,
            )
        except (TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            writer.close()
            return
        line = raw.split(b"\r\n", 1)[0].decode("latin1", "replace")
        parts = line.split(" ")
        if len(parts) < 2:
            writer.close()
            return
        method, target = parts[0].upper(), parts[1]
        path = target.split("?", 1)[0]
        language = self.fanout.resolve(path)
        if language is None:
            await self._finish(writer, response_head(404, content_type=None, length=0))
            return
        if method == "HEAD":
            await self._finish(
                writer, response_head(200, content_type="audio/mpeg", length=None)
            )
            return
        if method != "GET":
            await self._finish(writer, response_head(405, content_type=None, length=0))
            return
        client = self.fanout.attach(language)
        if client is None:
            await self._finish(writer, response_head(503, content_type=None, length=0))
            return
        client.writer = writer
        try:
            writer.write(response_head(200, content_type="audio/mpeg", length=None))
            if client.initial:
                writer.write(client.initial)
            await asyncio.wait_for(writer.drain(), timeout=self.drain_timeout)
            while True:
                chunk = await client.queue.get()
                if chunk is None or client.closed:
                    break
                writer.write(chunk)
                await asyncio.wait_for(writer.drain(), timeout=self.drain_timeout)
                self.fanout.acknowledge(client, len(chunk))
        except (TimeoutError, ConnectionError, RuntimeError, OSError):
            pass
        finally:
            self.fanout.detach(client)
            writer.close()

    async def _finish(self, writer: asyncio.StreamWriter, payload: bytes) -> None:
        writer.write(payload)
        try:
            await asyncio.wait_for(writer.drain(), timeout=2)
        except (TimeoutError, ConnectionError, RuntimeError, OSError):
            pass
        writer.close()


def serve_current(cfg: dict[str, Any], current_dir: Path) -> None:
    """Serve the promoted bulletin as one shared audio mount per language."""
    if shutil.which("ffmpeg") is None:
        raise RuntimeError("ffmpeg is required to encode the audience mount")
    bulletin = current_dir / "bulletin.mp4"
    settings = stream_settings(cfg)
    fanout = AudioFanout(
        burst_size=settings["burst_size"],
        queue_size=settings["queue_size"],
        max_clients=settings["max_clients"],
        mount=settings["mount"],
    )
    for code, _index in settings["languages"]:
        fanout.add_mount(code, primary=(code == settings["primary"]))
    server = AudioServer(
        fanout,
        settings["bind"],
        settings["port"],
        drain_timeout=settings["drain_timeout_sec"],
    )
    port = server.start()
    stop = threading.Event()
    encoders: list[Encoder] = []
    guard = threading.Lock()

    def wait(seconds: float) -> bool:
        return stop.wait(seconds)

    threads: list[threading.Thread] = []
    for code, index in settings["languages"]:

        def open_encoder(audio_index: int = index) -> Encoder:
            cmd = audio_encode_command(
                bulletin, audio_index=audio_index, bitrate=settings["bitrate"]
            )
            encoder = Encoder(cmd)
            with guard:
                encoders.append(encoder)
            return encoder

        def publish(chunk: bytes, language: str = code) -> None:
            server.publish(language, chunk)

        thread = threading.Thread(
            target=pump_encoder,
            kwargs={
                "path": bulletin,
                "open_encoder": open_encoder,
                "publish": publish,
                "stop": stop,
                "wait": wait,
            },
            name=f"audio-{code}",
            daemon=True,
        )
        thread.start()
        threads.append(thread)

    mounts = " ".join(
        settings["mount"] if code == settings["primary"] else f"{settings['mount']}/{code}"
        for code, _index in settings["languages"]
    )
    log.info(
        "audience audio on http://%s:%s (%s) max_clients=%s burst=%s",
        settings["bind"],
        port,
        mounts,
        settings["max_clients"],
        settings["burst_size"],
    )
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        with guard:
            running = list(encoders)
        for encoder in running:
            encoder.close()
        for thread in threads:
            thread.join(timeout=2)
        with guard:
            running = list(encoders)
        for encoder in running:
            encoder.close()
        server.close()
