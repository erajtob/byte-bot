from __future__ import annotations

import json
import unittest
import urllib.parse
from unittest.mock import patch

from byte_bot import telegram
from byte_bot.telegram import (
    MAX_RESPONSE_BYTES,
    NAVIGATION_CALLBACKS,
    TelegramClient,
    TelegramPermanentError,
    TelegramProtocolError,
    TelegramRateLimitedError,
    TelegramTransientError,
    TelegramUncertainError,
    parse_navigation_callback,
)

TOKEN = "123456:TEST-TOKEN-ABCDEF"


class FakeResponse:
    def __init__(
        self,
        status: int = 200,
        body: bytes = b"{}",
        headers: dict[str, str] | None = None,
        read_error: BaseException | None = None,
        *,
        max_chunk_size: int | None = None,
        on_read=None,  # type: ignore[no-untyped-def]
        read_error_after: int | None = None,
    ) -> None:
        self.status = status
        self._body = body
        self._headers = headers or {}
        self._read_error = read_error
        self._max_chunk_size = max_chunk_size
        self._on_read = on_read
        self._read_error_after = read_error_after
        self._read_count = 0
        self._offset = 0
        self.read_sizes: list[int] = []

    def getheader(self, name: str) -> str | None:
        return self._headers.get(name)

    def read(self, n: int = -1) -> bytes:
        self.read_sizes.append(n)
        self._read_count += 1
        if self._on_read is not None:
            self._on_read()
        if self._read_error is not None and (
            self._read_error_after is None or self._read_count > self._read_error_after
        ):
            raise self._read_error
        if self._offset >= len(self._body):
            return b""
        if self._max_chunk_size is not None and (n is None or n < 0):
            n = self._max_chunk_size
        elif self._max_chunk_size is not None:
            n = min(n, self._max_chunk_size)
        if n is None or n < 0:
            chunk = self._body[self._offset :]
        else:
            chunk = self._body[self._offset : self._offset + n]
        self._offset += len(chunk)
        return chunk

    def read1(self, n: int = -1) -> bytes:
        return self.read(n)


class FakeConnection:
    instances: list[FakeConnection] = []

    def __init__(
        self,
        response: FakeResponse | None = None,
        request_error: BaseException | None = None,
        response_error: BaseException | None = None,
        *,
        connect_error: BaseException | None = None,
        on_connect=None,  # type: ignore[no-untyped-def]
    ) -> None:
        self.response = response
        self.request_error = request_error
        self.response_error = response_error
        self.connect_error = connect_error
        self.on_connect = on_connect
        self.host: str | None = None
        self.timeout: int | None = None
        self.context = None
        self.requests: list[dict] = []
        self.closed = False
        self.sock = None
        FakeConnection.instances.append(self)

    def connect(self) -> None:
        if self.on_connect is not None:
            self.on_connect()
        if self.connect_error is not None:
            raise self.connect_error

    def request(self, method: str, url: str, body=None, headers=None) -> None:  # type: ignore[no-untyped-def]
        self.requests.append({"method": method, "url": url, "body": body, "headers": headers})
        if self.request_error is not None:
            raise self.request_error

    def getresponse(self) -> FakeResponse:
        if self.response_error is not None:
            raise self.response_error
        assert self.response is not None
        return self.response

    def close(self) -> None:
        self.closed = True


def _patch_conn(fake: FakeConnection):
    def factory(host: str, timeout: int = 15, context=None):  # type: ignore[no-untyped-def]
        fake.host = host
        fake.timeout = timeout
        fake.context = context
        return fake

    return patch("http.client.HTTPSConnection", side_effect=factory)


def _ok_body(result) -> bytes:  # type: ignore[no-untyped-def]
    return json.dumps({"ok": True, "result": result}).encode()


class FakeClock:
    def __init__(self) -> None:
        self.seconds = 0.0

    def monotonic(self) -> float:
        return self.seconds

    def advance(self, seconds: float) -> None:
        self.seconds += seconds


class TelegramWireTests(unittest.TestCase):
    def setUp(self) -> None:
        FakeConnection.instances.clear()

    def test_get_me_valid(self) -> None:
        resp = FakeResponse(200, _ok_body({"id": 111, "username": "bot"}))
        fake = FakeConnection(response=resp)
        with _patch_conn(fake):
            me = TelegramClient(TOKEN).get_me()
        self.assertEqual(me["id"], 111)
        self.assertEqual(fake.host, "api.telegram.org")
        req = fake.requests[0]
        self.assertEqual(req["method"], "POST")
        self.assertEqual(req["url"], f"/bot{TOKEN}/getMe")

    def test_get_updates_valid(self) -> None:
        updates = [{"update_id": 5, "message": {"chat": {"id": 1}}}]
        resp = FakeResponse(200, _ok_body(updates))
        fake = FakeConnection(response=resp)
        with _patch_conn(fake):
            out = TelegramClient(TOKEN).get_updates(5, 5)
        self.assertEqual(out, updates)
        fields = urllib.parse.parse_qs(fake.requests[0]["body"].decode())
        self.assertEqual(
            json.loads(fields["allowed_updates"][0]),
            ["message", "callback_query"],
        )

    def test_set_commands_uses_fixed_plain_command_menu(self) -> None:
        resp = FakeResponse(200, _ok_body(True))
        fake = FakeConnection(response=resp)
        with _patch_conn(fake):
            TelegramClient(TOKEN).set_commands()
        req = fake.requests[0]
        self.assertEqual(req["url"], f"/bot{TOKEN}/setMyCommands")
        fields = urllib.parse.parse_qs(req["body"].decode())
        commands = json.loads(fields["commands"][0])
        self.assertEqual(commands[0]["command"], "status")
        self.assertEqual(commands[-1]["command"], "help")
        self.assertEqual(len(commands), 7)
        self.assertNotIn("parse_mode", fields)

    def test_send_message_valid_no_parse_mode(self) -> None:
        resp = FakeResponse(200, _ok_body({"message_id": 1, "chat": {"id": 42}}))
        fake = FakeConnection(response=resp)
        with _patch_conn(fake):
            TelegramClient(TOKEN).send_message(42, "hello")
        req = fake.requests[0]
        self.assertEqual(req["url"], f"/bot{TOKEN}/sendMessage")
        body = req["body"].decode()
        self.assertNotIn("parse_mode", body)
        self.assertIn("chat_id=42", body)
        self.assertEqual(req["headers"]["Content-Type"], "application/x-www-form-urlencoded")

    def test_navigation_callback_parser_is_closed_and_bounded(self) -> None:
        expected = {
            callback_data: callback_data.removeprefix("bsb:v1:")
            for _, callback_data in NAVIGATION_CALLBACKS
        }
        for callback_data, action in expected.items():
            self.assertEqual(parse_navigation_callback(callback_data), action)

        for value in (
            None,
            123,
            "",
            "status",
            "bsb:v1:status:alpha",
            "bsb:v1:status\n",
            "x" * 65,
            "/status alpha; rm -rf /",
        ):
            self.assertIsNone(parse_navigation_callback(value))

    def test_send_navigation_message_uses_only_fixed_inline_callbacks(self) -> None:
        resp = FakeResponse(200, _ok_body({"message_id": 1, "chat": {"id": 42}}))
        fake = FakeConnection(response=resp)
        with _patch_conn(fake):
            TelegramClient(TOKEN).send_navigation_message(42, "hello")
        req = fake.requests[0]
        self.assertEqual(req["url"], f"/bot{TOKEN}/sendMessage")
        fields = urllib.parse.parse_qs(req["body"].decode())
        markup = json.loads(fields["reply_markup"][0])
        callbacks = [
            button["callback_data"]
            for row in markup["inline_keyboard"]
            for button in row
        ]
        self.assertEqual(callbacks, [value for _, value in NAVIGATION_CALLBACKS])
        self.assertNotIn("parse_mode", fields)
        self.assertTrue(all(value.startswith("bsb:v1:") for value in callbacks))
        self.assertTrue(all(" " not in value and ";" not in value for value in callbacks))

    def test_answer_callback_query_is_fixed_method_and_validates_identity(self) -> None:
        resp = FakeResponse(200, _ok_body(True))
        fake = FakeConnection(response=resp)
        with _patch_conn(fake):
            TelegramClient(TOKEN).answer_callback_query(
                "callback-query-1",
                text="Unsupported Byte navigation.",
            )
        req = fake.requests[0]
        self.assertEqual(req["url"], f"/bot{TOKEN}/answerCallbackQuery")
        fields = urllib.parse.parse_qs(req["body"].decode())
        self.assertEqual(fields["callback_query_id"], ["callback-query-1"])
        self.assertEqual(fields["text"], ["Unsupported Byte navigation."])

        for bad in ("", "bad\nquery", "x" * 257):
            with self.assertRaises(TelegramProtocolError):
                TelegramClient(TOKEN).answer_callback_query(bad)

    def test_send_message_requires_matching_message_identity(self) -> None:
        bad_results = (
            {},
            {"message_id": 1},
            {"message_id": 0, "chat": {"id": 42}},
            {"message_id": True, "chat": {"id": 42}},
            {"message_id": 1, "chat": {"id": 41}},
            {"message_id": 1, "chat": {"id": "42"}},
        )
        for result in bad_results:
            resp = FakeResponse(200, _ok_body(result))
            fake = FakeConnection(response=resp)
            with (
                _patch_conn(fake),
                self.assertRaises(TelegramProtocolError, msg=repr(result)),
            ):
                TelegramClient(TOKEN).send_message(42, "hello")

    def test_connect_elapsed_deadline_stops_before_request(self) -> None:
        clock = FakeClock()
        fake = FakeConnection(on_connect=lambda: clock.advance(2.0))
        client = TelegramClient(TOKEN, monotonic=clock.monotonic)
        with _patch_conn(fake), self.assertRaises(TelegramTransientError):
            client._request("getMe", {}, timeout=1)
        self.assertEqual(fake.requests, [])

    def test_slow_drip_body_respects_total_deadline(self) -> None:
        clock = FakeClock()
        resp = FakeResponse(
            200,
            _ok_body({"id": 111}),
            max_chunk_size=1,
            on_read=lambda: clock.advance(0.3),
        )
        fake = FakeConnection(response=resp)
        client = TelegramClient(TOKEN, monotonic=clock.monotonic)
        with _patch_conn(fake), self.assertRaises(TelegramTransientError):
            client._request("getMe", {}, timeout=0.7)

    def test_partial_disconnect_is_classified_by_delivery_phase(self) -> None:
        get_body = _ok_body({"id": 111})
        get_response = FakeResponse(
            200,
            get_body,
            max_chunk_size=5,
            read_error=OSError("fixture disconnect"),
            read_error_after=1,
        )
        get_fake = FakeConnection(response=get_response)
        with _patch_conn(get_fake), self.assertRaises(TelegramTransientError):
            TelegramClient(TOKEN).get_me()

        send_body = _ok_body({"message_id": 1, "chat": {"id": 42}})
        send_response = FakeResponse(
            200,
            send_body,
            max_chunk_size=5,
            read_error=OSError("fixture disconnect"),
            read_error_after=1,
        )
        send_fake = FakeConnection(response=send_response)
        with _patch_conn(send_fake), self.assertRaises(TelegramUncertainError):
            TelegramClient(TOKEN).send_message(42, "hello")

    def test_401_permanent(self) -> None:
        resp = FakeResponse(401, b'{"ok":false,"error_code":401,"description":"Unauthorized"}')
        fake = FakeConnection(response=resp)
        with _patch_conn(fake), self.assertRaises(TelegramPermanentError) as ctx:
            TelegramClient(TOKEN).get_me()
        self.assertEqual(ctx.exception.kind, "permanent")
        self.assertEqual(ctx.exception.status, 401)
        self.assertNotIn(TOKEN, str(ctx.exception))

    def test_403_permanent(self) -> None:
        resp = FakeResponse(403, b'{"ok":false,"error_code":403,"description":"Forbidden"}')
        fake = FakeConnection(response=resp)
        with _patch_conn(fake), self.assertRaises(TelegramPermanentError):
            TelegramClient(TOKEN).get_updates(0, 0)

    def test_429_valid_retry_after(self) -> None:
        body = json.dumps(
            {"ok": False, "error_code": 429, "parameters": {"retry_after": 25}}
        ).encode()
        resp = FakeResponse(429, body)
        fake = FakeConnection(response=resp)
        with _patch_conn(fake), self.assertRaises(TelegramRateLimitedError) as ctx:
            TelegramClient(TOKEN).send_message(1, "hi")
        self.assertEqual(ctx.exception.kind, "rate_limited")
        self.assertEqual(ctx.exception.retry_after, 25)
        self.assertIn("25", str(ctx.exception))

    def test_429_malformed_retry_after(self) -> None:
        for bad in ("7", -1, 10**9, 1.5, True, None):
            if bad is None:
                body = json.dumps({"ok": False, "error_code": 429}).encode()
            else:
                body = json.dumps(
                    {"ok": False, "error_code": 429, "parameters": {"retry_after": bad}}
                ).encode()
            resp = FakeResponse(429, body)
            fake = FakeConnection(response=resp)
            with _patch_conn(fake), self.assertRaises(TelegramRateLimitedError) as ctx:
                TelegramClient(TOKEN).get_me()
            self.assertIsNone(ctx.exception.retry_after, msg=f"bad={bad!r}")
            self.assertNotIn(TOKEN, str(ctx.exception))

    def test_5xx_transient(self) -> None:
        for code in (500, 502, 503, 504):
            resp = FakeResponse(code, b"{}")
            fake = FakeConnection(response=resp)
            with _patch_conn(fake), self.assertRaises(TelegramTransientError) as ctx:
                TelegramClient(TOKEN).get_me()
            self.assertEqual(ctx.exception.status, code)

    def test_connect_timeout_transient(self) -> None:
        fake = FakeConnection(request_error=TimeoutError("timed out"))
        with _patch_conn(fake), self.assertRaises(TelegramTransientError) as ctx:
            TelegramClient(TOKEN).get_updates(0, 0)
        self.assertEqual(ctx.exception.kind, "transient")

    def test_read_timeout_transient(self) -> None:
        fake = FakeConnection(response_error=TimeoutError("timed out"))
        with _patch_conn(fake), self.assertRaises(TelegramTransientError):
            TelegramClient(TOKEN).get_updates(0, 0)

    def test_timeout_after_send_uncertain(self) -> None:
        for mode in ("request", "getresponse", "read"):
            if mode == "request":
                fake = FakeConnection(request_error=TimeoutError("timed out"))
            elif mode == "getresponse":
                fake = FakeConnection(response_error=TimeoutError("timed out"))
            else:
                resp = FakeResponse(
                    200,
                    _ok_body({"message_id": 1, "chat": {"id": 42}}),
                    read_error=TimeoutError("timed out"),
                )
                fake = FakeConnection(response=resp)
            with _patch_conn(fake), self.assertRaises(TelegramUncertainError) as ctx:
                TelegramClient(TOKEN).send_message(42, "hello")
            self.assertEqual(ctx.exception.kind, "uncertain")
            self.assertNotIn(TOKEN, str(ctx.exception))

    def test_connection_refused_transient(self) -> None:
        fake = FakeConnection(request_error=OSError("conn refused"))
        with _patch_conn(fake), self.assertRaises(TelegramTransientError):
            TelegramClient(TOKEN).get_me()

    def test_malformed_json(self) -> None:
        resp = FakeResponse(200, b"not json{{{")
        fake = FakeConnection(response=resp)
        with _patch_conn(fake), self.assertRaises(TelegramProtocolError):
            TelegramClient(TOKEN).get_me()

    def test_wrong_result_shapes(self) -> None:
        cases = [
            ("getMe", [1, 2, 3]),
            ("getMe", {"username": "noid"}),
            ("getMe", {"id": True}),
            ("getMe", {"id": "111"}),
            ("getUpdates", {"update_id": 1}),
            ("setMyCommands", {}),
            ("setMyCommands", "true"),
            ("answerCallbackQuery", {}),
            ("answerCallbackQuery", "true"),
            ("sendMessage", [1]),
            ("sendMessage", "ok"),
        ]
        for api_method, result in cases:
            resp = FakeResponse(200, _ok_body(result))
            fake = FakeConnection(response=resp)
            client = TelegramClient(TOKEN)
            with (
                _patch_conn(fake),
                self.assertRaises(
                    TelegramProtocolError, msg=f"{api_method} {result!r}"
                ),
            ):
                if api_method == "getMe":
                    client.get_me()
                elif api_method == "getUpdates":
                    client.get_updates(0, 0)
                elif api_method == "setMyCommands":
                    client.set_commands()
                elif api_method == "answerCallbackQuery":
                    client.answer_callback_query("callback-query-1")
                else:
                    client.send_message(1, "x")

    def test_malformed_update_items(self) -> None:
        for bad_result in (
            ["not-a-dict"],
            [{"no_update_id": 1}],
            [{"update_id": "5"}],
            [{"update_id": True}],
            [{"update_id": 1.5}],
            "not-a-list",
            {"update_id": 1},
        ):
            resp = FakeResponse(200, _ok_body(bad_result))
            fake = FakeConnection(response=resp)
            with (
                _patch_conn(fake),
                self.assertRaises(TelegramProtocolError, msg=f"{bad_result!r}"),
            ):
                TelegramClient(TOKEN).get_updates(0, 0)

    def test_oversized_body(self) -> None:
        big = b'{"ok": true, "result": "' + b"x" * (MAX_RESPONSE_BYTES + 1) + b'"}'
        resp = FakeResponse(200, big)
        fake = FakeConnection(response=resp)
        with _patch_conn(fake), self.assertRaises(TelegramProtocolError) as ctx:
            TelegramClient(TOKEN).get_me()
        self.assertNotIn(TOKEN, str(ctx.exception))
        for size in resp.read_sizes:
            self.assertLessEqual(size, 16 * 1024)

    def test_oversized_content_length_rejected(self) -> None:
        resp = FakeResponse(
            200, b"{}", headers={"Content-Length": str(MAX_RESPONSE_BYTES + 1)}
        )
        fake = FakeConnection(response=resp)
        with _patch_conn(fake), self.assertRaises(TelegramProtocolError):
            TelegramClient(TOKEN).get_me()
        self.assertEqual(resp.read_sizes, [])

    def test_token_containing_body_not_reflected(self) -> None:
        marker = "UNIQUE-REMOTE-MARKER-98765"
        body = json.dumps(
            {"ok": False, "error_code": 401, "description": f"bad {TOKEN} {marker}"}
        ).encode()
        resp = FakeResponse(401, body)
        fake = FakeConnection(response=resp)
        with _patch_conn(fake), self.assertRaises(TelegramPermanentError) as ctx:
            TelegramClient(TOKEN).get_me()
        text = str(ctx.exception)
        self.assertNotIn(TOKEN, text)
        self.assertNotIn(marker, text)
        self.assertNotIn("bot" + TOKEN, text)
        for value in ctx.exception.args:
            self.assertNotIn(TOKEN, str(value))

    def test_redirect_rejected_no_follow(self) -> None:
        resp = FakeResponse(302, b"", headers={"Location": "https://evil.example/x"})
        fake = FakeConnection(response=resp)
        with _patch_conn(fake), self.assertRaises(TelegramProtocolError) as ctx:
            TelegramClient(TOKEN).get_me()
        self.assertEqual(len(fake.requests), 1)
        self.assertEqual(ctx.exception.status, 302)
        self.assertNotIn(TOKEN, str(ctx.exception))
        self.assertNotIn("evil.example", str(ctx.exception))

    def test_ok_false_envelope_mapping(self) -> None:
        mapping = [
            (401, TelegramPermanentError, "permanent"),
            (500, TelegramTransientError, "transient"),
        ]
        for code, exc_type, kind in mapping:
            body = json.dumps({"ok": False, "error_code": code}).encode()
            resp = FakeResponse(200, body)
            fake = FakeConnection(response=resp)
            with _patch_conn(fake), self.assertRaises(exc_type) as ctx:
                TelegramClient(TOKEN).get_me()
            self.assertEqual(ctx.exception.kind, kind)
        body = json.dumps(
            {"ok": False, "error_code": 429, "parameters": {"retry_after": 9}}
        ).encode()
        resp = FakeResponse(200, body)
        fake = FakeConnection(response=resp)
        with _patch_conn(fake), self.assertRaises(TelegramRateLimitedError) as ctx:
            TelegramClient(TOKEN).get_me()
        self.assertEqual(ctx.exception.retry_after, 9)

    def test_arbitrary_method_rejected(self) -> None:
        resp = FakeResponse(200, _ok_body({}))
        fake = FakeConnection(response=resp)
        with _patch_conn(fake), self.assertRaises(TelegramProtocolError):
            TelegramClient(TOKEN)._request("deleteWebhook", {})

    def test_error_taxonomy_kinds(self) -> None:
        self.assertTrue(issubclass(TelegramRateLimitedError, telegram.TelegramError))
        self.assertTrue(issubclass(TelegramTransientError, telegram.TelegramError))
        self.assertTrue(issubclass(TelegramPermanentError, telegram.TelegramError))
        self.assertTrue(issubclass(TelegramUncertainError, telegram.TelegramError))
        self.assertTrue(issubclass(TelegramProtocolError, telegram.TelegramError))


if __name__ == "__main__":
    unittest.main()