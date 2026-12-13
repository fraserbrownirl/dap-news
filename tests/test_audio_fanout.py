"""The audience mount is one encode shared by every listener of a language."""

from __future__ import annotations

import socket
import threading
from pathlib import Path

from news_channel.stream.fanout import (
    AudioFanout,
    AudioServer,
    audio_encode_command,
    file_identity,
    pump_encoder,
    stream_settings,
)


def _fan(**overrides: int) -> AudioFanout:
    fan = AudioFanout(
        burst_size=overrides.get("burst_size", 1024),
        queue_size=overrides.get("queue_size", 4096),
        max_clients=overrides.get("max_clients", 8),
        mount="/stream",
    )
    fan.add_mount("en", primary=True)
    fan.add_mount("es")
    return fan


def test_caught_up_listeners_share_one_slice_and_a_slow_one_is_shed() -> None:
    fan = _fan(burst_size=0, queue_size=50)
    slow = fan.attach("en")
    fast = fan.attach("en")
    assert slow is not None and fast is not None
    assert fan.publish("en", b"a" * 40) == 0
    # The fast listener's bytes reached the kernel; the slow one has not.
    assert fast.queue.get_nowait() == b"a" * 40
    fan.acknowledge(fast, 40)
    assert fan.publish("en", b"b" * 40) == 1
    assert fan.client_count() == 1
    assert slow.queue.get_nowait() == b"a" * 40
    assert slow.queue.get_nowait() is None
    assert fast.queue.get_nowait() == b"b" * 40
    # Spanish is a separate encode. English audio must not cross over.
    spanish = fan.attach("es")
    assert spanish is not None
    assert fan.publish("en", b"c") == 0
    assert spanish.queue.empty()


def test_new_listener_starts_from_the_shared_burst() -> None:
    fan = _fan(burst_size=4)
    assert fan.publish("en", b"abcdefgh") == 0
    client = fan.attach("en")
    assert client is not None
    assert client.initial == b"efgh"
    assert fan.client_count() == 1


def test_client_cap_refuses_without_touching_the_burst() -> None:
    fan = _fan(max_clients=1)
    fan.publish("en", b"burst")
    first = fan.attach("en")
    assert first is not None and first.initial == b"burst"
    assert fan.attach("en") is None
    assert fan.attach("es") is None
    assert fan.client_count() == 1


def test_resolve_ignores_the_reconnect_query() -> None:
    fan = _fan()
    assert fan.resolve("/stream") == "en"
    assert fan.resolve("/stream/") == "en"
    assert fan.resolve("/stream/es") == "es"
    assert fan.resolve("/stream/es/") == "es"
    assert fan.resolve("/stream/nope") is None
    assert fan.resolve("/other") is None


def test_file_identity_changes_when_the_bulletin_is_replaced(tmp_path: Path) -> None:
    path = tmp_path / "bulletin.mp4"
    path.write_bytes(b"a")
    first = file_identity(path)
    nxt = tmp_path / "bulletin.next.mp4"
    nxt.write_bytes(b"bb")
    nxt.replace(path)
    assert file_identity(path) != first
    assert file_identity(tmp_path / "missing.mp4") is None


def test_pump_reopens_when_the_bulletin_is_replaced_and_does_not_spin(tmp_path: Path) -> None:
    path = tmp_path / "bulletin.mp4"
    path.write_bytes(b"x")
    seen: list[bytes] = []
    opens = {"n": 0}
    waits: list[float] = []
    stop = threading.Event()

    class Gen:
        def __init__(self, chunks: list[bytes]) -> None:
            self._chunks = list(chunks)

        def read(self, _n: int) -> bytes:
            if not self._chunks:
                return b""
            return self._chunks.pop(0)

        def close(self) -> None:
            return None

    def open_encoder() -> Gen:
        opens["n"] += 1
        if opens["n"] == 1:
            return Gen([b"one"])
        return Gen([b"two"])

    def publish(chunk: bytes) -> None:
        seen.append(chunk)
        if chunk == b"one":
            nxt = tmp_path / "bulletin.next.mp4"
            nxt.write_bytes(b"yy")
            nxt.replace(path)
        if chunk == b"two":
            stop.set()

    def wait(seconds: float) -> bool:
        waits.append(seconds)
        return stop.is_set()

    pump_encoder(path=path, open_encoder=open_encoder, publish=publish, stop=stop, wait=wait)
    assert seen == [b"one", b"two"]
    assert opens["n"] == 2
    assert waits == []

    # A dead encoder on an unchanged file waits, it does not spin.
    stop.clear()
    dead = {"opens": 0}

    def open_dead() -> Gen:
        dead["opens"] += 1
        return Gen([])

    def wait_once(seconds: float) -> bool:
        waits.append(seconds)
        stop.set()
        return True

    pump_encoder(path=path, open_encoder=open_dead, publish=seen.append, stop=stop, wait=wait_once)
    assert dead["opens"] == 1
    assert waits == [1.0]


def test_encode_command_is_one_language_to_stdout() -> None:
    cmd = audio_encode_command(Path("output/current/bulletin.mp4"), audio_index=1, bitrate="128k")
    assert cmd[0] == "ffmpeg"
    assert cmd.count("pipe:1") == 1
    assert "hls" not in cmd
    assert cmd[cmd.index("-map") + 1] == "0:a:1"
    assert "-vn" in cmd
    assert "libmp3lame" in cmd
    assert cmd[cmd.index("-b:a") + 1] == "128k"
    assert cmd[cmd.index("-i") + 1] == "output/current/bulletin.mp4"
    # Input options sit in front of the file, or -re does not pace the encode.
    assert cmd.index("-re") < cmd.index("-i")
    assert cmd.index("-stream_loop") < cmd.index("-i")


def test_settings_follow_the_shared_mount_defaults() -> None:
    settings = stream_settings(
        {
            "encode": {"audio_bitrate": "128k"},
            "translate": {"languages": [{"code": "en", "primary": True}, {"code": "es"}]},
        }
    )
    assert settings["bind"] == "127.0.0.1"
    assert settings["mount"] == "/stream"
    assert settings["burst_size"] == 160000
    assert settings["queue_size"] == 320000
    assert settings["max_clients"] == 4096
    assert settings["languages"] == [("en", 0), ("es", 1)]
    assert settings["primary"] == "en"
    pinned = stream_settings(
        {
            "stream": {"burst_size": 163840, "queue_size": 327680, "max_clients": 4096},
            "encode": {"audio_bitrate": "128k"},
        }
    )
    assert pinned["burst_size"] == 163840
    assert pinned["queue_size"] == 327680


def _read_head(sock: socket.socket) -> tuple[str, bytes]:
    data = b""
    while b"\r\n\r\n" not in data:
        piece = sock.recv(4096)
        if not piece:
            break
        data += piece
    head, _, rest = data.partition(b"\r\n\r\n")
    return head.decode(), rest


def _start(fan: AudioFanout, *, sndbuf: int | None = None) -> AudioServer:
    server = AudioServer(fan, "127.0.0.1", 0, drain_timeout=2, sndbuf=sndbuf)
    server.start()
    return server


def test_http_listeners_hear_the_same_bytes_including_burst() -> None:
    fan = _fan(burst_size=64, queue_size=10_000, max_clients=4)
    server = _start(fan)
    first: socket.socket | None = None
    second: socket.socket | None = None
    try:
        assert server.publish("en", b"hello-burst") == 0
        first = socket.create_connection(("127.0.0.1", server.port), timeout=2)
        second = socket.create_connection(("127.0.0.1", server.port), timeout=2)
        first.sendall(b"GET /stream?r=1 HTTP/1.1\r\nHost: localhost\r\n\r\n")
        second.sendall(b"GET /stream/en HTTP/1.1\r\nHost: localhost\r\n\r\n")
        head_a, body_a = _read_head(first)
        head_b, body_b = _read_head(second)
        assert "200" in head_a and "audio/mpeg" in head_a
        assert "no-store" in head_a
        assert "200" in head_b
        # Both started from the one burst, not from a private encode.
        while b"hello-burst" not in body_a:
            body_a += first.recv(64)
        while b"hello-burst" not in body_b:
            body_b += second.recv(64)
        assert b"hello-burst" in body_a
        assert b"hello-burst" in body_b
        assert server.publish("en", b"-live") == 0
        first.settimeout(2)
        second.settimeout(2)
        assert b"-live" in body_a + first.recv(64)
        assert b"-live" in body_b + second.recv(64)
        assert server.call(fan.client_count) == 2
    finally:
        for sock in (first, second):
            if sock is not None:
                sock.close()
        server.close()


def test_head_and_overflow_do_not_take_a_listener_slot() -> None:
    fan = _fan(burst_size=0, queue_size=1000, max_clients=1)
    server = _start(fan)
    probe: socket.socket | None = None
    held: socket.socket | None = None
    extra: socket.socket | None = None
    try:
        probe = socket.create_connection(("127.0.0.1", server.port), timeout=2)
        probe.sendall(b"HEAD /stream HTTP/1.1\r\nHost: localhost\r\n\r\n")
        head, _rest = _read_head(probe)
        probe.close()
        assert "200" in head and "audio/mpeg" in head
        assert server.call(fan.client_count) == 0

        held = socket.create_connection(("127.0.0.1", server.port), timeout=2)
        held.sendall(b"GET /stream HTTP/1.1\r\nHost: localhost\r\n\r\n")
        ok, _ = _read_head(held)
        assert "200" in ok
        assert server.call(fan.client_count) == 1

        extra = socket.create_connection(("127.0.0.1", server.port), timeout=2)
        extra.sendall(b"GET /stream/es HTTP/1.1\r\nHost: localhost\r\n\r\n")
        refused, _ = _read_head(extra)
        extra.close()
        assert "503" in refused
        assert server.call(fan.client_count) == 1
    finally:
        for sock in (probe, held, extra):
            if sock is not None:
                sock.close()
        server.close()


def test_a_listener_who_does_not_read_does_not_stall_the_others() -> None:
    fan = _fan(burst_size=0, queue_size=32_768, max_clients=4)
    # 64 KiB is enough room for the reader to stay caught up, and small
    # enough that a listener who never reads fills it and is dropped.
    server = _start(fan, sndbuf=65536)
    slow: socket.socket | None = None
    fast: socket.socket | None = None
    stop = threading.Event()
    try:
        slow = socket.create_connection(("127.0.0.1", server.port), timeout=2)
        fast = socket.create_connection(("127.0.0.1", server.port), timeout=2)
        slow.sendall(b"GET /stream HTTP/1.1\r\nHost: localhost\r\n\r\n")
        fast.sendall(b"GET /stream HTTP/1.1\r\nHost: localhost\r\n\r\n")
        _read_head(slow)
        head, rest = _read_head(fast)
        assert "200" in head
        got = bytearray(rest)

        def drain() -> None:
            fast.settimeout(0.2)
            while not stop.is_set():
                try:
                    piece = fast.recv(65536)
                except TimeoutError:
                    continue
                if not piece:
                    return
                got.extend(piece)

        reader = threading.Thread(target=drain, daemon=True)
        reader.start()
        payload = b"x" * 4096
        # More than the 64 KiB socket buffer, so the unread listener is
        # dropped inside publish(). The one who is reading stays caught up.
        sent = 0
        for _ in range(80):
            server.publish("en", payload)
            sent += len(payload)
        stop.set()
        reader.join(timeout=2)
        assert len(got) > sent - len(payload) * 4
        assert server.call(fan.client_count) == 1
    finally:
        stop.set()
        for sock in (slow, fast):
            if sock is not None:
                sock.close()
        server.close()
