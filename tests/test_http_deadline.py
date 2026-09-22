from __future__ import annotations

import http.client
import unittest

from byte_bot.http_deadline import DeadlineSocket


class FakeClock:
    def __init__(self) -> None:
        self.seconds = 0.0

    def monotonic(self) -> float:
        return self.seconds

    def advance(self, seconds: float) -> None:
        self.seconds += seconds


class DripSocket:
    def __init__(self, payload: bytes, clock: FakeClock) -> None:
        self.payload = bytearray(payload)
        self.clock = clock
        self.timeout: float | None = None
        self.closed = False

    def settimeout(self, value: float | None) -> None:
        self.timeout = value

    def gettimeout(self) -> float | None:
        return self.timeout

    def recv_into(self, buffer, nbytes: int = 0, flags: int = 0) -> int:  # type: ignore[no-untyped-def]
        del flags
        self.clock.advance(0.3)
        if not self.payload:
            return 0
        amount = 1 if nbytes <= 0 else min(1, nbytes)
        amount = min(amount, len(buffer), len(self.payload))
        buffer[:amount] = self.payload[:amount]
        del self.payload[:amount]
        return amount

    def fileno(self) -> int:
        return 1

    def close(self) -> None:
        self.closed = True


class DeadlineSocketTests(unittest.TestCase):
    def test_http_header_drip_cannot_extend_absolute_deadline(self) -> None:
        clock = FakeClock()
        raw = DripSocket(
            b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}",
            clock,
        )
        sock = DeadlineSocket(raw, 0.7, monotonic=clock.monotonic)
        response = http.client.HTTPResponse(sock)

        with self.assertRaises(TimeoutError):
            response.begin()

        response.close()
        sock.close()
        self.assertTrue(raw.closed)


if __name__ == "__main__":
    unittest.main()
