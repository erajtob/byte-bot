from __future__ import annotations

import contextlib
import http.client
import json
import ssl
import time
import urllib.parse
from collections.abc import Callable
from typing import Any

from byte_bot.http_deadline import (
    bind_connection_deadline,
    read_bounded_body,
    remaining_seconds,
)

TELEGRAM_HOST = "api.telegram.org"
TELEGRAM_ORIGIN = "https://api.telegram.org"
_ALLOWED_METHODS = frozenset(
    {"answerCallbackQuery", "getMe", "getUpdates", "sendMessage", "setMyCommands"}
)

BOT_COMMANDS: tuple[tuple[str, str], ...] = (
    ("status", "Current cached status"),
    ("projects", "Configured projects"),
    ("agents", "Active agent sessions"),
    ("checks", "Cached checks"),
    ("blockers", "Items needing attention"),
    ("events", "Recent safe events"),
    ("help", "byte-bot help"),
)

NAVIGATION_CALLBACKS: tuple[tuple[str, str], ...] = (
    ("📊 Status", "bsb:v1:status"),
    ("🤖 Agents", "bsb:v1:agents"),
    ("🚨 Blockers", "bsb:v1:blockers"),
    ("🧪 Checks", "bsb:v1:checks"),
    ("📁 Projects", "bsb:v1:projects"),
    ("📌 Events", "bsb:v1:events"),
    ("🔄 Refresh", "bsb:v1:refresh"),
)
_NAVIGATION_ACTIONS = {
    callback_data: callback_data.removeprefix("bsb:v1:")
    for _, callback_data in NAVIGATION_CALLBACKS
}
MAX_CALLBACK_DATA_BYTES = 64
MAX_CALLBACK_QUERY_ID_CHARS = 256
MAX_CALLBACK_ANSWER_CHARS = 128
NAVIGATION_REPLY_MARKUP = json.dumps(
    {
        "inline_keyboard": [
            [
                {"text": NAVIGATION_CALLBACKS[0][0], "callback_data": NAVIGATION_CALLBACKS[0][1]},
                {"text": NAVIGATION_CALLBACKS[1][0], "callback_data": NAVIGATION_CALLBACKS[1][1]},
            ],
            [
                {"text": NAVIGATION_CALLBACKS[2][0], "callback_data": NAVIGATION_CALLBACKS[2][1]},
                {"text": NAVIGATION_CALLBACKS[3][0], "callback_data": NAVIGATION_CALLBACKS[3][1]},
            ],
            [
                {"text": NAVIGATION_CALLBACKS[4][0], "callback_data": NAVIGATION_CALLBACKS[4][1]},
                {"text": NAVIGATION_CALLBACKS[5][0], "callback_data": NAVIGATION_CALLBACKS[5][1]},
            ],
            [
                {"text": NAVIGATION_CALLBACKS[6][0], "callback_data": NAVIGATION_CALLBACKS[6][1]},
            ],
        ]
    },
    ensure_ascii=False,
    separators=(",", ":"),
)

MAX_RESPONSE_BYTES = 256 * 1024
_READ_CHUNK_SIZE = 16 * 1024
MAX_RETRY_AFTER_SECONDS = 86_400


class TelegramError(RuntimeError):
    """Sanitized Telegram transport error; never carries token/URL/raw body."""

    kind = "protocol"

    def __init__(
        self,
        message: str = "Telegram request failed",
        *,
        kind: str = "protocol",
        method: str = "",
        status: int | None = None,
        retry_after: int | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.method = method
        self.status = status
        self.retry_after = retry_after


class TelegramRateLimitedError(TelegramError):
    kind = "rate_limited"

    def __init__(
        self,
        message: str = "Telegram request rate limited",
        *,
        method: str = "",
        status: int | None = 429,
        retry_after: int | None = None,
    ) -> None:
        super().__init__(
            message, kind="rate_limited", method=method, status=status,
            retry_after=retry_after,
        )


class TelegramTransientError(TelegramError):
    kind = "transient"

    def __init__(
        self,
        message: str = "Telegram transient failure",
        *,
        method: str = "",
        status: int | None = None,
    ) -> None:
        super().__init__(message, kind="transient", method=method, status=status)


class TelegramPermanentError(TelegramError):
    kind = "permanent"

    def __init__(
        self,
        message: str = "Telegram permanent failure",
        *,
        method: str = "",
        status: int | None = None,
    ) -> None:
        super().__init__(message, kind="permanent", method=method, status=status)


class TelegramUncertainError(TelegramError):
    kind = "uncertain"

    def __init__(
        self,
        message: str = "Telegram uncertain delivery",
        *,
        method: str = "",
        status: int | None = None,
    ) -> None:
        super().__init__(message, kind="uncertain", method=method, status=status)


class TelegramProtocolError(TelegramError):
    kind = "protocol"

    def __init__(
        self,
        message: str = "Telegram invalid response",
        *,
        method: str = "",
        status: int | None = None,
    ) -> None:
        super().__init__(message, kind="protocol", method=method, status=status)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _validate_retry_after(value: Any) -> int | None:
    if not _is_int(value):
        return None
    if 0 <= value <= MAX_RETRY_AFTER_SECONDS:
        return value
    return None


def _validate_token(token: str) -> None:
    if not isinstance(token, str) or not token:
        raise ValueError("Invalid Telegram token")
    for char in token:
        if char.isspace() or ord(char) < 0x21 or ord(char) == 0x7F:
            raise ValueError("Invalid Telegram token")
        if char in '/?#':
            raise ValueError("Invalid Telegram token")


def parse_navigation_callback(value: Any) -> str | None:
    """Map only the fixed callback vocabulary to a closed read-only action."""
    if not isinstance(value, str):
        return None
    try:
        encoded = value.encode("utf-8")
    except UnicodeEncodeError:
        return None
    if not encoded or len(encoded) > MAX_CALLBACK_DATA_BYTES:
        return None
    if any(ord(char) < 0x20 or 0x7F <= ord(char) <= 0x9F for char in value):
        return None
    return _NAVIGATION_ACTIONS.get(value)


def _validate_callback_query_id(value: Any) -> str:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > MAX_CALLBACK_QUERY_ID_CHARS
        or any(ord(char) < 0x21 or ord(char) == 0x7F for char in value)
    ):
        raise TelegramProtocolError(
            "Telegram callback query identity is invalid",
            method="answerCallbackQuery",
        )
    return value


def _validate_callback_answer(value: str | None) -> str | None:
    if value is None:
        return None
    if (
        not isinstance(value, str)
        or not value
        or len(value) > MAX_CALLBACK_ANSWER_CHARS
        or any(ord(char) < 0x20 or ord(char) == 0x7F for char in value)
    ):
        raise TelegramProtocolError(
            "Telegram callback answer is invalid",
            method="answerCallbackQuery",
        )
    return value


def _extract_retry_after(decoded: Any) -> int | None:
    if not isinstance(decoded, dict):
        return None
    params = decoded.get("parameters")
    if not isinstance(params, dict):
        return None
    return _validate_retry_after(params.get("retry_after"))


def _read_bounded(
    response: Any,
    *,
    method: str,
    status: int | None,
    deadline: float,
    monotonic: Callable[[], float],
) -> bytes:
    try:
        length = response.getheader("Content-Length")
    except Exception:
        length = None
    try:
        if length is not None and int(str(length).strip()) > MAX_RESPONSE_BYTES:
            raise TelegramProtocolError(
                f"Telegram {method} response too large", method=method, status=status
            )
    except TelegramProtocolError:
        raise
    except Exception:
        pass
    try:
        return read_bounded_body(
            response,
            max_bytes=MAX_RESPONSE_BYTES,
            deadline=deadline,
            chunk_size=_READ_CHUNK_SIZE,
            monotonic=monotonic,
        )
    except ValueError:
        raise TelegramProtocolError(
            f"Telegram {method} response too large", method=method, status=status
        ) from None
    except TypeError:
        raise TelegramProtocolError(
            f"Telegram {method} returned an invalid response",
            method=method,
            status=status,
        ) from None


def _decode_json(raw: bytes, *, method: str, status: int | None) -> Any:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise TelegramProtocolError(
            f"Telegram {method} returned invalid JSON", method=method, status=status
        ) from None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        raise TelegramProtocolError(
            f"Telegram {method} returned invalid JSON", method=method, status=status
        ) from None


def _check_result_shape(
    method: str,
    result: Any,
    *,
    expected_chat_id: int | None = None,
) -> Any:
    if method == "getMe":
        if not isinstance(result, dict):
            raise TelegramProtocolError(
                "Telegram getMe returned an invalid result", method=method
            )
        if not _is_int(result.get("id")):
            raise TelegramProtocolError(
                "Telegram getMe returned an invalid result", method=method
            )
        return result
    if method == "getUpdates":
        if not isinstance(result, list):
            raise TelegramProtocolError(
                "Telegram getUpdates returned an invalid result", method=method
            )
        for item in result:
            if not isinstance(item, dict) or not _is_int(item.get("update_id")):
                raise TelegramProtocolError(
                    "Telegram getUpdates returned an invalid result", method=method
                )
        return result
    if method in {"answerCallbackQuery", "setMyCommands"}:
        if result is not True:
            raise TelegramProtocolError(
                f"Telegram {method} returned an invalid result", method=method
            )
        return result
    if method == "sendMessage":
        if not isinstance(result, dict):
            raise TelegramProtocolError(
                "Telegram sendMessage returned an invalid result", method=method
            )
        message_id = result.get("message_id")
        chat = result.get("chat")
        chat_id = chat.get("id") if isinstance(chat, dict) else None
        if (
            not _is_int(message_id)
            or message_id <= 0
            or not _is_int(chat_id)
            or expected_chat_id is None
            or chat_id != expected_chat_id
        ):
            raise TelegramProtocolError(
                "Telegram sendMessage returned an invalid result", method=method
            )
        return result
    raise TelegramProtocolError("Telegram request rejected", method="")


class TelegramClient:
    def __init__(
        self,
        token: str,
        *,
        monotonic: Callable[[], float] | None = None,
    ) -> None:
        _validate_token(token)
        self._token = token
        self._monotonic = time.monotonic if monotonic is None else monotonic

    def _connection(self, timeout: float) -> http.client.HTTPSConnection:
        context = ssl.create_default_context()
        return http.client.HTTPSConnection(TELEGRAM_HOST, timeout=timeout, context=context)

    def _request(self, method: str, payload: dict[str, Any], timeout: int = 15) -> Any:
        if method not in _ALLOWED_METHODS:
            raise TelegramProtocolError("Telegram request rejected", method="")
        if "parse_mode" in payload:
            raise TelegramProtocolError("Telegram request rejected", method=method)
        body = urllib.parse.urlencode(payload).encode("utf-8")
        path = f"/bot{self._token}/{method}"
        headers = {
            "Content-Type": "application/x-www-form-urlencoded",
            "Content-Length": str(len(body)),
            "Connection": "close",
            "User-Agent": "byte-bot/0.1",
        }
        deadline = self._monotonic() + float(timeout)
        conn: http.client.HTTPSConnection | None = None
        response: Any | None = None
        try:
            try:
                conn = self._connection(
                    remaining_seconds(deadline, monotonic=self._monotonic)
                )
                conn.connect()
                remaining_seconds(deadline, monotonic=self._monotonic)
                bind_connection_deadline(
                    conn,
                    deadline,
                    monotonic=self._monotonic,
                )
            except TimeoutError:
                raise TelegramTransientError(
                    f"Telegram {method} connection failed", method=method
                ) from None
            except Exception:
                raise TelegramTransientError(
                    f"Telegram {method} connection failed", method=method
                ) from None
            try:
                conn.request("POST", path, body=body, headers=headers)
                remaining_seconds(deadline, monotonic=self._monotonic)
            except TimeoutError:
                if method == "sendMessage":
                    raise TelegramUncertainError(
                        f"Telegram {method} uncertain delivery", method=method
                    ) from None
                raise TelegramTransientError(
                    f"Telegram {method} connection failed", method=method
                ) from None
            except Exception:
                raise TelegramTransientError(
                    f"Telegram {method} connection failed", method=method
                ) from None
            try:
                response = conn.getresponse()
                remaining_seconds(deadline, monotonic=self._monotonic)
            except TimeoutError:
                if method == "sendMessage":
                    raise TelegramUncertainError(
                        f"Telegram {method} uncertain delivery", method=method
                    ) from None
                raise TelegramTransientError(
                    f"Telegram {method} connection failed", method=method
                ) from None
            except Exception:
                raise TelegramTransientError(
                    f"Telegram {method} connection failed", method=method
                ) from None
            status = int(response.status)
            if status in (301, 302, 303, 307, 308):
                raise TelegramProtocolError(
                    f"Telegram {method} redirect rejected", method=method, status=status
                )
            try:
                raw = _read_bounded(
                    response,
                    method=method,
                    status=status,
                    deadline=deadline,
                    monotonic=self._monotonic,
                )
            except TelegramProtocolError:
                raise
            except TimeoutError:
                if method == "sendMessage":
                    raise TelegramUncertainError(
                        f"Telegram {method} uncertain delivery", method=method
                    ) from None
                raise TelegramTransientError(
                    f"Telegram {method} connection failed", method=method
                ) from None
            except Exception:
                if method == "sendMessage":
                    raise TelegramUncertainError(
                        f"Telegram {method} uncertain delivery", method=method
                    ) from None
                raise TelegramTransientError(
                    f"Telegram {method} connection failed", method=method
                ) from None
            if status == 429:
                retry_after: int | None = None
                try:
                    decoded = _decode_json(raw, method=method, status=status)
                    retry_after = _extract_retry_after(decoded)
                except TelegramProtocolError:
                    retry_after = None
                suffix = f" retry_after={retry_after}" if retry_after is not None else ""
                raise TelegramRateLimitedError(
                    f"Telegram {method} rate limited{suffix}",
                    method=method,
                    status=status,
                    retry_after=retry_after,
                )
            if 500 <= status <= 599:
                raise TelegramTransientError(
                    f"Telegram {method} transient failure (HTTP {status})",
                    method=method,
                    status=status,
                )
            if 400 <= status <= 499:
                raise TelegramPermanentError(
                    f"Telegram {method} permanent failure (HTTP {status})",
                    method=method,
                    status=status,
                )
            if status != 200:
                raise TelegramProtocolError(
                    f"Telegram {method} returned an invalid response",
                    method=method,
                    status=status,
                )
            decoded = _decode_json(raw, method=method, status=status)
            if not isinstance(decoded, dict):
                raise TelegramProtocolError(
                    f"Telegram {method} returned invalid JSON", method=method, status=status
                )
            ok = decoded.get("ok")
            if ok is True:
                expected_chat_id: int | None = None
                if method == "sendMessage":
                    try:
                        expected_chat_id = int(str(payload["chat_id"]))
                    except (KeyError, TypeError, ValueError):
                        raise TelegramProtocolError(
                            "Telegram sendMessage request identity is invalid",
                            method=method,
                        ) from None
                return _check_result_shape(
                    method,
                    decoded.get("result"),
                    expected_chat_id=expected_chat_id,
                )
            if ok is False:
                error_code = decoded.get("error_code")
                code = error_code if _is_int(error_code) else None
                retry_after = _extract_retry_after(decoded)
                if code == 429:
                    suffix = f" retry_after={retry_after}" if retry_after is not None else ""
                    raise TelegramRateLimitedError(
                        f"Telegram {method} rate limited{suffix}",
                        method=method,
                        status=code,
                        retry_after=retry_after,
                    )
                if isinstance(code, int) and 500 <= code <= 599:
                    raise TelegramTransientError(
                        f"Telegram {method} transient failure (HTTP {code})",
                        method=method,
                        status=code,
                    )
                if isinstance(code, int) and 400 <= code <= 499:
                    raise TelegramPermanentError(
                        f"Telegram {method} permanent failure (HTTP {code})",
                        method=method,
                        status=code,
                    )
                raise TelegramPermanentError(
                    f"Telegram {method} request failed", method=method, status=code
                )
            raise TelegramProtocolError(
                f"Telegram {method} returned invalid JSON", method=method, status=status
            )
        finally:
            if response is not None:
                with contextlib.suppress(Exception):
                    response.close()
            if conn is not None:
                with contextlib.suppress(Exception):
                    conn.close()

    def get_me(self) -> dict[str, Any]:
        result = self._request("getMe", {})
        if not isinstance(result, dict):
            raise TelegramProtocolError(
                "Telegram getMe returned an invalid result", method="getMe"
            )
        return result

    def get_updates(
        self,
        offset: int,
        timeout: int,
        *,
        request_timeout: int | None = None,
    ) -> list[dict[str, Any]]:
        network_timeout = timeout + 10 if request_timeout is None else request_timeout
        if network_timeout < 1:
            raise ValueError("request_timeout must be at least 1 second")
        result = self._request(
            "getUpdates",
            {
                "offset": offset,
                "timeout": timeout,
                "allowed_updates": json.dumps(["message", "callback_query"]),
            },
            timeout=network_timeout,
        )
        if not isinstance(result, list):
            raise TelegramProtocolError(
                "Telegram getUpdates returned an invalid result", method="getUpdates"
            )
        return result

    def set_commands(self) -> None:
        commands = [
            {"command": command, "description": description}
            for command, description in BOT_COMMANDS
        ]
        self._request(
            "setMyCommands",
            {"commands": json.dumps(commands, separators=(",", ":"))},
        )

    def answer_callback_query(
        self,
        callback_query_id: str,
        *,
        text: str | None = None,
    ) -> None:
        query_id = _validate_callback_query_id(callback_query_id)
        answer = _validate_callback_answer(text)
        payload: dict[str, Any] = {"callback_query_id": query_id}
        if answer is not None:
            payload["text"] = answer
        self._request("answerCallbackQuery", payload)

    def send_message(self, chat_id: int, text: str) -> None:
        self._request(
            "sendMessage",
            {
                "chat_id": str(chat_id),
                "text": text[:4000],
                "disable_web_page_preview": "true",
            },
        )

    def send_navigation_message(self, chat_id: int, text: str) -> None:
        self._request(
            "sendMessage",
            {
                "chat_id": str(chat_id),
                "text": text[:4000],
                "disable_web_page_preview": "true",
                "reply_markup": NAVIGATION_REPLY_MARKUP,
            },
        )
