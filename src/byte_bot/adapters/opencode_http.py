"""Contract-checked, read-only OpenCode HTTP observation.

Only an explicitly configured loopback origin is contacted. The adapter issues
fixed read-only GET requests for server health, active-session identity, a bounded
newest-first session-presence list, bounded metadata, and bounded projected activity
needed to classify current work. It never starts OpenCode, follows redirects, stores
message content, reads arbitrary transcript/context routes, or reads the live
OpenCode database.
"""

from __future__ import annotations

import base64
import contextlib
import http.client
import ipaddress
import json
import math
import re
import ssl
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from byte_bot.adapters.opencode_service import (
    ManagedOpenCodeEndpoint,
    OpenCodeServiceDiscoveryError,
    discover_managed_services,
)
from byte_bot.http_deadline import (
    bind_connection_deadline,
    read_bounded_body,
    remaining_seconds,
)
from byte_bot.model import (
    Blocker,
    CollectionError,
    Event,
    Evidence,
    Freshness,
    Lifecycle,
    Session,
    SourceHealth,
    SourceStatus,
    Usage,
)

ADAPTER_NAME = "opencode-http"
FIELD_VERSION = "opencode-session-active-v1"
PRESENCE_FIELD_VERSION = "opencode-session-presence-v1"
USAGE_FIELD_VERSION = "opencode-session-metadata-v1"
WORKSPACE_FIELD_VERSION = "opencode-session-workspace-v1"
INTERVENTION_FIELD_VERSION = "opencode-pending-intervention-v1"
ACTIVITY_FIELD_VERSION = "opencode-session-activity-v1"
CAPABILITIES = ("sessions", "blockers", "source-health", "usage", "activity")
MAX_RESPONSE_BYTES = 64 * 1024
MAX_ACTIVITY_RESPONSE_BYTES = 128 * 1024
MAX_SESSIONS = 100
DEFAULT_EXPLICIT_ORIGIN = "http://127.0.0.1:49375"
INFO_PATH = "/api/info"
GLOBAL_HEALTH_PATH = "/global/health"
API_HEALTH_PATH = "/api/health"
ACTIVE_PATH = "/api/session/active"
V1_STATUS_PATH = "/session/status"
V1_QUESTION_PATH = "/question"
V1_SESSION_PATH_PREFIX = "/session/"
_SESSION_LIST_QUERY = "limit=20&order=desc"
SESSION_LIST_PATH = f"/api/session?{_SESSION_LIST_QUERY}"
SESSION_PATH_PREFIX = "/api/session/"
PERMISSION_SUFFIX = "/permission"
FORM_SUFFIX = "/form"
MESSAGE_SUFFIX = "/message"
_ACTIVITY_QUERY = "limit=2&order=desc"
_V1_ACTIVITY_QUERY = "limit=2"
_SESSION_ID_RE = re.compile(r"^ses[A-Za-z0-9_-]{1,125}$")
_MAX_USAGE_SESSIONS = 16
_MAX_INTERVENTION_SESSIONS = 16
_MAX_ACTIVITY_SESSIONS = 16
_MAX_IDLE_PROJECT_SESSIONS = 12
_MAX_PENDING_ITEMS = 32
_MAX_ACTIVITY_MESSAGES = 2
_MAX_ACTIVITY_PARTS = 64
_MAX_WORKSPACE_PATH = 4096
_MAX_USAGE_COUNT = (1 << 63) - 1


class _OpenCodeFailure(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(code)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class OpenCodeObservation:
    sessions: tuple[Session, ...] = ()
    blockers: tuple[Blocker, ...] = ()
    events: tuple[Event, ...] = ()
    errors: tuple[CollectionError, ...] = ()
    health: SourceHealth | None = None
    complete: bool | None = None
    interventions_complete: bool = False
    version: str | None = None


def normalize_loopback_origin(value: str) -> str:
    """Validate and canonicalize an exact numeric loopback HTTP(S) origin."""
    if not isinstance(value, str) or not value:
        raise ValueError("OpenCode URL must be a non-empty string")
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"}:
        raise ValueError("OpenCode URL must use http or https")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("OpenCode URL must not contain credentials")
    if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        raise ValueError("OpenCode URL must be an origin without path, query or fragment")
    if parsed.hostname is None:
        raise ValueError("OpenCode URL must include a host")
    try:
        host = ipaddress.ip_address(parsed.hostname)
    except ValueError:
        raise ValueError("OpenCode URL host must be a numeric loopback address") from None
    if not host.is_loopback:
        raise ValueError("OpenCode URL must use a loopback address")
    try:
        port = parsed.port
    except ValueError:
        raise ValueError("OpenCode URL has an invalid port") from None
    if port is None:
        raise ValueError("OpenCode URL must include an explicit port")
    literal = f"[{host.compressed}]" if host.version == 6 else host.compressed
    return f"{parsed.scheme}://{literal}:{port}"


def _http_get_json(
    base_url: str,
    path: str,
    password: str | None,
    timeout_seconds: float,
    *,
    monotonic: Callable[[], float] = time.monotonic,
) -> Any:
    origin = normalize_loopback_origin(base_url)
    if not _route_allowed(path):
        raise _OpenCodeFailure("route_not_allowed", "OpenCode route is not allowlisted")
    parsed = urlsplit(origin)
    host = parsed.hostname
    port = parsed.port
    if host is None or port is None:
        raise _OpenCodeFailure("invalid_source", "OpenCode source configuration is invalid")
    deadline = monotonic() + float(timeout_seconds)
    headers = {
        "Accept": "application/json",
        "Connection": "close",
        "User-Agent": "byte-bot/0.1",
    }
    if password is not None:
        credentials = f"opencode:{password}".encode()
        encoded = base64.b64encode(credentials).decode("ascii")
        headers["Authorization"] = f"Basic {encoded}"
    connection: http.client.HTTPConnection | None = None
    response: http.client.HTTPResponse | None = None
    try:
        initial_timeout = remaining_seconds(deadline, monotonic=monotonic)
        if parsed.scheme == "https":
            connection = http.client.HTTPSConnection(
                host,
                port,
                timeout=initial_timeout,
                context=ssl.create_default_context(),
            )
        else:
            connection = http.client.HTTPConnection(host, port, timeout=initial_timeout)
        connection.connect()
        remaining_seconds(deadline, monotonic=monotonic)
        bind_connection_deadline(connection, deadline, monotonic=monotonic)
        connection.request("GET", path, headers=headers)
        remaining_seconds(deadline, monotonic=monotonic)
        response = connection.getresponse()
        remaining_seconds(deadline, monotonic=monotonic)
        status = int(response.status)
        if status in {401, 403}:
            raise _OpenCodeFailure("unauthorized", "OpenCode HTTP request failed")
        if status != 200:
            raise _OpenCodeFailure("http_error", "OpenCode HTTP request failed")
        max_response_bytes = (
            MAX_ACTIVITY_RESPONSE_BYTES
            if urlsplit(path).path.endswith(MESSAGE_SUFFIX)
            else MAX_RESPONSE_BYTES
        )
        length = response.getheader("Content-Length")
        if length is not None:
            try:
                if int(str(length).strip()) > max_response_bytes:
                    raise _OpenCodeFailure(
                        "response_too_large",
                        "OpenCode response exceeded the byte limit",
                    )
            except _OpenCodeFailure:
                raise
            except (TypeError, ValueError):
                pass
        try:
            body = read_bounded_body(
                response,
                max_bytes=max_response_bytes,
                deadline=deadline,
                chunk_size=16 * 1024,
                monotonic=monotonic,
            )
        except ValueError as exc:
            raise _OpenCodeFailure(
                "response_too_large",
                "OpenCode response exceeded the byte limit",
            ) from exc
        except (TimeoutError, OSError, http.client.HTTPException, TypeError) as exc:
            raise _OpenCodeFailure(
                "unavailable",
                "OpenCode endpoint is unavailable",
            ) from exc
    except _OpenCodeFailure:
        raise
    except (TimeoutError, OSError, http.client.HTTPException) as exc:
        raise _OpenCodeFailure("unavailable", "OpenCode endpoint is unavailable") from exc
    finally:
        if response is not None:
            with contextlib.suppress(Exception):
                response.close()
        if connection is not None:
            with contextlib.suppress(OSError):
                connection.close()
    try:
        return json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise _OpenCodeFailure("malformed_response", "OpenCode returned invalid JSON") from None


def _valid_version(value: object) -> bool:
    return (
        isinstance(value, str)
        and bool(value)
        and len(value) <= 64
        and not any(ord(char) < 0x20 or 0x7F <= ord(char) <= 0x9F for char in value)
    )


def _valid_id(value: object) -> bool:
    return (
        isinstance(value, str)
        and bool(value)
        and len(value) <= 128
        and not any(ord(char) < 0x20 or 0x7F <= ord(char) <= 0x9F for char in value)
    )


def _valid_session_id(value: object) -> bool:
    return isinstance(value, str) and _SESSION_ID_RE.fullmatch(value) is not None


def _session_path(session_id: str) -> str:
    if not _valid_session_id(session_id):
        raise _OpenCodeFailure(
            "malformed_session",
            "OpenCode session entry was ignored",
        )
    return f"{SESSION_PATH_PREFIX}{session_id}"


def _session_subpath(session_id: str, suffix: str) -> str:
    if not _valid_session_id(session_id) or suffix not in {PERMISSION_SUFFIX, FORM_SUFFIX}:
        raise _OpenCodeFailure(
            "malformed_session",
            "OpenCode session entry was ignored",
        )
    return f"{SESSION_PATH_PREFIX}{session_id}{suffix}"


def _session_message_path(session_id: str) -> str:
    if not _valid_session_id(session_id):
        raise _OpenCodeFailure(
            "malformed_session",
            "OpenCode session entry was ignored",
        )
    return f"{SESSION_PATH_PREFIX}{session_id}{MESSAGE_SUFFIX}?{_ACTIVITY_QUERY}"


def _v1_session_message_path(session_id: str) -> str:
    if not _valid_session_id(session_id):
        raise _OpenCodeFailure(
            "malformed_session",
            "OpenCode session entry was ignored",
        )
    return f"{V1_SESSION_PATH_PREFIX}{session_id}{MESSAGE_SUFFIX}?{_V1_ACTIVITY_QUERY}"


def _route_allowed(path: str) -> bool:
    parsed = urlsplit(path)
    if parsed.scheme or parsed.netloc or parsed.fragment:
        return False
    route = parsed.path
    query = parsed.query
    if route in {
        INFO_PATH,
        GLOBAL_HEALTH_PATH,
        API_HEALTH_PATH,
        ACTIVE_PATH,
        V1_STATUS_PATH,
        V1_QUESTION_PATH,
    }:
        return not query
    if route == "/api/session":
        return query == _SESSION_LIST_QUERY
    if route.startswith(V1_SESSION_PATH_PREFIX) and route.endswith(MESSAGE_SUFFIX):
        native_id = route.removeprefix(V1_SESSION_PATH_PREFIX)[: -len(MESSAGE_SUFFIX)]
        return _valid_session_id(native_id) and query == _V1_ACTIVITY_QUERY
    if not route.startswith(SESSION_PATH_PREFIX):
        return False
    remainder = route.removeprefix(SESSION_PATH_PREFIX)
    if _valid_session_id(remainder):
        return not query
    if remainder.endswith(MESSAGE_SUFFIX):
        return (
            _valid_session_id(remainder[: -len(MESSAGE_SUFFIX)])
            and query == _ACTIVITY_QUERY
        )
    for suffix in (PERMISSION_SUFFIX, FORM_SUFFIX):
        if remainder.endswith(suffix):
            return _valid_session_id(remainder[: -len(suffix)]) and not query
    return False


def _pending_count(payload: object, *, kind: str) -> int:
    if not isinstance(payload, dict) or "data" not in payload:
        raise _OpenCodeFailure(
            f"malformed_{kind}",
            "OpenCode pending-intervention shape is unsupported",
        )
    data = payload["data"]
    if (
        not isinstance(data, list)
        or len(data) > _MAX_PENDING_ITEMS
        or any(not isinstance(item, dict) for item in data)
    ):
        raise _OpenCodeFailure(
            f"malformed_{kind}",
            "OpenCode pending-intervention shape is unsupported",
        )
    return len(data)


def _v1_running_data(payload: object) -> dict[str, dict[str, str]]:
    """Normalize the bounded OpenCode 1.x session-status map."""
    if not isinstance(payload, dict) or len(payload) > MAX_SESSIONS:
        raise _OpenCodeFailure(
            "malformed_v1_status",
            "OpenCode 1.x session-status shape is unsupported",
        )
    running: dict[str, dict[str, str]] = {}
    for native_id, status in payload.items():
        if not _valid_session_id(native_id) or not isinstance(status, dict):
            raise _OpenCodeFailure(
                "malformed_v1_status",
                "OpenCode 1.x session-status entry was ignored",
            )
        status_type = status.get("type")
        if status_type in {"busy", "retry"}:
            running[native_id] = {"type": "running"}
        elif status_type != "idle":
            raise _OpenCodeFailure(
                "malformed_v1_status",
                "OpenCode 1.x session-status entry was ignored",
            )
    return running


def _v1_question_count(payload: object, *, native_id: str) -> int:
    """Count only pending V1 questions tied to one validated session id."""
    if (
        not isinstance(payload, list)
        or len(payload) > _MAX_PENDING_ITEMS
        or any(not isinstance(item, dict) for item in payload)
    ):
        raise _OpenCodeFailure(
            "malformed_form",
            "OpenCode pending-input shape is unsupported",
        )
    count = 0
    for item in payload:
        session_id = item.get("sessionID")
        if not _valid_session_id(session_id):
            raise _OpenCodeFailure(
                "malformed_form",
                "OpenCode pending-input identity is unsupported",
            )
        if session_id == native_id:
            count += 1
    return count


def _intervention_blocker(
    *,
    source_id: str,
    native_id: str,
    session_id: str,
    project_id: str | None,
    kind: str,
    observed_at: datetime,
) -> Blocker:
    if kind == "permission":
        reason = "opencode_pending_permission"
        summary = "waiting for permission"
    elif kind == "form":
        reason = "opencode_pending_form"
        summary = "waiting for input"
    else:  # pragma: no cover - internal exhaustiveness guard
        raise ValueError("unsupported OpenCode intervention kind")
    return Blocker(
        id=f"{ADAPTER_NAME}:{source_id}/{native_id}/{kind}",
        reason=reason,
        summary=summary,
        session_id=session_id,
        project_id=project_id,
        observed_at=observed_at,
    )



_TOOL_ACTIVITY_LABELS = {
    "read": "reading-files",
    "glob": "finding-files",
    "grep": "searching-code",
    "search": "searching",
    "edit": "editing",
    "write": "writing",
    "patch": "editing",
    "apply_patch": "editing",
    "bash": "running-command",
    "shell": "running-command",
    "terminal": "running-command",
    "webfetch": "reading-web",
    "websearch": "searching-web",
}


def _activity_time(part: dict[str, Any], observed_at: datetime) -> datetime:
    raw_time = part.get("time")
    if not isinstance(raw_time, dict):
        return observed_at
    value = raw_time.get("created")
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value <= 0
    ):
        return observed_at
    try:
        moment = datetime.fromtimestamp(float(value) / 1000.0, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return observed_at
    if moment > observed_at + timedelta(minutes=5):
        return observed_at
    return moment


def _tool_activity(part: dict[str, Any]) -> tuple[str, str] | None:
    name = part.get("name")
    state = part.get("state")
    if not isinstance(name, str) or not isinstance(state, dict):
        return None
    status = state.get("status")
    if status in {"streaming", "running"}:
        activity_state = "RUNNING"
    elif status == "completed":
        activity_state = "DONE"
    elif status == "error":
        activity_state = "FAILED"
    else:
        activity_state = "UNKNOWN"
    label = _TOOL_ACTIVITY_LABELS.get(name.casefold(), "using-tool")
    return label, activity_state


def _message_activity(
    payload: object,
    *,
    source_id: str,
    native_id: str,
    session_id: str,
    observed_at: datetime,
) -> Event | None:
    if not isinstance(payload, dict) or "data" not in payload:
        raise _OpenCodeFailure(
            "malformed_session_activity",
            "OpenCode activity shape is unsupported",
        )
    data = payload.get("data")
    if (
        not isinstance(data, list)
        or len(data) > _MAX_ACTIVITY_MESSAGES
        or any(not isinstance(item, dict) for item in data)
    ):
        raise _OpenCodeFailure(
            "malformed_session_activity",
            "OpenCode activity shape is unsupported",
        )

    for message in data:
        if message.get("type") != "assistant":
            continue
        content = message.get("content")
        if (
            not isinstance(content, list)
            or len(content) > _MAX_ACTIVITY_PARTS
            or any(not isinstance(part, dict) for part in content)
        ):
            raise _OpenCodeFailure(
                "malformed_session_activity",
                "OpenCode activity shape is unsupported",
            )
        message_time = message.get("time")
        message_complete = (
            isinstance(message_time, dict)
            and isinstance(message_time.get("completed"), (int, float))
            and not isinstance(message_time.get("completed"), bool)
        )
        for part in reversed(content):
            part_type = part.get("type")
            label: str | None = None
            kind = "task"
            state = "RUNNING" if not message_complete else "DONE"
            if part_type == "tool":
                tool = _tool_activity(part)
                if tool is None:
                    continue
                label, state = tool
                kind = "tool"
            elif part_type == "reasoning":
                label = "thinking"
            elif part_type == "text":
                label = "drafting-response" if not message_complete else "response-ready"
            else:
                continue
            return Event(
                id=f"{ADAPTER_NAME}:{source_id}/{native_id}/activity",
                source_id=source_id,
                kind="session.activity",
                observed_at=observed_at,
                entity_id=session_id,
                occurred_at=_activity_time(part, observed_at),
                payload={"kind": kind, "label": label, "state": state},
                source_version=ACTIVITY_FIELD_VERSION,
            )
        if not message_complete:
            return Event(
                id=f"{ADAPTER_NAME}:{source_id}/{native_id}/activity",
                source_id=source_id,
                kind="session.activity",
                observed_at=observed_at,
                entity_id=session_id,
                occurred_at=observed_at,
                payload={"kind": "task", "label": "thinking", "state": "RUNNING"},
                source_version=ACTIVITY_FIELD_VERSION,
            )
    return None


def _v1_message_activity(
    payload: object,
    *,
    source_id: str,
    native_id: str,
    session_id: str,
    observed_at: datetime,
) -> Event | None:
    if (
        not isinstance(payload, list)
        or len(payload) > _MAX_ACTIVITY_MESSAGES
        or any(not isinstance(item, dict) for item in payload)
    ):
        raise _OpenCodeFailure(
            "malformed_session_activity",
            "OpenCode 1.x activity shape is unsupported",
        )

    normalized: list[dict[str, Any]] = []
    for message in payload:
        info = message.get("info")
        parts = message.get("parts")
        if not isinstance(info, dict) or not isinstance(parts, list):
            raise _OpenCodeFailure(
                "malformed_session_activity",
                "OpenCode 1.x activity shape is unsupported",
            )
        role = info.get("role")
        if role not in {"assistant", "user"}:
            raise _OpenCodeFailure(
                "malformed_session_activity",
                "OpenCode 1.x activity role is unsupported",
            )
        normalized.append(
            {
                "type": role,
                "time": info.get("time"),
                "content": parts,
            }
        )
    return _message_activity(
        {"data": normalized},
        source_id=source_id,
        native_id=native_id,
        session_id=session_id,
        observed_at=observed_at,
    )


def _read_session_activity(
    *,
    origin: str,
    native_id: str,
    session_id: str,
    source_id: str,
    observed_at: datetime,
    password: str | None,
    timeout_seconds: float,
    v1_contract: bool,
    fetch_json: Callable[[str, str, str | None, float], Any],
) -> Event | None:
    payload = fetch_json(
        origin,
        _session_message_path(native_id),
        password,
        timeout_seconds,
    )
    activity = _message_activity(
        payload,
        source_id=source_id,
        native_id=native_id,
        session_id=session_id,
        observed_at=observed_at,
    )
    if activity is not None or not v1_contract:
        return activity

    v1_payload = fetch_json(
        origin,
        _v1_session_message_path(native_id),
        password,
        timeout_seconds,
    )
    return _v1_message_activity(
        v1_payload,
        source_id=source_id,
        native_id=native_id,
        session_id=session_id,
        observed_at=observed_at,
    )


def _usage_count(value: object) -> int:
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or value < 0
        or value > _MAX_USAGE_COUNT
    ):
        raise _OpenCodeFailure(
            "malformed_session_metadata",
            "OpenCode session usage metadata was ignored",
        )
    return value


def _session_data(payload: object, *, native_id: str) -> dict[str, Any]:
    if not isinstance(payload, dict) or "data" not in payload:
        raise _OpenCodeFailure(
            "malformed_session_metadata",
            "OpenCode session metadata shape is unsupported",
        )
    data = payload["data"]
    if not isinstance(data, dict) or data.get("id") != native_id:
        raise _OpenCodeFailure(
            "malformed_session_metadata",
            "OpenCode session metadata identity did not match",
        )
    return data


def _session_list_data(payload: object) -> list[dict[str, Any]]:
    if not isinstance(payload, dict) or "data" not in payload:
        raise _OpenCodeFailure(
            "malformed_session_list",
            "OpenCode session-list shape is unsupported",
        )
    data = payload["data"]
    if not isinstance(data, list):
        raise _OpenCodeFailure(
            "malformed_session_list",
            "OpenCode session-list shape is unsupported",
        )
    if len(data) > 20:
        raise _OpenCodeFailure(
            "too_many_sessions",
            "OpenCode session-list limit exceeded",
        )
    if not all(isinstance(item, dict) for item in data):
        raise _OpenCodeFailure(
            "malformed_session_list",
            "OpenCode session-list shape is unsupported",
        )
    return data


def _session_updated_at(data: dict[str, Any]) -> datetime | None:
    time_data = data.get("time")
    if not isinstance(time_data, dict):
        return None
    value = time_data.get("updated")
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value < 0
    ):
        return None
    try:
        return datetime.fromtimestamp(float(value) / 1000.0, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return None


def _session_is_archived(data: dict[str, Any]) -> bool:
    time_data = data.get("time")
    return isinstance(time_data, dict) and time_data.get("archived") is not None


def _session_metadata(
    data: dict[str, Any],
    *,
    observed_at: datetime,
) -> tuple[str | None, str | None, Usage]:
    model: str | None = None
    provider: str | None = None
    model_ref = data.get("model")
    if model_ref is not None:
        if not isinstance(model_ref, dict):
            raise _OpenCodeFailure(
                "malformed_session_metadata",
                "OpenCode session model metadata was ignored",
            )
        model_value = model_ref.get("id")
        provider_value = model_ref.get("providerID")
        if not _valid_id(model_value) or not _valid_id(provider_value):
            raise _OpenCodeFailure(
                "malformed_session_metadata",
                "OpenCode session model metadata was ignored",
            )
        model = model_value
        provider = provider_value

    tokens = data.get("tokens")
    if not isinstance(tokens, dict) or not {
        "input",
        "output",
        "reasoning",
        "cache",
    }.issubset(tokens):
        raise _OpenCodeFailure(
            "malformed_session_metadata",
            "OpenCode session usage metadata was ignored",
        )
    cache = tokens["cache"]
    if not isinstance(cache, dict) or not {"read", "write"}.issubset(cache):
        raise _OpenCodeFailure(
            "malformed_session_metadata",
            "OpenCode session usage metadata was ignored",
        )

    cost = data.get("cost")
    if (
        isinstance(cost, bool)
        or not isinstance(cost, (int, float))
        or not math.isfinite(cost)
        or cost < 0
    ):
        raise _OpenCodeFailure(
            "malformed_session_metadata",
            "OpenCode session cost metadata was ignored",
        )

    return (
        model,
        provider,
        Usage(
            scope="session",
            mode="cumulative",
            measured_at=observed_at,
            input_tokens=_usage_count(tokens["input"]),
            output_tokens=_usage_count(tokens["output"]),
            cache_read_tokens=_usage_count(cache["read"]),
            cache_write_tokens=_usage_count(cache["write"]),
            reasoning_tokens=_usage_count(tokens["reasoning"]),
            cost_amount=float(cost),
            cost_currency="USD",
            cost_kind="estimated",
        ),
    )


def _session_workspace(data: dict[str, Any]) -> str:
    upstream_project = data.get("projectID")
    location = data.get("location")
    if (
        not _valid_id(upstream_project)
        or not isinstance(location, dict)
        or "directory" not in location
    ):
        raise _OpenCodeFailure(
            "malformed_session_workspace",
            "OpenCode session workspace metadata was ignored",
        )
    directory = location.get("directory")
    path = Path(directory) if isinstance(directory, str) else None
    if (
        not isinstance(directory, str)
        or not directory
        or len(directory) > _MAX_WORKSPACE_PATH
        or any(ord(char) < 0x20 or 0x7F <= ord(char) <= 0x9F for char in directory)
        or path is None
        or not path.is_absolute()
        or any(part in {".", ".."} for part in path.parts)
    ):
        raise _OpenCodeFailure(
            "malformed_session_workspace",
            "OpenCode session workspace metadata was ignored",
        )
    return directory


def _match_project_id(
    workspace: str,
    project_roots: tuple[tuple[str, str], ...],
) -> str | None:
    workspace_path = Path(workspace)
    candidates: list[tuple[int, str]] = []
    for project_id, root in project_roots:
        root_path = Path(root)
        if not root_path.is_absolute():
            continue
        try:
            workspace_path.relative_to(root_path)
        except ValueError:
            continue
        candidates.append((len(root_path.parts), project_id))
    if not candidates:
        return None
    longest = max(length for length, _ in candidates)
    matches = {project_id for length, project_id in candidates if length == longest}
    return next(iter(matches)) if len(matches) == 1 else None


def _idle_project_sessions(
    rows: list[dict[str, Any]],
    *,
    source_id: str,
    observed_at: datetime,
    project_roots: tuple[tuple[str, str], ...],
) -> tuple[Session, ...]:
    """Project-scoped idle presence from the bounded newest-first session list."""

    sessions: list[Session] = []
    seen_projects: set[str] = set()
    adapter_id = f"{ADAPTER_NAME}:{source_id}"
    for data in rows:
        if len(sessions) >= _MAX_IDLE_PROJECT_SESSIONS:
            break
        native_id = data.get("id")
        if not _valid_session_id(native_id) or _session_is_archived(data):
            continue
        try:
            workspace = _session_workspace(data)
        except _OpenCodeFailure:
            continue
        project_id = _match_project_id(workspace, project_roots)
        if project_id is None or project_id in seen_projects:
            continue

        model: str | None = None
        provider: str | None = None
        usage: Usage | None = None
        evidence = [
            Evidence(
                source_kind=ADAPTER_NAME,
                source_id=source_id,
                field_version=PRESENCE_FIELD_VERSION,
                observed_at=observed_at,
            ),
            Evidence(
                source_kind=ADAPTER_NAME,
                source_id=source_id,
                field_version=WORKSPACE_FIELD_VERSION,
                observed_at=observed_at,
            ),
        ]
        try:
            model, provider, usage = _session_metadata(
                data,
                observed_at=observed_at,
            )
        except _OpenCodeFailure:
            pass
        else:
            evidence.append(
                Evidence(
                    source_kind=ADAPTER_NAME,
                    source_id=source_id,
                    field_version=USAGE_FIELD_VERSION,
                    observed_at=observed_at,
                )
            )

        session_id = f"{adapter_id}/{native_id}"
        sessions.append(
            Session(
                id=session_id,
                adapter_instance_id=adapter_id,
                native_id=native_id,
                work_id=native_id,
                project_id=project_id,
                model=model,
                provider=provider,
                lifecycle=Lifecycle.IDLE,
                freshness=Freshness.FRESH,
                observed_at=observed_at,
                last_activity_at=_session_updated_at(data),
                usage=usage,
                evidence=tuple(evidence),
            )
        )
        seen_projects.add(project_id)

    return tuple(sessions)


def _failure(
    source_id: str,
    failure: _OpenCodeFailure,
    observed_at: datetime,
    *,
    version: str | None = None,
) -> OpenCodeObservation:
    return OpenCodeObservation(
        errors=(
            CollectionError(
                code=failure.code,
                message=failure.message,
                source_id=source_id,
            ),
        ),
        health=SourceHealth(
            source_id=source_id,
            status=SourceStatus.ERROR,
            detail=failure.message,
            observed_at=observed_at,
        ),
        version=version,
    )


def _server_version(
    *,
    origin: str,
    password: str | None,
    timeout_seconds: float,
    fetch_json: Callable[[str, str, str | None, float], Any],
) -> tuple[str, bool]:
    """Read the smallest compatible OpenCode health/version contract."""

    fallback_codes = {"http_error", "malformed_response", "malformed_info"}
    last_failure: _OpenCodeFailure | None = None
    for path in (INFO_PATH, GLOBAL_HEALTH_PATH, API_HEALTH_PATH):
        try:
            payload = fetch_json(origin, path, password, timeout_seconds)
        except _OpenCodeFailure as exc:
            if exc.code not in fallback_codes:
                raise
            last_failure = exc
            continue

        if not isinstance(payload, dict):
            last_failure = _OpenCodeFailure(
                "malformed_info",
                "OpenCode health/version shape is unsupported",
            )
            continue

        if path != INFO_PATH:
            healthy = payload.get("healthy")
            if healthy is False:
                raise _OpenCodeFailure(
                    "unhealthy",
                    "OpenCode server reported unhealthy",
                )
            if healthy is not True:
                last_failure = _OpenCodeFailure(
                    "malformed_info",
                    "OpenCode health/version shape is unsupported",
                )
                continue

        version = payload.get("version")
        if _valid_version(version):
            return version, path == GLOBAL_HEALTH_PATH

        last_failure = _OpenCodeFailure(
            "malformed_info",
            "OpenCode health/version shape is unsupported",
        )

    raise last_failure or _OpenCodeFailure(
        "malformed_info",
        "OpenCode health/version shape is unsupported",
    )


def _managed_server_version(
    candidate: ManagedOpenCodeEndpoint,
    *,
    timeout_seconds: float,
    fetch_json: Callable[[str, str, str | None, float], Any],
) -> tuple[str, str]:
    try:
        origin = normalize_loopback_origin(candidate.url)
    except ValueError as exc:
        raise _OpenCodeFailure(
            "managed_service_invalid",
            "OpenCode managed-service registration has an invalid URL",
        ) from exc
    payload = fetch_json(origin, INFO_PATH, candidate.password, timeout_seconds)
    if not isinstance(payload, dict):
        raise _OpenCodeFailure(
            "managed_service_stale",
            "OpenCode managed-service registration did not match the running service",
        )
    version = payload.get("version")
    pid = payload.get("pid")
    if not _valid_version(version) or not isinstance(pid, int) or isinstance(pid, bool):
        raise _OpenCodeFailure(
            "managed_service_stale",
            "OpenCode managed-service registration did not match the running service",
        )
    if pid != candidate.pid or (
        candidate.version is not None and version != candidate.version
    ):
        raise _OpenCodeFailure(
            "managed_service_stale",
            "OpenCode managed-service registration did not match the running service",
        )
    return origin, version


def _resolve_connection(
    *,
    base_url: str | None,
    timeout_seconds: float,
    fetch_json: Callable[[str, str, str | None, float], Any],
    discover_services: Callable[[], tuple[ManagedOpenCodeEndpoint, ...]],
) -> tuple[str, str | None, str, bool]:
    explicit_failure: _OpenCodeFailure | None = None
    if base_url is not None:
        origin = normalize_loopback_origin(base_url)
        try:
            version, v1_contract = _server_version(
                origin=origin,
                password=None,
                timeout_seconds=timeout_seconds,
                fetch_json=fetch_json,
            )
        except _OpenCodeFailure as exc:
            if exc.code not in {
                "unauthorized",
                "unavailable",
                "http_error",
                "malformed_response",
            }:
                raise
            explicit_failure = exc
        else:
            return origin, None, version, v1_contract

    try:
        candidates = discover_services()
    except OpenCodeServiceDiscoveryError as exc:
        raise _OpenCodeFailure(exc.code, exc.message) from exc

    managed_failures: list[_OpenCodeFailure] = []
    for candidate in candidates:
        try:
            origin, version = _managed_server_version(
                candidate,
                timeout_seconds=timeout_seconds,
                fetch_json=fetch_json,
            )
        except _OpenCodeFailure as exc:
            managed_failures.append(exc)
            continue
        return origin, candidate.password, version, False

    if explicit_failure is not None:
        raise explicit_failure
    if managed_failures:
        raise managed_failures[0]

    # A source with no explicit URL is the normal managed-V2 setup. If no
    # registration exists, retain one deterministic V1 compatibility endpoint.
    if base_url is None:
        try:
            version, v1_contract = _server_version(
                origin=DEFAULT_EXPLICIT_ORIGIN,
                password=None,
                timeout_seconds=timeout_seconds,
                fetch_json=fetch_json,
            )
        except _OpenCodeFailure as exc:
            if exc.code == "unauthorized":
                raise
            raise _OpenCodeFailure(
                "managed_service_unavailable",
                "No running OpenCode managed service or V1 compatibility endpoint was discovered",
            ) from exc
        return DEFAULT_EXPLICIT_ORIGIN, None, version, v1_contract

    raise _OpenCodeFailure(
        "managed_service_unavailable",
        "No running OpenCode managed service was discovered",
    )


def observe_opencode(
    *,
    source_id: str,
    base_url: str | None,
    timeout_seconds: float = 3.0,
    now: datetime | None = None,
    project_roots: tuple[tuple[str, str], ...] = (),
    fetch_json: Callable[[str, str, str | None, float], Any] = _http_get_json,
    discover_services: Callable[[], tuple[ManagedOpenCodeEndpoint, ...]] = (
        discover_managed_services
    ),
) -> OpenCodeObservation:
    """Observe compatible OpenCode active-session contracts with bounded reads."""
    observed_at = now or datetime.now(UTC)
    version: str | None = None
    try:
        origin, password, version, v1_contract = _resolve_connection(
            base_url=base_url,
            timeout_seconds=timeout_seconds,
            fetch_json=fetch_json,
            discover_services=discover_services,
        )
        active = fetch_json(origin, ACTIVE_PATH, password, timeout_seconds)
        if not isinstance(active, dict) or "data" not in active:
            raise _OpenCodeFailure(
                "malformed_active",
                "OpenCode active-session shape is unsupported",
            )
        data = active["data"]
        if not isinstance(data, dict):
            raise _OpenCodeFailure(
                "malformed_active",
                "OpenCode active-session shape is unsupported",
            )
        if len(data) > MAX_SESSIONS:
            raise _OpenCodeFailure(
                "too_many_sessions",
                "OpenCode active-session limit exceeded",
            )

        v1_status_failure: _OpenCodeFailure | None = None
        if not data and v1_contract:
            try:
                v1_status = fetch_json(
                    origin,
                    V1_STATUS_PATH,
                    password,
                    timeout_seconds,
                )
                data = _v1_running_data(v1_status)
            except _OpenCodeFailure as exc:
                if exc.code not in {"http_error", "malformed_response"}:
                    v1_status_failure = exc

        sessions: list[Session] = []
        blockers: list[Blocker] = []
        events: list[Event] = []
        errors: list[CollectionError] = []
        active_complete = True
        interventions_complete = True
        metadata_attempts = 0
        intervention_attempts = 0
        activity_attempts = 0
        v1_questions_loaded = False
        v1_questions: object = None
        if v1_status_failure is not None:
            errors.append(
                CollectionError(
                    code=v1_status_failure.code,
                    message=v1_status_failure.message,
                    source_id=source_id,
                )
            )

        if not data and project_roots:
            try:
                listed_payload = fetch_json(
                    origin,
                    SESSION_LIST_PATH,
                    password,
                    timeout_seconds,
                )
                listed_rows = _session_list_data(listed_payload)
            except _OpenCodeFailure as exc:
                if exc.code not in {"http_error", "malformed_response"}:
                    errors.append(
                        CollectionError(
                            code=exc.code,
                            message=exc.message,
                            source_id=source_id,
                        )
                    )
            else:
                idle_sessions = list(
                    _idle_project_sessions(
                        listed_rows,
                        source_id=source_id,
                        observed_at=observed_at,
                        project_roots=project_roots,
                    )
                )
                for index, session in enumerate(idle_sessions):
                    if activity_attempts >= _MAX_ACTIVITY_SESSIONS:
                        break
                    activity_attempts += 1
                    try:
                        activity = _read_session_activity(
                            origin=origin,
                            native_id=session.native_id,
                            session_id=session.id,
                            source_id=source_id,
                            observed_at=observed_at,
                            password=password,
                            timeout_seconds=timeout_seconds,
                            v1_contract=v1_contract,
                            fetch_json=fetch_json,
                        )
                    except _OpenCodeFailure as exc:
                        if exc.code not in {
                            "http_error",
                            "malformed_response",
                            "malformed_session_activity",
                        }:
                            errors.append(
                                CollectionError(
                                    code=exc.code,
                                    message=exc.message,
                                    source_id=source_id,
                                )
                            )
                        continue
                    if (
                        activity is None
                        or activity.payload.get("state") != "RUNNING"
                    ):
                        continue
                    events.append(activity)
                    idle_sessions[index] = replace(
                        session,
                        lifecycle=Lifecycle.RUNNING,
                    )
                sessions.extend(idle_sessions)

        for native_id, record in sorted(data.items(), key=lambda item: str(item[0])):
            if (
                not _valid_session_id(native_id)
                or not isinstance(record, dict)
                or record.get("type") != "running"
            ):
                active_complete = False
                interventions_complete = False
                errors.append(
                    CollectionError(
                        code="malformed_session",
                        message="OpenCode session entry was ignored",
                        source_id=source_id,
                    )
                )
                continue

            model: str | None = None
            provider: str | None = None
            usage: Usage | None = None
            project_id: str | None = None
            evidence = [
                Evidence(
                    source_kind=ADAPTER_NAME,
                    source_id=source_id,
                    field_version=FIELD_VERSION,
                    observed_at=observed_at,
                )
            ]
            if metadata_attempts < _MAX_USAGE_SESSIONS:
                metadata_attempts += 1
                try:
                    metadata = fetch_json(
                        origin,
                        _session_path(native_id),
                        password,
                        timeout_seconds,
                    )
                    session_data = _session_data(metadata, native_id=native_id)
                except _OpenCodeFailure as exc:
                    errors.append(
                        CollectionError(
                            code=exc.code,
                            message=exc.message,
                            source_id=source_id,
                        )
                    )
                else:
                    try:
                        model, provider, usage = _session_metadata(
                            session_data,
                            observed_at=observed_at,
                        )
                        evidence.append(
                            Evidence(
                                source_kind=ADAPTER_NAME,
                                source_id=source_id,
                                field_version=USAGE_FIELD_VERSION,
                                observed_at=observed_at,
                            )
                        )
                    except _OpenCodeFailure as exc:
                        errors.append(
                            CollectionError(
                                code=exc.code,
                                message=exc.message,
                                source_id=source_id,
                            )
                        )
                    try:
                        workspace = _session_workspace(session_data)
                        project_id = _match_project_id(workspace, project_roots)
                        evidence.append(
                            Evidence(
                                source_kind=ADAPTER_NAME,
                                source_id=source_id,
                                field_version=WORKSPACE_FIELD_VERSION,
                                observed_at=observed_at,
                            )
                        )
                    except _OpenCodeFailure as exc:
                        errors.append(
                            CollectionError(
                                code=exc.code,
                                message=exc.message,
                                source_id=source_id,
                            )
                        )

            adapter_id = f"{ADAPTER_NAME}:{source_id}"
            session_id = f"{adapter_id}/{native_id}"
            lifecycle = Lifecycle.RUNNING
            intervention_observed = False
            if intervention_attempts < _MAX_INTERVENTION_SESSIONS:
                intervention_attempts += 1
                for kind, suffix in (
                    ("permission", PERMISSION_SUFFIX),
                    ("form", FORM_SUFFIX),
                ):
                    pending_error: _OpenCodeFailure | None = None
                    try:
                        pending = fetch_json(
                            origin,
                            _session_subpath(native_id, suffix),
                            password,
                            timeout_seconds,
                        )
                        count = _pending_count(pending, kind=kind)
                    except _OpenCodeFailure as exc:
                        pending_error = exc
                        if v1_contract and kind == "form" and exc.code in {
                            "http_error",
                            "malformed_response",
                            "malformed_form",
                        }:
                            try:
                                if not v1_questions_loaded:
                                    v1_questions = fetch_json(
                                        origin,
                                        V1_QUESTION_PATH,
                                        password,
                                        timeout_seconds,
                                    )
                                    v1_questions_loaded = True
                                count = _v1_question_count(
                                    v1_questions,
                                    native_id=native_id,
                                )
                            except _OpenCodeFailure as fallback_exc:
                                if fallback_exc.code not in {
                                    "http_error",
                                    "malformed_response",
                                }:
                                    pending_error = fallback_exc
                            else:
                                pending_error = None
                    if pending_error is not None:
                        interventions_complete = False
                        errors.append(
                            CollectionError(
                                code=pending_error.code,
                                message=pending_error.message,
                                source_id=source_id,
                            )
                        )
                        continue
                    intervention_observed = True
                    if count:
                        lifecycle = Lifecycle.BLOCKED
                        blockers.append(
                            _intervention_blocker(
                                source_id=source_id,
                                native_id=native_id,
                                session_id=session_id,
                                project_id=project_id,
                                kind=kind,
                                observed_at=observed_at,
                            )
                        )
            else:
                interventions_complete = False

            if intervention_observed:
                evidence.append(
                    Evidence(
                        source_kind=ADAPTER_NAME,
                        source_id=source_id,
                        field_version=INTERVENTION_FIELD_VERSION,
                        observed_at=observed_at,
                    )
                )

            if lifecycle is Lifecycle.RUNNING and activity_attempts < _MAX_ACTIVITY_SESSIONS:
                activity_attempts += 1
                try:
                    activity = _read_session_activity(
                        origin=origin,
                        native_id=native_id,
                        session_id=session_id,
                        source_id=source_id,
                        observed_at=observed_at,
                        password=password,
                        timeout_seconds=timeout_seconds,
                        v1_contract=v1_contract,
                        fetch_json=fetch_json,
                    )
                except _OpenCodeFailure as exc:
                    errors.append(
                        CollectionError(
                            code=exc.code,
                            message=exc.message,
                            source_id=source_id,
                        )
                    )
                else:
                    if activity is not None:
                        events.append(activity)

            sessions.append(
                Session(
                    id=session_id,
                    adapter_instance_id=adapter_id,
                    native_id=native_id,
                    work_id=native_id,
                    project_id=project_id,
                    model=model,
                    provider=provider,
                    lifecycle=lifecycle,
                    freshness=Freshness.FRESH,
                    observed_at=observed_at,
                    usage=usage,
                    evidence=tuple(evidence),
                )
            )

        valid_sessions = len(sessions)
        if valid_sessions > _MAX_USAGE_SESSIONS:
            errors.append(
                CollectionError(
                    code="usage_enrichment_limit",
                    message="Some OpenCode sessions omitted usage enrichment",
                    source_id=source_id,
                )
            )
        if valid_sessions > _MAX_INTERVENTION_SESSIONS:
            errors.append(
                CollectionError(
                    code="intervention_enrichment_limit",
                    message="Some OpenCode sessions omitted intervention enrichment",
                    source_id=source_id,
                )
            )
        running_sessions = sum(
            session.lifecycle is Lifecycle.RUNNING for session in sessions
        )
        if running_sessions > _MAX_ACTIVITY_SESSIONS:
            errors.append(
                CollectionError(
                    code="activity_enrichment_limit",
                    message="Some OpenCode sessions omitted activity enrichment",
                    source_id=source_id,
                )
            )
        degraded = bool(errors)
        return OpenCodeObservation(
            sessions=tuple(sessions),
            blockers=tuple(blockers),
            events=tuple(events),
            errors=tuple(errors),
            health=SourceHealth(
                source_id=source_id,
                status=(SourceStatus.DEGRADED if degraded else SourceStatus.OK),
                detail=("OpenCode observation was partial" if degraded else None),
                observed_at=observed_at,
            ),
            complete=active_complete,
            interventions_complete=interventions_complete,
            version=version,
        )
    except _OpenCodeFailure as exc:
        return _failure(source_id, exc, observed_at, version=version)
    except (ValueError, TypeError):
        return _failure(
            source_id,
            _OpenCodeFailure(
                "invalid_source",
                "OpenCode source configuration is invalid",
            ),
            observed_at,
            version=version,
        )
