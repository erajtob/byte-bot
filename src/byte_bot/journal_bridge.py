"""Generic bounded journal/structured-event bridge (B14).

Reads selected journal files through the existing
``JournalCursor``/``JournalResult`` bounded reader and maps only documented
``docs/structured-source.md`` observation-journal v1 records into typed
``Session``/``Blocker``/``Check``/``Event`` observations.

Unknown, malformed or legacy text lines remain opaque/advisory. They never
imply success, completion, lifecycle transitions or cleared blockers.
Journal content is untrusted data: it cannot select commands, adapters,
paths or projects. Source identity comes only from local configuration.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from byte_bot.model import (
    Blocker,
    Check,
    CheckResult,
    CheckScope,
    CollectionError,
    Event,
    Evidence,
    Freshness,
    Lifecycle,
    ModelWarning,
    Session,
    SessionRole,
    SourceHealth,
    SourceStatus,
    Usage,
)
from byte_bot.projects import (
    JournalCursor,
    baseline_journal_cursor,
    read_journal,
)

SOURCE_KIND = "journal"
FIELD_VERSION = "structured-source-v1"
SUPPORTED_SCHEMA = 1

ALLOWED_KINDS = frozenset({"session", "blocker", "check", "activity", "remove_session"})

KNOWN_LIFECYCLES = frozenset(
    {
        "UNKNOWN",
        "RUNNING",
        "IDLE",
        "QUEUED",
        "READY",
        "BLOCKED",
        "DONE",
        "FAILED",
        "SUPERSEDED",
    }
)
KNOWN_ROLES = frozenset({"WORKER", "COORDINATOR", "UNKNOWN"})
KNOWN_CHECK_RESULTS = frozenset({"UNKNOWN", "PENDING", "PASS", "FAIL"})
KNOWN_ACTIVITY_KINDS = frozenset({"tool", "task"})
KNOWN_ACTIVITY_STATES = frozenset({"RUNNING", "DONE", "FAILED", "UNKNOWN"})

ENVELOPE_KEYS = frozenset(
    {"schema", "producer_id", "stream_id", "sequence", "occurred_at", "kind", "data"}
)

SESSION_REQUIRED = frozenset({"native_id", "work_id", "lifecycle"})
SESSION_OPTIONAL = frozenset(
    {
        "role",
        "parent_id",
        "replaces_id",
        "title",
        "model",
        "provider",
        "last_activity_at",
        "usage",
    }
)
BLOCKER_REQUIRED = frozenset({"id", "summary", "resolved"})
BLOCKER_OPTIONAL = frozenset({"session_id", "reason"})
CHECK_REQUIRED = frozenset({"id", "name", "result"})
CHECK_OPTIONAL = frozenset({"session_id", "commit", "summary"})
ACTIVITY_REQUIRED = frozenset({"session_id", "kind", "label", "state"})
REMOVE_KEYS = frozenset({"native_id"})

MAX_SEEN = 1000
MAX_NATIVE_SESSIONS = 1000
MAX_RETIRED = 32
MAX_ID_LEN = 128
MAX_MODEL_ID_LEN = 512
MAX_LABEL_LEN = 256
MAX_ACTIVITY_LABEL_LEN = 64
_ACTIVITY_LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")


class _Invalid(Exception):
    def __init__(self, code: str, field: str) -> None:
        super().__init__(code)
        self.code = code
        self.field = field


class _Halt(Exception):
    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


def _has_control(text: str) -> bool:
    for char in text:
        code = ord(char)
        if code < 0x20 or 0x7F <= code <= 0x9F:
            return True
    return False


def _check_id_value(value: Any) -> str:
    if not isinstance(value, str) or not value:
        raise _Invalid("invalid_id", "id")
    if len(value) > MAX_ID_LEN or _has_control(value):
        raise _Invalid("invalid_id", "id")
    return value


def _check_label(value: Any, *, allow_empty: bool = True) -> str:
    if not isinstance(value, str):
        raise _Invalid("invalid_text", "text")
    if not allow_empty and not value:
        raise _Invalid("invalid_text", "text")
    if len(value) > MAX_LABEL_LEN or _has_control(value):
        raise _Invalid("invalid_text", "text")
    return value


def _check_optional_label(value: Any) -> str | None:
    if value is None:
        return None
    return _check_label(value)


def _check_optional_id(value: Any) -> str | None:
    if value is None:
        return None
    return _check_id_value(value)


def _check_activity_label(value: Any) -> str:
    if not isinstance(value, str) or not _ACTIVITY_LABEL_RE.fullmatch(value):
        raise _Invalid("invalid_activity", "data.label")
    return value


def _parse_occurred_at(value: Any) -> datetime:
    if not isinstance(value, str) or not value:
        raise _Invalid("invalid_time", "occurred_at")
    if not value.endswith(("Z", "z")):
        raise _Invalid("invalid_time", "occurred_at")
    text = value[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        raise _Invalid("invalid_time", "occurred_at") from None
    if parsed.tzinfo is None:
        raise _Invalid("invalid_time", "occurred_at") from None
    return parsed.astimezone(UTC)


def _parse_optional_time(value: Any) -> datetime | None:
    if value is None:
        return None
    return _parse_occurred_at(value)


def _canonical_hash(kind: str, data: dict[str, Any]) -> str:
    canonical = json.dumps(
        {"kind": kind, "data": data}, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _validate_usage(value: Any) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise _Invalid("invalid_usage", "data.usage")
    allowed = frozenset(
        {
            "scope",
            "mode",
            "measured_at",
            "request_id",
            "model",
            "provider",
            "input_tokens",
            "output_tokens",
            "cache_read_tokens",
            "cache_write_tokens",
            "reasoning_tokens",
            "total_tokens",
            "request_count",
            "message_count",
            "context_used_tokens",
            "context_limit_tokens",
            "duration_seconds",
            "reported_cost",
            "currency",
            "cost_kind",
            "cache_in_input",
            "reasoning_in_output",
        }
    )
    if set(value) - allowed:
        raise _Invalid("unknown_fields", "data.usage")

    scope = value.get("scope")
    mode = value.get("mode")
    measured = value.get("measured_at")
    if scope not in ("request", "turn", "session"):
        raise _Invalid("invalid_usage", "data.usage.scope")
    if mode not in ("cumulative", "delta"):
        raise _Invalid("invalid_usage", "data.usage.mode")
    measured_at = _parse_occurred_at(measured)

    request_id = _check_optional_id(value.get("request_id"))
    model_name = _check_optional_label(value.get("model"))
    provider = _check_optional_label(value.get("provider"))
    if mode == "delta" and request_id is None:
        raise _Invalid("invalid_usage", "data.usage.request_id")

    counters: dict[str, int | None] = {}
    for key in (
        "input_tokens",
        "output_tokens",
        "cache_read_tokens",
        "cache_write_tokens",
        "reasoning_tokens",
        "total_tokens",
        "request_count",
        "message_count",
        "context_used_tokens",
        "context_limit_tokens",
    ):
        item = value.get(key)
        if item is not None and (
            isinstance(item, bool) or not isinstance(item, int) or item < 0
        ):
            raise _Invalid("invalid_usage", f"data.usage.{key}")
        counters[key] = item

    numeric: dict[str, float | int | None] = {}
    for key in ("duration_seconds", "reported_cost"):
        item = value.get(key)
        if item is not None and (
            isinstance(item, bool)
            or not isinstance(item, (int, float))
            or not math.isfinite(float(item))
            or item < 0
        ):
            raise _Invalid("invalid_usage", f"data.usage.{key}")
        numeric[key] = item

    currency = value.get("currency")
    cost_kind = value.get("cost_kind")
    if currency is not None and (
        not isinstance(currency, str)
        or len(currency) != 3
        or not currency.isupper()
        or not currency.isalpha()
    ):
        raise _Invalid("invalid_usage", "data.usage.currency")
    if cost_kind is not None and cost_kind not in ("reported", "estimated"):
        raise _Invalid("invalid_usage", "data.usage.cost_kind")
    if numeric["reported_cost"] is not None and (
        currency is None or cost_kind is None or scope is None
    ):
        raise _Invalid("invalid_usage", "data.usage.reported_cost")
    context_used = counters["context_used_tokens"]
    context_limit = counters["context_limit_tokens"]
    if (context_used is None) != (context_limit is None):
        raise _Invalid("invalid_usage", "data.usage.context")
    if context_limit is not None and context_limit <= 0:
        raise _Invalid("invalid_usage", "data.usage.context_limit_tokens")

    for key in ("cache_in_input", "reasoning_in_output"):
        item = value.get(key)
        if item is not None and not isinstance(item, bool):
            raise _Invalid("invalid_usage", f"data.usage.{key}")

    return {
        "scope": scope,
        "mode": mode,
        "measured_at": measured_at,
        "request_id": request_id,
        "model": model_name,
        "provider": provider,
        **counters,
        **numeric,
        "currency": currency,
        "cost_kind": cost_kind,
        "cache_in_input": value.get("cache_in_input"),
        "reasoning_in_output": value.get("reasoning_in_output"),
    }


def _validate_session_data(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise _Invalid("invalid_data", "data")
    keys = set(data)
    if not keys >= SESSION_REQUIRED:
        raise _Invalid("missing_fields", "data")
    if keys - (SESSION_REQUIRED | SESSION_OPTIONAL):
        raise _Invalid("unknown_fields", "data")
    native_id = _check_id_value(data.get("native_id"))
    work_id = _check_id_value(data.get("work_id"))
    lifecycle_raw = data.get("lifecycle")
    if not isinstance(lifecycle_raw, str):
        raise _Invalid("invalid_lifecycle", "data.lifecycle")
    role_raw = data.get("role", None)
    if role_raw is not None and not isinstance(role_raw, str):
        raise _Invalid("invalid_role", "data.role")
    parent_id = _check_optional_id(data.get("parent_id"))
    replaces_id = _check_optional_id(data.get("replaces_id"))
    title = _check_optional_label(data.get("title"))
    model_name = _check_optional_label(data.get("model"))
    provider = _check_optional_label(data.get("provider"))
    last_activity = _parse_optional_time(data.get("last_activity_at"))
    usage = _validate_usage(data.get("usage"))
    return {
        "native_id": native_id,
        "work_id": work_id,
        "lifecycle_raw": lifecycle_raw,
        "role_raw": role_raw,
        "parent_id": parent_id,
        "replaces_id": replaces_id,
        "title": title,
        "model": model_name,
        "provider": provider,
        "last_activity_at": last_activity,
        "usage": usage,
    }


def _validate_activity_data(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise _Invalid("invalid_data", "data")
    keys = set(data)
    if keys != ACTIVITY_REQUIRED:
        if not keys >= ACTIVITY_REQUIRED:
            raise _Invalid("missing_fields", "data")
        raise _Invalid("unknown_fields", "data")
    session_id = _check_id_value(data.get("session_id"))
    kind = data.get("kind")
    if kind not in KNOWN_ACTIVITY_KINDS:
        raise _Invalid("invalid_activity", "data.kind")
    label = _check_activity_label(data.get("label"))
    state_raw = data.get("state")
    if not isinstance(state_raw, str):
        raise _Invalid("invalid_activity", "data.state")
    state = state_raw.upper()
    if state not in KNOWN_ACTIVITY_STATES:
        raise _Invalid("invalid_activity", "data.state")
    return {
        "session_id": session_id,
        "kind": kind,
        "label": label,
        "state": state,
    }


def _validate_blocker_data(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise _Invalid("invalid_data", "data")
    keys = set(data)
    if not keys >= BLOCKER_REQUIRED:
        raise _Invalid("missing_fields", "data")
    if keys - (BLOCKER_REQUIRED | BLOCKER_OPTIONAL):
        raise _Invalid("unknown_fields", "data")
    record_id = _check_id_value(data.get("id"))
    summary = data.get("summary")
    if not isinstance(summary, str):
        raise _Invalid("invalid_text", "data.summary")
    _check_label(summary)
    resolved = data.get("resolved")
    if not isinstance(resolved, bool):
        raise _Invalid("invalid_resolved", "data.resolved")
    session_id = _check_optional_id(data.get("session_id"))
    reason = _check_optional_label(data.get("reason"))
    return {"id": record_id, "summary": summary, "resolved": resolved,
            "session_id": session_id, "reason": reason}


def _validate_check_data(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise _Invalid("invalid_data", "data")
    keys = set(data)
    if not keys >= CHECK_REQUIRED:
        raise _Invalid("missing_fields", "data")
    if keys - (CHECK_REQUIRED | CHECK_OPTIONAL):
        raise _Invalid("unknown_fields", "data")
    record_id = _check_id_value(data.get("id"))
    name = data.get("name")
    if not isinstance(name, str) or not name:
        raise _Invalid("invalid_text", "data.name")
    _check_label(name, allow_empty=False)
    result_raw = data.get("result")
    if not isinstance(result_raw, str):
        raise _Invalid("invalid_result", "data.result")
    session_id = _check_optional_id(data.get("session_id"))
    commit = _check_optional_label(data.get("commit"))
    summary = _check_optional_label(data.get("summary"))
    return {"id": record_id, "name": name, "result_raw": result_raw,
            "session_id": session_id, "commit": commit, "summary": summary}


def _validate_remove_data(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise _Invalid("invalid_data", "data")
    if set(data) != REMOVE_KEYS:
        raise _Invalid("unknown_fields", "data")
    return {"native_id": _check_id_value(data.get("native_id"))}


def _map_lifecycle(raw: str, warnings: list[ModelWarning]) -> Lifecycle:
    upper = raw.upper()
    if upper in KNOWN_LIFECYCLES:
        return Lifecycle(upper)
    warnings.append(ModelWarning(code="unknown_enum", field="data.lifecycle"))
    return Lifecycle.UNKNOWN


def _map_role(raw: str | None, warnings: list[ModelWarning]) -> SessionRole:
    if raw is None:
        return SessionRole.UNKNOWN
    upper = raw.upper()
    if upper in KNOWN_ROLES:
        return SessionRole(upper)
    warnings.append(ModelWarning(code="unknown_enum", field="data.role"))
    return SessionRole.UNKNOWN


def _map_check_result(raw: str, warnings: list[ModelWarning]) -> CheckResult:
    upper = raw.upper()
    if upper in KNOWN_CHECK_RESULTS:
        return CheckResult(upper)
    warnings.append(ModelWarning(code="unknown_enum", field="data.result"))
    return CheckResult.UNKNOWN


@dataclass(frozen=True)
class JournalFeedState:
    """Durable per-source stream tracking for duplicate/out-of-order safety."""

    active_stream: str | None = None
    active_producer: str | None = None
    max_sequence: int = -1
    seen: tuple[tuple[int, str], ...] = ()
    native_sessions: tuple[tuple[str, str], ...] = ()
    retired: tuple[str, ...] = ()
    halted: bool = False
    halt_detail: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "active_stream": self.active_stream,
            "active_producer": self.active_producer,
            "max_sequence": self.max_sequence,
            "seen": [[seq, digest] for seq, digest in self.seen],
            "native_sessions": [
                [native_id, entity_id]
                for native_id, entity_id in self.native_sessions
            ],
            "retired": list(self.retired),
            "halted": self.halted,
            "halt_detail": self.halt_detail,
        }

    @staticmethod
    def from_dict(raw: object) -> JournalFeedState:
        if not isinstance(raw, dict):
            raise ValueError("journal feed state must be an object")
        active_stream = raw.get("active_stream")
        active_producer = raw.get("active_producer")
        for name, value in (("active_stream", active_stream), ("active_producer", active_producer)):
            if value is not None and (not isinstance(value, str) or not value):
                raise ValueError(f"journal feed state {name} must be a string or null")
        max_sequence = raw.get("max_sequence", -1)
        if isinstance(max_sequence, bool) or not isinstance(max_sequence, int) or max_sequence < -1:
            raise ValueError("journal feed state max_sequence must be an integer >= -1")
        seen_raw = raw.get("seen", [])
        if not isinstance(seen_raw, list):
            raise ValueError("journal feed state seen must be an array")
        seen: list[tuple[int, str]] = []
        for item in seen_raw:
            if not isinstance(item, (list, tuple)) or len(item) != 2:
                raise ValueError("journal feed state seen entry must be a pair")
            seq, digest = item
            if isinstance(seq, bool) or not isinstance(seq, int) or seq < 0:
                raise ValueError("journal feed state seen sequence must be non-negative int")
            if not isinstance(digest, str) or not digest:
                raise ValueError("journal feed state seen digest must be a string")
            seen.append((seq, digest))
        native_raw = raw.get("native_sessions", [])
        if not isinstance(native_raw, list):
            raise ValueError("journal feed native_sessions must be an array")
        native_sessions: list[tuple[str, str]] = []
        for item in native_raw:
            if not isinstance(item, (list, tuple)) or len(item) != 2:
                raise ValueError("journal feed native session entry must be a pair")
            native_id, entity_id = item
            if (
                not isinstance(native_id, str)
                or not native_id
                or len(native_id) > MAX_ID_LEN
                or _has_control(native_id)
            ):
                raise ValueError("journal feed native session id is invalid")
            if (
                not isinstance(entity_id, str)
                or not entity_id
                or len(entity_id) > MAX_MODEL_ID_LEN
            ):
                raise ValueError("journal feed entity id is invalid")
            native_sessions.append((native_id, entity_id))
        if len(native_sessions) > MAX_NATIVE_SESSIONS:
            raise ValueError("journal feed native session map exceeds bound")
        retired_raw = raw.get("retired", [])
        if not isinstance(retired_raw, list) or any(
            not isinstance(v, str) or not v for v in retired_raw
        ):
            raise ValueError("journal feed state retired must be a string array")
        halted = raw.get("halted", False)
        if not isinstance(halted, bool):
            raise ValueError("journal feed state halted must be a boolean")
        halt_detail = raw.get("halt_detail")
        if halt_detail is not None and not isinstance(halt_detail, str):
            raise ValueError("journal feed state halt_detail must be a string or null")
        return JournalFeedState(
            active_stream=active_stream,
            active_producer=active_producer,
            max_sequence=max_sequence,
            seen=tuple(sorted(seen)[:MAX_SEEN]),
            native_sessions=tuple(sorted(native_sessions)),
            retired=tuple(retired_raw[:MAX_RETIRED]),
            halted=halted,
            halt_detail=halt_detail,
        )


def empty_feed_state() -> JournalFeedState:
    """Return the initial per-source stream tracking state."""
    return JournalFeedState()


def reset_feed_state() -> JournalFeedState:
    """Return an explicit operator rebaseline state after a halt or reset."""
    return JournalFeedState()


@dataclass(frozen=True)
class JournalBridgeResult:
    """Bounded bridge outcome for one journal batch."""

    cursor: JournalCursor
    feed_state: JournalFeedState
    sessions: tuple[Session, ...] = ()
    checks: tuple[Check, ...] = ()
    blockers: tuple[Blocker, ...] = ()
    events: tuple[Event, ...] = ()
    advisory: tuple[str, ...] = ()
    warnings: tuple[ModelWarning, ...] = ()
    errors: tuple[CollectionError, ...] = ()
    health: SourceHealth | None = None
    reset: bool = False
    truncated: bool = False
    halted: bool = False


def _check_source_id(source_id: str) -> None:
    if not isinstance(source_id, str) or not source_id or len(source_id) > MAX_ID_LEN:
        raise ValueError("source_id must be a non-empty string <=128 characters")
    if _has_control(source_id):
        raise ValueError("source_id must not contain control characters")


def _evidence(
    source_id: str,
    occurred_at: datetime,
    *,
    source_kind: str = SOURCE_KIND,
) -> Evidence:
    return Evidence(
        source_kind=source_kind,
        source_id=source_id,
        field_version=FIELD_VERSION,
        observed_at=occurred_at,
    )


def _identity_component(value: str, *, structured: bool) -> str:
    if not structured:
        return value
    return value.replace("%", "%25").replace("/", "%2F")


def _bounded_identity(*parts: object) -> str:
    text = "/".join(str(part) for part in parts)
    if len(text) <= MAX_MODEL_ID_LEN:
        return text
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    prefix = str(parts[0])[: MAX_MODEL_ID_LEN - len(digest) - 1]
    return f"{prefix}/{digest}"


def _event_id(source_id: str, stream_id: str, sequence: int) -> str:
    return _bounded_identity(source_id, stream_id, sequence)


def _session_id(
    source_id: str,
    producer_id: str,
    native_id: str,
    work_id: str,
) -> str:
    return _bounded_identity(
        source_id,
        producer_id,
        native_id,
        work_id,
    )


def _namespaced(source_id: str, producer_id: str, raw_id: str) -> str:
    return _bounded_identity(source_id, producer_id, raw_id)


def _adapter_instance_id(source_id: str) -> str:
    return f"journal:{source_id}"


def _resolve_session_reference(
    native_sessions: dict[str, str],
    *,
    identity_source: str,
    producer_id: str,
    native_id: str | None,
    field: str,
    warnings: list[ModelWarning],
    structured_identity: bool,
) -> str | None:
    if native_id is None:
        return None
    resolved = native_sessions.get(native_id)
    if resolved is not None:
        return resolved
    warnings.append(
        ModelWarning(
            code="unresolved_reference",
            field=field,
            value=None,
        )
    )
    return _namespaced(
        identity_source,
        producer_id,
        _identity_component(native_id, structured=structured_identity),
    )


def _usage_model(raw: dict[str, Any] | None) -> Usage | None:
    if raw is None:
        return None
    return Usage(
        scope=raw["scope"],
        mode=raw["mode"],
        measured_at=raw["measured_at"],
        request_id=raw["request_id"],
        model=raw["model"],
        provider=raw["provider"],
        input_tokens=raw["input_tokens"],
        output_tokens=raw["output_tokens"],
        cache_read_tokens=raw["cache_read_tokens"],
        cache_write_tokens=raw["cache_write_tokens"],
        reasoning_tokens=raw["reasoning_tokens"],
        total_tokens=raw["total_tokens"],
        request_count=raw["request_count"],
        message_count=raw["message_count"],
        context_used_tokens=raw["context_used_tokens"],
        context_limit_tokens=raw["context_limit_tokens"],
        duration_seconds=(
            None
            if raw["duration_seconds"] is None
            else float(raw["duration_seconds"])
        ),
        cost_amount=(
            None
            if raw["reported_cost"] is None
            else float(raw["reported_cost"])
        ),
        cost_currency=raw["currency"],
        cost_kind=raw["cost_kind"],
        cache_in_input=raw["cache_in_input"],
        reasoning_in_output=raw["reasoning_in_output"],
    )


def observe_lines(
    lines: list[str],
    feed_state: JournalFeedState | None,
    source_id: str,
    *,
    adapter_instance_id: str | None = None,
    source_kind: str = SOURCE_KIND,
    identity_scope: str | None = None,
) -> JournalBridgeResult:
    """Process already-read journal lines without touching the filesystem.

    Only documented structured-source v1 envelopes may create typed
    observations. Everything else becomes an opaque advisory entry plus a
    bounded warning/error. No payload content is echoed back.
    """
    _check_source_id(source_id)
    structured_identity = source_kind == "structured-file"
    if structured_identity:
        source_component = _identity_component(source_id, structured=True)
        identity_source = (
            source_component
            if identity_scope is None
            else _bounded_identity(
                _identity_component(identity_scope, structured=True),
                source_component,
            )
        )
    else:
        identity_source = (
            source_id
            if identity_scope is None
            else f"{identity_scope}/{source_id}"
        )
    state = feed_state if feed_state is not None else empty_feed_state()
    sessions: list[Session] = []
    checks: list[Check] = []
    blockers: list[Blocker] = []
    events: list[Event] = []
    advisory: list[str] = []
    warnings: list[ModelWarning] = []
    errors: list[CollectionError] = []
    reset = False
    halted = state.halted

    seen_map: dict[int, str] = dict(state.seen)
    native_sessions: dict[str, str] = dict(state.native_sessions)
    active_stream = state.active_stream
    active_producer = state.active_producer
    max_sequence = state.max_sequence
    retired = list(state.retired)
    halt_detail = state.halt_detail

    if halted:
        advisory.append("journal source halted; explicit rebaseline required")
        errors.append(
            CollectionError(
                code="source_halted",
                message="journal source halted; explicit rebaseline required",
                source_id=source_id,
            )
        )

    for line in lines:
        if halted:
            break
        try:
            try:
                record = json.loads(line)
            except (ValueError, UnicodeDecodeError):
                raise _Invalid("malformed_json", "record") from None
            if not isinstance(record, dict):
                raise _Invalid("malformed_json", "record")
            keys = set(record)
            if keys - ENVELOPE_KEYS:
                raise _Invalid("unknown_fields", "record")
            if not keys >= ENVELOPE_KEYS:
                raise _Invalid("missing_fields", "record")
            schema = record.get("schema")
            if isinstance(schema, bool) or not isinstance(schema, int):
                raise _Invalid("invalid_schema", "schema")
            if schema != SUPPORTED_SCHEMA:
                raise _Halt(f"unsupported schema {schema}")
            producer_id = record.get("producer_id")
            stream_id = record.get("stream_id")
            if not isinstance(producer_id, str) or not producer_id:
                raise _Invalid("invalid_id", "producer_id")
            if not isinstance(stream_id, str) or not stream_id:
                raise _Invalid("invalid_id", "stream_id")
            _check_label(producer_id, allow_empty=False)
            _check_label(stream_id, allow_empty=False)
            if len(producer_id) > MAX_ID_LEN or len(stream_id) > MAX_ID_LEN:
                raise _Invalid("invalid_id", "stream_id")
            producer_identity = _identity_component(
                producer_id,
                structured=structured_identity,
            )
            stream_identity = _identity_component(
                stream_id,
                structured=structured_identity,
            )
            sequence = record.get("sequence")
            if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence < 0:
                raise _Invalid("invalid_sequence", "sequence")
            occurred_at = _parse_occurred_at(record.get("occurred_at"))
            kind = record.get("kind")
            if not isinstance(kind, str):
                raise _Invalid("invalid_kind", "kind")
            if kind not in ALLOWED_KINDS:
                warnings.append(
                    ModelWarning(code="unknown_kind", field="kind")
                )
                advisory.append("opaque journal record with unknown kind ignored")
                continue
            data = record.get("data")
            if (
                active_producer is not None
                and producer_id != active_producer
            ):
                warnings.append(
                    ModelWarning(
                        code="producer_mismatch",
                        field="producer_id",
                        value=str(producer_id)[:64],
                    )
                )
                errors.append(
                    CollectionError(
                        code="producer_mismatch",
                        message="journal producer changed; local approval required",
                        source_id=source_id,
                    )
                )
                advisory.append("journal producer mismatch ignored")
                continue

            if active_stream is None:
                active_stream = stream_id
                if active_producer is None:
                    active_producer = producer_id
                max_sequence = -1
                seen_map = {}
            elif stream_id != active_stream:
                if stream_id in retired:
                    warnings.append(
                        ModelWarning(
                            code="stale_stream",
                            field="stream_id",
                            value=stream_id[:64],
                        )
                    )
                    advisory.append("stale stream record ignored without reset")
                    continue
                if len(retired) >= MAX_RETIRED:
                    halted = True
                    halt_detail = "generation history exhausted"
                    errors.append(
                        CollectionError(
                            code="generation_history_exhausted",
                            message="journal generation history exhausted; rebaseline required",
                            source_id=source_id,
                        )
                    )
                    advisory.append("journal generation limit reached; rebaseline required")
                    break
                retired.append(active_stream)
                retired = retired[-MAX_RETIRED:]
                active_stream = stream_id
                max_sequence = -1
                seen_map = {}
                if not structured_identity:
                    native_sessions = {}
                reset = True
                warnings.append(
                    ModelWarning(
                        code="stream_reset",
                        field="stream_id",
                        value=stream_id[:64],
                    )
                )
                events.append(
                    Event(
                        id=_bounded_identity(
                            identity_source,
                            stream_identity,
                            "reset",
                            sequence,
                        ),
                        source_id=source_id,
                        kind="journal.reset",
                        observed_at=occurred_at,
                        entity_id=None,
                        occurred_at=occurred_at,
                        payload={"stream_id": stream_id[:64]},
                        cursor=f"{stream_id}:{sequence}",
                        source_version=f"{producer_id}/v1",
                    )
                )
            digest = _canonical_hash(kind, data if isinstance(data, dict) else {})
            if sequence in seen_map:
                if seen_map[sequence] == digest:
                    advisory.append("duplicate journal record ignored")
                    continue
                warnings.append(
                    ModelWarning(
                        code="sequence_conflict", field="sequence", value=str(sequence)
                    )
                )
                errors.append(
                    CollectionError(
                        code="sequence_conflict",
                        message="journal sequence conflict; record rejected",
                        source_id=source_id,
                    )
                )
                advisory.append("conflicting journal record rejected")
                continue
            if sequence <= max_sequence:
                warnings.append(
                    ModelWarning(
                        code="old_sequence", field="sequence", value=str(sequence)
                    )
                )
                advisory.append("out-of-order journal record ignored")
                continue
            if max_sequence >= 0 and sequence > max_sequence + 1:
                warnings.append(
                    ModelWarning(code="sequence_gap", field="sequence", value=str(sequence))
                )
                advisory.append("journal sequence gap noted; missing records not invented")
            entity_generation = (
                producer_identity
                if structured_identity
                else stream_identity
            )
            if kind == "session":
                validated = _validate_session_data(data)
                lifecycle = _map_lifecycle(validated["lifecycle_raw"], warnings)
                role = _map_role(validated["role_raw"], warnings)
                session = Session(
                    id=_session_id(
                        identity_source,
                        entity_generation,
                        _identity_component(
                            validated["native_id"],
                            structured=structured_identity,
                        ),
                        _identity_component(
                            validated["work_id"],
                            structured=structured_identity,
                        ),
                    ),
                    adapter_instance_id=(
                        _adapter_instance_id(source_id)
                        if adapter_instance_id is None
                        else adapter_instance_id
                    ),
                    native_id=validated["native_id"],
                    work_id=validated["work_id"],
                    project_id=None,
                    role=role,
                    parent_session_id=_resolve_session_reference(
                        native_sessions,
                        identity_source=identity_source,
                        producer_id=entity_generation,
                        native_id=validated["parent_id"],
                        field="data.parent_id",
                        warnings=warnings,
                        structured_identity=structured_identity,
                    ),
                    replaces_session_id=_resolve_session_reference(
                        native_sessions,
                        identity_source=identity_source,
                        producer_id=entity_generation,
                        native_id=validated["replaces_id"],
                        field="data.replaces_id",
                        warnings=warnings,
                        structured_identity=structured_identity,
                    ),
                    title=validated["title"],
                    model=validated["model"],
                    provider=validated["provider"],
                    lifecycle=lifecycle,
                    observed_at=occurred_at,
                    last_activity_at=validated["last_activity_at"],
                    freshness=Freshness.UNKNOWN,
                    evidence=(
                        _evidence(
                            source_id,
                            occurred_at,
                            source_kind=source_kind,
                        ),
                    ),
                    usage=_usage_model(validated["usage"]),
                )
                sessions.append(session)
                native_sessions[session.native_id] = session.id
                if len(native_sessions) > MAX_NATIVE_SESSIONS:
                    oldest_native = next(iter(native_sessions))
                    native_sessions.pop(oldest_native, None)
                events.append(
                    Event(
                        id=_event_id(identity_source, stream_identity, sequence),
                        source_id=source_id,
                        kind="journal.session",
                        observed_at=occurred_at,
                        entity_id=session.id,
                        occurred_at=occurred_at,
                        payload={
                            "lifecycle": lifecycle.value,
                            "work_id": validated["work_id"][:64],
                        },
                        cursor=f"{stream_id}:{sequence}",
                        source_version=f"{producer_id}/v1",
                    )
                )
            elif kind == "blocker":
                validated = _validate_blocker_data(data)
                reason = validated["reason"] or "generic"
                blocker = Blocker(
                    id=_namespaced(
                        identity_source,
                        entity_generation,
                        _identity_component(
                            validated["id"],
                            structured=structured_identity,
                        ),
                    ),
                    reason=reason,
                    summary=validated["summary"],
                    observed_at=occurred_at,
                    session_id=_resolve_session_reference(
                        native_sessions,
                        identity_source=identity_source,
                        producer_id=entity_generation,
                        native_id=validated["session_id"],
                        field="data.session_id",
                        warnings=warnings,
                        structured_identity=structured_identity,
                    ),
                    project_id=None,
                    resolved_at=occurred_at if validated["resolved"] else None,
                )
                blockers.append(blocker)
                events.append(
                    Event(
                        id=_event_id(identity_source, stream_identity, sequence),
                        source_id=source_id,
                        kind="journal.blocker",
                        observed_at=occurred_at,
                        entity_id=blocker.id,
                        occurred_at=occurred_at,
                        payload={
                            "resolved": validated["resolved"],
                            "reason": reason[:64],
                        },
                        cursor=f"{stream_id}:{sequence}",
                        source_version=f"{producer_id}/v1",
                    )
                )
            elif kind == "check":
                validated = _validate_check_data(data)
                result = _map_check_result(validated["result_raw"], warnings)
                check = Check(
                    id=_namespaced(
                        identity_source,
                        entity_generation,
                        _identity_component(
                            validated["id"],
                            structured=structured_identity,
                        ),
                    ),
                    name=validated["name"],
                    observed_at=occurred_at,
                    scope=(
                        CheckScope.SESSION
                        if validated["session_id"] is not None
                        else CheckScope.UNKNOWN
                    ),
                    session_id=_resolve_session_reference(
                        native_sessions,
                        identity_source=identity_source,
                        producer_id=entity_generation,
                        native_id=validated["session_id"],
                        field="data.session_id",
                        warnings=warnings,
                        structured_identity=structured_identity,
                    ),
                    project_id=None,
                    result=result,
                    commit=validated["commit"],
                    evidence=(
                        _evidence(
                            source_id,
                            occurred_at,
                            source_kind=source_kind,
                        ),
                    ),
                )
                checks.append(check)
                events.append(
                    Event(
                        id=_event_id(identity_source, stream_identity, sequence),
                        source_id=source_id,
                        kind="journal.check",
                        observed_at=occurred_at,
                        entity_id=check.id,
                        occurred_at=occurred_at,
                        payload={"result": result.value},
                        cursor=f"{stream_id}:{sequence}",
                        source_version=f"{producer_id}/v1",
                    )
                )
            elif kind == "activity":
                validated = _validate_activity_data(data)
                entity = _resolve_session_reference(
                    native_sessions,
                    identity_source=identity_source,
                    producer_id=entity_generation,
                    native_id=validated["session_id"],
                    field="data.session_id",
                    warnings=warnings,
                    structured_identity=structured_identity,
                )
                assert entity is not None
                events.append(
                    Event(
                        id=_event_id(identity_source, stream_identity, sequence),
                        source_id=source_id,
                        kind="session.activity",
                        observed_at=occurred_at,
                        entity_id=entity,
                        occurred_at=occurred_at,
                        payload={
                            "kind": validated["kind"],
                            "label": validated["label"],
                            "state": validated["state"],
                        },
                        cursor=f"{stream_id}:{sequence}",
                        source_version=f"{producer_id}/v1",
                    )
                )
            else:  # remove_session
                validated = _validate_remove_data(data)
                entity = native_sessions.pop(
                    validated["native_id"],
                    _namespaced(
                        identity_source,
                        entity_generation,
                        _identity_component(
                            validated["native_id"],
                            structured=structured_identity,
                        ),
                    ),
                )
                events.append(
                    Event(
                        id=_event_id(identity_source, stream_identity, sequence),
                        source_id=source_id,
                        kind="journal.remove_session",
                        observed_at=occurred_at,
                        entity_id=entity,
                        occurred_at=occurred_at,
                        payload={"native_id": validated["native_id"]},
                        cursor=f"{stream_id}:{sequence}",
                        source_version=f"{producer_id}/v1",
                    )
                )
            seen_map[sequence] = digest
            if sequence > max_sequence:
                max_sequence = sequence
            if len(seen_map) > MAX_SEEN:
                for old in sorted(seen_map)[: len(seen_map) - MAX_SEEN]:
                    del seen_map[old]
        except _Halt as exc:
            halted = True
            halt_detail = exc.detail
            errors.append(
                CollectionError(
                    code="unsupported_schema",
                    message="journal record requires a supported parser version",
                    source_id=source_id,
                )
            )
            warnings.append(
                ModelWarning(code="unsupported_schema", field="schema", value=None)
            )
            advisory.append("unsupported journal version; source halted")
            break
        except _Invalid as exc:
            warnings.append(ModelWarning(code=exc.code, field=exc.field, value=None))
            errors.append(
                CollectionError(
                    code=exc.code,
                    message="journal record ignored; no typed observation",
                    source_id=source_id,
                )
            )
            advisory.append("opaque journal record ignored")
            continue
        except Exception:
            warnings.append(ModelWarning(code="invalid_record", field="record", value=None))
            errors.append(
                CollectionError(
                    code="invalid_record",
                    message="journal record ignored; no typed observation",
                    source_id=source_id,
                )
            )
            advisory.append("opaque journal record ignored")
            continue

    ordered_seen = tuple(sorted(seen_map.items())[-MAX_SEEN:])
    new_state = JournalFeedState(
        active_stream=active_stream,
        active_producer=active_producer,
        max_sequence=max_sequence,
        seen=ordered_seen,
        retired=tuple(retired[-MAX_RETIRED:]),
        halted=halted,
        halt_detail=halt_detail,
    )
    if halted:
        status = SourceStatus.ERROR
        detail = "journal source halted"
    elif errors:
        status = SourceStatus.DEGRADED
        detail = "journal batch contained opaque records"
    else:
        status = SourceStatus.OK
        detail = None
    health = SourceHealth(
        source_id=source_id,
        status=status,
        detail=detail,
        observed_at=datetime.now(UTC),
    )
    # Placeholder cursor; observe_journal replaces it with the byte cursor.
    placeholder = JournalCursor()
    return JournalBridgeResult(
        cursor=placeholder,
        feed_state=new_state,
        sessions=tuple(sessions),
        checks=tuple(checks),
        blockers=tuple(blockers),
        events=tuple(events),
        advisory=tuple(advisory),
        warnings=tuple(warnings),
        errors=tuple(errors),
        health=health,
        reset=reset,
        truncated=False,
        halted=halted,
    )


def observe_journal(
    path: Path,
    cursor: JournalCursor | None,
    feed_state: JournalFeedState | None,
    source_id: str,
    *,
    adapter_instance_id: str | None = None,
    source_kind: str = SOURCE_KIND,
    identity_scope: str | None = None,
) -> JournalBridgeResult:
    """Read one bounded batch from a selected journal file and bridge records.

    Uses :func:`read_journal` for byte bounds, partial-record handling and
    rotation/truncation detection. ``source_id`` must be locally configured;
    record content never changes it. On byte-level reset the stream tracking
    rebaselines without replaying history. On unsupported schema versions the
    byte cursor is not advanced past the batch until explicit rebaseline.
    """
    _check_source_id(source_id)
    path = Path(path)
    start = cursor if cursor is not None else JournalCursor()
    state = feed_state if feed_state is not None else empty_feed_state()
    try:
        batch = read_journal(path, start)
    except Exception:
        batch = None
    if batch is None:  # pragma: no cover - read_journal fails safe internally
        health = SourceHealth(
            source_id=source_id,
            status=SourceStatus.ERROR,
            detail="journal read failed",
            observed_at=datetime.now(UTC),
        )
        return JournalBridgeResult(
            cursor=start,
            feed_state=state,
            health=health,
            errors=(
                CollectionError(
                    code="read_error",
                    message="journal read failed",
                    source_id=source_id,
                ),
            ),
        )
    if batch.error is not None:
        health = SourceHealth(
            source_id=source_id,
            status=SourceStatus.ERROR,
            detail="journal read failed",
            observed_at=datetime.now(UTC),
        )
        return JournalBridgeResult(
            cursor=batch.cursor,
            feed_state=state,
            health=health,
            errors=(
                CollectionError(
                    code="read_error",
                    message="journal read failed",
                    source_id=source_id,
                ),
            ),
            advisory=("journal unavailable",),
        )
    if batch.reset and source_kind != "structured-file":
        # Preserve the historical legacy-journal reset behavior. Structured
        # sources retain producer/generation state so file replacement cannot
        # silently reassociate a configured source with a different producer.
        state = JournalFeedState(retired=state.retired)
    parsed = observe_lines(
        batch.lines,
        state,
        source_id,
        adapter_instance_id=adapter_instance_id,
        source_kind=source_kind,
        identity_scope=identity_scope,
    )
    # Do not advance past an unsupported version until rebaseline.
    # Feed updates for the valid prefix are retained so a retry treats them
    # as duplicates instead of replaying alerts.
    final_cursor = start if parsed.halted else batch.cursor
    reset = bool(batch.reset or parsed.reset)
    advisory: list[str] = list(parsed.advisory)
    events: list[Event] = list(parsed.events)
    warnings = list(parsed.warnings)
    errors = list(parsed.errors)
    if batch.reset:
        advisory.insert(0, "journal reset; bounded rebaseline without replay")
        warnings.insert(
            0, ModelWarning(code="byte_reset", field="cursor", value=None)
        )
    return JournalBridgeResult(
        cursor=final_cursor,
        feed_state=parsed.feed_state,
        sessions=parsed.sessions,
        checks=parsed.checks,
        blockers=parsed.blockers,
        events=tuple(events),
        advisory=tuple(advisory),
        warnings=tuple(warnings),
        errors=tuple(errors),
        health=parsed.health,
        reset=reset,
        truncated=bool(batch.truncated or parsed.truncated),
        halted=parsed.halted,
    )


def baseline_feed_cursor(path: Path) -> JournalCursor:
    """Return a byte cursor at end of file without emitting history."""
    return baseline_journal_cursor(path)
