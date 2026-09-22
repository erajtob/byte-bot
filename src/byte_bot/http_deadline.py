"""Small absolute-deadline helpers for synchronous stdlib HTTP clients."""

from __future__ import annotations

import io
import time
from collections.abc import Callable
from typing import Any

Clock = Callable[[], float]


def remaining_seconds(
    deadline: float,
    *,
    monotonic: Clock = time.monotonic,
) -> float:
    """Return time left until an absolute deadline, or fail closed."""
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise TimeoutError("HTTP deadline exceeded")
    return remaining


class _DeadlineRawIO(io.RawIOBase):
    def __init__(self, owner: DeadlineSocket) -> None:
        super().__init__()
        self._owner = owner
        self._released = False
        owner._acquire_file()

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        return self._owner.recv_into(buffer)

    def fileno(self) -> int:
        return self._owner.fileno()

    def close(self) -> None:
        if not self._released:
            self._released = True
            self._owner._release_file()
        super().close()


class DeadlineSocket:
    """Socket view that narrows every send/receive to one absolute deadline.

    http.client creates a file object from its socket while parsing response
    headers. Wrapping the connected socket here means each raw read re-checks
    the same monotonic deadline, so a slow-drip peer cannot extend the request
    indefinitely by staying just inside an inactivity timeout.
    """

    def __init__(
        self,
        sock: Any,
        deadline: float,
        *,
        monotonic: Clock = time.monotonic,
    ) -> None:
        self._socket = sock
        self._deadline = deadline
        self._monotonic = monotonic
        self._owner_closed = False
        self._socket_closed = False
        self._file_refs = 0

    def _remaining(self) -> float:
        return remaining_seconds(self._deadline, monotonic=self._monotonic)

    def _narrow_timeout(self) -> float:
        remaining = self._remaining()
        self._socket.settimeout(remaining)
        return remaining

    def send(self, data: Any, flags: int = 0) -> int:
        self._narrow_timeout()
        return self._socket.send(data, flags)

    def sendall(self, data: Any, flags: int = 0) -> None:
        view = memoryview(data)
        while view:
            self._narrow_timeout()
            sent = self._socket.send(view, flags)
            if sent <= 0:
                raise OSError("socket connection broken")
            view = view[sent:]

    def recv_into(self, buffer: Any, nbytes: int = 0, flags: int = 0) -> int:
        self._narrow_timeout()
        if nbytes:
            return self._socket.recv_into(buffer, nbytes, flags)
        return self._socket.recv_into(buffer, 0, flags)

    def makefile(
        self,
        mode: str = "r",
        buffering: int | None = None,
        *,
        encoding: str | None = None,
        errors: str | None = None,
        newline: str | None = None,
    ) -> Any:
        if (
            mode not in {"rb", "br"}
            or encoding is not None
            or errors is not None
            or newline is not None
        ):
            raise ValueError("deadline socket supports binary reads only")
        raw = _DeadlineRawIO(self)
        if buffering == 0:
            return raw
        size = io.DEFAULT_BUFFER_SIZE if buffering is None or buffering < 0 else buffering
        return io.BufferedReader(raw, buffer_size=size)

    def settimeout(self, value: float | None) -> None:
        remaining = self._remaining()
        if value is None:
            self._socket.settimeout(remaining)
        else:
            self._socket.settimeout(min(float(value), remaining))

    def gettimeout(self) -> float | None:
        return self._socket.gettimeout()

    def fileno(self) -> int:
        return self._socket.fileno()

    def shutdown(self, how: int) -> None:
        self._socket.shutdown(how)

    def _acquire_file(self) -> None:
        self._file_refs += 1

    def _release_file(self) -> None:
        self._file_refs = max(0, self._file_refs - 1)
        self._maybe_close_socket()

    def _maybe_close_socket(self) -> None:
        if self._owner_closed and self._file_refs == 0 and not self._socket_closed:
            self._socket_closed = True
            self._socket.close()

    def close(self) -> None:
        self._owner_closed = True
        self._maybe_close_socket()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._socket, name)


def bind_connection_deadline(
    connection: Any,
    deadline: float,
    *,
    monotonic: Clock = time.monotonic,
) -> None:
    """Wrap an already-connected http.client socket with an absolute deadline."""
    sock = getattr(connection, "sock", None)
    if sock is None or isinstance(sock, DeadlineSocket):
        return
    connection.sock = DeadlineSocket(sock, deadline, monotonic=monotonic)


def read_bounded_body(
    response: Any,
    *,
    max_bytes: int,
    deadline: float,
    chunk_size: int,
    monotonic: Clock = time.monotonic,
) -> bytes:
    """Read one response body without exceeding size or absolute time bounds."""
    chunks: list[bytes] = []
    total = 0
    while True:
        remaining_seconds(deadline, monotonic=monotonic)
        remaining_capacity = max_bytes + 1 - total
        if remaining_capacity <= 0:
            raise ValueError("response exceeded byte limit")
        amount = min(chunk_size, remaining_capacity)
        read1 = getattr(response, "read1", None)
        chunk = read1(amount) if callable(read1) else response.read(amount)
        if chunk is None or chunk == b"" or chunk == "":
            break
        if isinstance(chunk, str):
            chunk = chunk.encode("utf-8")
        if not isinstance(chunk, (bytes, bytearray)):
            raise TypeError("HTTP response returned non-bytes body")
        total += len(chunk)
        if total > max_bytes:
            raise ValueError("response exceeded byte limit")
        chunks.append(bytes(chunk))
    return b"".join(chunks)
