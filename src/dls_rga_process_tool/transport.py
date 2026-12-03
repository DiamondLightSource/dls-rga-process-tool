"""Byte transports: a real TCP socket and a replay of recorded bytes.

The session owns exactly one transport and is its only user (one thread), so
transports need no locking. ``recv`` returns ``b""`` when nothing arrived
within the timeout and raises ``ConnectionError`` when the peer has gone.
"""

from __future__ import annotations

import socket
from collections import deque
from collections.abc import Callable, Iterable
from typing import Protocol

DEFAULT_PORT = 10014


class Transport(Protocol):
    simulated: bool

    def connect(self, timeout: float) -> None: ...
    def send(self, data: bytes) -> None: ...
    def recv(self, timeout: float) -> bytes: ...
    def close(self) -> None: ...


class TcpTransport:
    simulated = False

    def __init__(self, host: str, port: int = DEFAULT_PORT) -> None:
        self.host, self.port = host, port
        self._sock: socket.socket | None = None

    def connect(self, timeout: float) -> None:
        self._sock = socket.create_connection((self.host, self.port), timeout=timeout)
        self._sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)

    def send(self, data: bytes) -> None:
        if self._sock is None:
            raise ConnectionError("not connected")
        self._sock.settimeout(5.0)
        self._sock.sendall(data)

    def recv(self, timeout: float) -> bytes:
        if self._sock is None:
            raise ConnectionError("not connected")
        self._sock.settimeout(timeout)
        try:
            data = self._sock.recv(65536)
        except TimeoutError:
            return b""
        if not data:
            raise ConnectionError("connection closed by the RGA")
        return data

    def close(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            finally:
                self._sock = None


Responder = Callable[[str], Iterable[bytes]]


class ReplayTransport:
    """Supply recorded incoming bytes to the same decoder as a live socket.

    ``chunks`` are delivered first, one per ``recv``. An optional
    ``responder`` maps each command line sent to the bytes that should come
    back (scripted acknowledgements). When everything is delivered and
    ``eof`` is set, ``recv`` raises ``ConnectionError`` (replay EOF is test
    metadata, not a live completion signal).
    """

    simulated = True

    def __init__(
        self,
        chunks: Iterable[bytes] = (),
        responder: Responder | None = None,
        eof: bool = True,
    ) -> None:
        self._pending: deque[bytes] = deque(chunks)
        self._responder = responder
        self._eof = eof
        self.sent: list[str] = []

    def connect(self, timeout: float) -> None:
        pass

    def send(self, data: bytes) -> None:
        line = data.decode("ascii").rstrip("\r\n")
        self.sent.append(line)
        if self._responder is not None:
            self._pending.extend(self._responder(line))

    def push(self, data: bytes) -> None:
        self._pending.append(data)

    def recv(self, timeout: float) -> bytes:
        if self._pending:
            return self._pending.popleft()
        if self._eof:
            raise ConnectionError("end of replay")
        return b""

    def close(self) -> None:
        pass


# Recording file: a run of records, each one direction byte (b">" sent,
# b"<" received), a 4-byte big-endian length and that many bytes, exactly as
# they crossed the socket. Reads are recorded as they arrived (chunking kept).
SENT, RECEIVED = b">", b"<"


class RecordingTransport:
    """Wrap a transport and append every byte sent and received to a file."""

    def __init__(self, inner: Transport, path: str) -> None:
        self.inner = inner
        self.simulated = inner.simulated
        self._f = open(path, "ab")  # noqa: SIM115 - closed in close()

    def _write(self, direction: bytes, data: bytes) -> None:
        self._f.write(direction + len(data).to_bytes(4, "big") + data)
        self._f.flush()

    def connect(self, timeout: float) -> None:
        self.inner.connect(timeout)

    def send(self, data: bytes) -> None:
        self._write(SENT, data)
        self.inner.send(data)

    def recv(self, timeout: float) -> bytes:
        data = self.inner.recv(timeout)
        if data:
            self._write(RECEIVED, data)
        return data

    def close(self) -> None:
        try:
            self.inner.close()
        finally:
            self._f.close()


def read_recording(data: bytes) -> list[tuple[bytes, bytes]]:
    """(direction, bytes) records from a RecordingTransport file's contents."""
    out: list[tuple[bytes, bytes]] = []
    i = 0
    while i < len(data):
        if i + 5 > len(data):
            raise ValueError(f"truncated record header at byte {i}")
        direction, n = data[i : i + 1], int.from_bytes(data[i + 1 : i + 5], "big")
        if direction not in (SENT, RECEIVED):
            raise ValueError(f"bad direction {direction!r} at byte {i}")
        body = data[i + 5 : i + 5 + n]
        if len(body) != n:
            raise ValueError(f"truncated record at byte {i}")
        out.append((direction, body))
        i += 5 + n
    return out
