"""Snapshot v1 normalized model and deterministic JSON serializer.

Implements the ``docs/data-model.md`` contract with frozen dataclasses: stable
``schema_version``, UTC RFC3339 timestamps, explicit nullable fields, stable
entity ordering and explicit warning/error representation. Lifecycle and
freshness are independent fields; unknown is a first-class answer.

The model carries no prompt, reasoning content, transcript, secret or credential
fields. Numeric reasoning-token counts and inclusion metadata are allowed usage
evidence. The machine label is user-selected data; no hostname or IP is stored.
"""

from __future__ import annotations

import json
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum, StrEnum
from typing import Any

SCHEMA_VERSION = 1
MAX_SNAPSHOT_BYTES = 5 * 1024 * 1024

# Any mapping key containing one of these parts (case-insensitive) is rejected
# on input. The list deliberately avoids bare "token" so that explicit usage
# counters such as ``input_tokens`` keep working.
_FORBIDDEN_KEY_PARTS = (
    "prompt",
    "reasoning",
    "transcript",
    "secret",
    "password",
    "passwd",
    "credential",
    "api_key",
    "apikey",
    "private_key",
    "authorization",
    "bearer",
)


class ModelError(ValueError):
    """Raised when snapshot data violates the v1 contract."""


class SessionRole(StrEnum):
    WORKER = "WORKER"
    COORDINATOR = "COORDINATOR"
    UNKNOWN = "UNKNOWN"


class Lifecycle(StrEnum):
    UNKNOWN = "UNKNOWN"
    RUNNING = "RUNNING"
    IDLE = "IDLE"
    QUEUED = "QUEUED"
    READY = "READY"
    BLOCKED = "BLOCKED"
    DONE = "DONE"
    FAILED = "FAILED"
    SUPERSEDED = "SUPERSEDED"


class Freshness(StrEnum):
    UNKNOWN = "UNKNOWN"
    FRESH = "FRESH"
    RECENT = "RECENT"
    STALE = "STALE"


class CheckResult(StrEnum):
    UNKNOWN = "UNKNOWN"
    PENDING = "PENDING"
    PASS = "PASS"
    FAIL = "FAIL"


class CheckScope(StrEnum):
    SESSION = "SESSION"
    PROJECT = "PROJECT"
    UNKNOWN = "UNKNOWN"


class SourceStatus(StrEnum):
    UNKNOWN = "UNKNOWN"
    OK = "OK"
    DEGRADED = "DEGRADED"
    ERROR = "ERROR"


@dataclass(frozen=True)
class Machine:
    """Local machine identity: generated UUID plus user-chosen display name."""

    id: str
    display_name: str

    def __post_init__(self) -> None:
        _check_id(self.id, "machine.id")
        _check_text(self.display_name, "machine.display_name")


@dataclass(frozen=True)
class RepositoryRef:
    """Configured canonical root with optional worktree details."""

    root: str
    worktree_path: str | None = None
    branch: str | None = None
    commit: str | None = None

    def __post_init__(self) -> None:
        _check_text(self.root, "repository_ref.root", allow_empty=False)
        _check_optional_text(self.worktree_path, "repository_ref.worktree_path")
        _check_optional_text(self.branch, "repository_ref.branch")
        _check_optional_text(self.commit, "repository_ref.commit")


@dataclass(frozen=True)
class Project:
    """Stable local project with selected roots and adapter references."""

    id: str
    label: str
    roots: tuple[str, ...] = ()
    worktrees: tuple[RepositoryRef, ...] = ()
    adapter_instance_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _check_id(self.id, "project.id")
        _check_text(self.label, "project.label")


@dataclass(frozen=True)
class AdapterInfo:
    """Static adapter metadata. ``provider`` is a label, not executable."""

    name: str
    instance_id: str
    version: str | None = None
    capabilities: tuple[str, ...] = ()
    provider: str | None = None

    def __post_init__(self) -> None:
        _check_text(self.name, "adapter.name", allow_empty=False)
        _check_id(self.instance_id, "adapter.instance_id")
        _check_optional_text(self.version, "adapter.version")
        _check_optional_text(self.provider, "adapter.provider")


@dataclass(frozen=True)
class Evidence:
    """Provenance for one observation; never carries source text."""

    source_kind: str
    source_id: str
    field_version: str | None = None
    observed_at: datetime | None = None

    def __post_init__(self) -> None:
        _check_text(self.source_kind, "evidence.source_kind", allow_empty=False)
        _check_id(self.source_id, "evidence.source_id")
        _check_optional_text(self.field_version, "evidence.field_version")
        if self.observed_at is not None:
            _check_time(self.observed_at, "evidence.observed_at")


@dataclass(frozen=True)
class Usage:
    """Nullable usage sample with explicit scope and accounting semantics."""

    scope: str | None = None
    mode: str | None = None
    measured_at: datetime | None = None
    request_id: str | None = None
    model: str | None = None
    provider: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    reasoning_tokens: int | None = None
    total_tokens: int | None = None
    request_count: int | None = None
    message_count: int | None = None
    context_used_tokens: int | None = None
    context_limit_tokens: int | None = None
    duration_seconds: float | None = None
    cost_amount: float | None = None
    cost_currency: str | None = None
    cost_kind: str | None = None
    cache_in_input: bool | None = None
    reasoning_in_output: bool | None = None

    def __post_init__(self) -> None:
        if self.scope is not None and self.scope not in {"request", "turn", "session"}:
            raise ModelError("usage.scope: expected request, turn, session or null")
        if self.mode is not None and self.mode not in {"cumulative", "delta"}:
            raise ModelError("usage.mode: expected cumulative, delta or null")
        if self.measured_at is not None:
            _check_time(self.measured_at, "usage.measured_at")
        _check_optional_text(self.request_id, "usage.request_id")
        _check_optional_text(self.model, "usage.model")
        _check_optional_text(self.provider, "usage.provider")
        if self.mode == "delta" and not self.request_id:
            raise ModelError("usage.request_id: delta usage requires a request id")
        if self.mode is not None and self.measured_at is None:
            raise ModelError("usage.measured_at: usage mode requires measurement time")
        for name in (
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
            _check_count(getattr(self, name), f"usage.{name}")
        if (self.context_used_tokens is None) != (self.context_limit_tokens is None):
            raise ModelError("usage.context: used and limit must be reported together")
        if self.context_limit_tokens is not None and self.context_limit_tokens <= 0:
            raise ModelError("usage.context_limit_tokens: expected a positive denominator")
        _check_cost(self.duration_seconds, "usage.duration_seconds")
        _check_cost(self.cost_amount, "usage.cost_amount")
        _check_optional_text(self.cost_currency, "usage.cost_currency")
        if self.cost_currency is not None and (
            len(self.cost_currency) != 3
            or not self.cost_currency.isalpha()
            or not self.cost_currency.isupper()
        ):
            raise ModelError("usage.cost_currency: expected three uppercase letters")
        if self.cost_kind is not None and self.cost_kind not in {"reported", "estimated"}:
            raise ModelError("usage.cost_kind: expected reported, estimated or null")
        if self.cost_amount is not None and (
            self.cost_currency is None or self.cost_kind is None or self.scope is None
        ):
            raise ModelError("usage.cost_amount: cost requires currency, kind and usage scope")
        for name in ("cache_in_input", "reasoning_in_output"):
            value = getattr(self, name)
            if value is not None and not isinstance(value, bool):
                raise ModelError(f"usage.{name}: expected boolean or null")

    @property
    def context_percent(self) -> float | None:
        """Return raw context occupancy percent only from an explicit valid pair."""
        if self.context_used_tokens is None or self.context_limit_tokens is None:
            return None
        return 100.0 * self.context_used_tokens / self.context_limit_tokens


def normalize_usage_samples(samples: Iterable[Usage]) -> tuple[Usage, ...]:
    """Deduplicate semantic samples without inventing cross-sample token totals.

    Distinct delta request IDs remain distinct. Exact duplicate deltas collapse;
    conflicting duplicates fail closed. Cumulative samples replace older samples
    only within the same scope/model/provider identity. A model/provider change is
    therefore preserved as a separate sample instead of being summed.
    """

    deltas: dict[tuple[str, str | None, str | None, str], Usage] = {}
    cumulative: dict[tuple[str, str | None, str | None], Usage] = {}
    for sample in samples:
        if sample.scope is None or sample.mode is None or sample.measured_at is None:
            raise ModelError("usage sample normalization requires scope, mode and measurement time")
        identity = (sample.scope, sample.model, sample.provider)
        if sample.mode == "delta":
            assert sample.request_id is not None
            key = (*identity, sample.request_id)
            previous = deltas.get(key)
            if previous is None:
                deltas[key] = sample
            elif previous != sample:
                raise ModelError("usage delta duplicate has conflicting measurements")
            continue

        previous = cumulative.get(identity)
        if previous is None or sample.measured_at > previous.measured_at:
            cumulative[identity] = sample
        elif sample.measured_at == previous.measured_at and sample != previous:
            raise ModelError("usage cumulative sample conflicts at the same time")

    normalized = [*deltas.values(), *cumulative.values()]
    floor = datetime.min.replace(tzinfo=UTC)
    normalized.sort(
        key=lambda item: (
            item.measured_at or floor,
            item.scope or "",
            item.model or "",
            item.provider or "",
            item.request_id or "",
            item.mode or "",
        )
    )
    return tuple(normalized)


@dataclass(frozen=True)
class Session:
    """One observed worker/coordinator session. Lifecycle != freshness."""

    id: str
    adapter_instance_id: str
    native_id: str
    work_id: str
    project_id: str | None = None
    role: SessionRole = SessionRole.UNKNOWN
    parent_session_id: str | None = None
    replaces_session_id: str | None = None
    title: str | None = None
    model: str | None = None
    provider: str | None = None
    lifecycle: Lifecycle = Lifecycle.UNKNOWN
    observed_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    last_activity_at: datetime | None = None
    freshness: Freshness = Freshness.UNKNOWN
    evidence: tuple[Evidence, ...] = ()
    usage: Usage | None = None

    def __post_init__(self) -> None:
        _check_id(self.id, "session.id")
        _check_id(self.adapter_instance_id, "session.adapter_instance_id")
        _check_id(self.native_id, "session.native_id")
        _check_id(self.work_id, "session.work_id")
        _check_optional_text(self.project_id, "session.project_id")
        _check_optional_text(self.parent_session_id, "session.parent_session_id")
        _check_optional_text(self.replaces_session_id, "session.replaces_session_id")
        _check_optional_text(self.title, "session.title")
        _check_optional_text(self.model, "session.model")
        _check_optional_text(self.provider, "session.provider")
        _check_time(self.observed_at, "session.observed_at")
        if self.last_activity_at is not None:
            _check_time(self.last_activity_at, "session.last_activity_at")


@dataclass(frozen=True)
class Blocker:
    """Explicit unresolved blocker with a sanitized summary."""

    id: str
    reason: str
    summary: str
    observed_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    session_id: str | None = None
    project_id: str | None = None
    resolved_at: datetime | None = None

    def __post_init__(self) -> None:
        _check_id(self.id, "blocker.id")
        _check_text(self.reason, "blocker.reason", allow_empty=False)
        _check_text(self.summary, "blocker.summary")
        _check_time(self.observed_at, "blocker.observed_at")
        _check_optional_text(self.session_id, "blocker.session_id")
        _check_optional_text(self.project_id, "blocker.project_id")
        if self.resolved_at is not None:
            _check_time(self.resolved_at, "blocker.resolved_at")


@dataclass(frozen=True)
class Check:
    """Local verification result. Local checks are not CI."""

    id: str
    name: str
    observed_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    scope: CheckScope = CheckScope.UNKNOWN
    session_id: str | None = None
    project_id: str | None = None
    result: CheckResult = CheckResult.UNKNOWN
    commit: str | None = None
    evidence: tuple[Evidence, ...] = ()

    def __post_init__(self) -> None:
        _check_id(self.id, "check.id")
        _check_text(self.name, "check.name", allow_empty=False)
        _check_time(self.observed_at, "check.observed_at")
        _check_optional_text(self.session_id, "check.session_id")
        _check_optional_text(self.project_id, "check.project_id")
        _check_optional_text(self.commit, "check.commit")


@dataclass(frozen=True)
class Event:
    """Structured allowlisted event with source cursor/version."""

    id: str
    source_id: str
    kind: str
    observed_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    entity_id: str | None = None
    occurred_at: datetime | None = None
    payload: dict[str, str | int | float | bool | None] = field(default_factory=dict)
    cursor: str | None = None
    source_version: str | None = None

    def __post_init__(self) -> None:
        _check_id(self.id, "event.id")
        _check_id(self.source_id, "event.source_id")
        _check_text(self.kind, "event.kind", allow_empty=False)
        _check_time(self.observed_at, "event.observed_at")
        _check_optional_text(self.entity_id, "event.entity_id")
        if self.occurred_at is not None:
            _check_time(self.occurred_at, "event.occurred_at")
        _check_optional_text(self.cursor, "event.cursor")
        _check_optional_text(self.source_version, "event.source_version")


@dataclass(frozen=True)
class SourceHealth:
    """Per-source collection health at snapshot time."""

    source_id: str
    status: SourceStatus = SourceStatus.UNKNOWN
    detail: str | None = None
    observed_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    def __post_init__(self) -> None:
        _check_id(self.source_id, "source_health.source_id")
        _check_optional_text(self.detail, "source_health.detail")
        _check_time(self.observed_at, "source_health.observed_at")


@dataclass(frozen=True)
class CollectionError:
    """Typed collection failure with a stable machine-readable code."""

    code: str
    message: str = ""
    source_id: str | None = None

    def __post_init__(self) -> None:
        _check_text(self.code, "error.code", allow_empty=False)
        _check_text(self.message, "error.message")
        _check_optional_text(self.source_id, "error.source_id")


@dataclass(frozen=True)
class ModelWarning:
    """Compatible-input notice, e.g. an unknown future enum string."""

    code: str
    field: str
    value: str | None = None

    def __post_init__(self) -> None:
        _check_text(self.code, "warning.code", allow_empty=False)
        _check_text(self.field, "warning.field", allow_empty=False)


@dataclass(frozen=True)
class Snapshot:
    """Versioned point-in-time view shared by status/live/JSON outputs."""

    machine: Machine
    generated_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    projects: tuple[Project, ...] = ()
    adapters: tuple[AdapterInfo, ...] = ()
    sessions: tuple[Session, ...] = ()
    blockers: tuple[Blocker, ...] = ()
    checks: tuple[Check, ...] = ()
    events: tuple[Event, ...] = ()
    source_health: tuple[SourceHealth, ...] = ()
    errors: tuple[CollectionError, ...] = ()
    warnings: tuple[ModelWarning, ...] = ()
    omitted_sessions: int = 0
    omitted_events: int = 0

    def __post_init__(self) -> None:
        _check_time(self.generated_at, "generated_at")
        _check_omitted(self.omitted_sessions, "omitted_sessions")
        _check_omitted(self.omitted_events, "omitted_events")


# ---------------------------------------------------------------------------
# Scalar validation helpers
# ---------------------------------------------------------------------------


def _check_text(value: Any, path: str, *, allow_empty: bool = True) -> None:
    if not isinstance(value, str):
        raise ModelError(f"{path}: expected string, got {type(value).__name__}")
    if not allow_empty and not value:
        raise ModelError(f"{path}: must not be empty")
    if len(value) > 8192:
        raise ModelError(f"{path}: string too long")


def _check_optional_text(value: Any, path: str) -> None:
    if value is None:
        return
    _check_text(value, path)


def _check_id(value: Any, path: str) -> None:
    if not isinstance(value, str) or not value:
        raise ModelError(f"{path}: expected non-empty string id")
    if len(value) > 512:
        raise ModelError(f"{path}: id too long")


def _check_time(value: Any, path: str) -> None:
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise ModelError(f"{path}: expected timezone-aware datetime")


def _check_count(value: Any, path: str) -> None:
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ModelError(f"{path}: expected non-negative int or null")


def _check_cost(value: Any, path: str) -> None:
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ModelError(f"{path}: expected non-negative number or null")
    if not math.isfinite(value) or value < 0:
        raise ModelError(f"{path}: expected non-negative number or null")


def _check_omitted(value: Any, path: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ModelError(f"{path}: expected non-negative int")


def _reject_forbidden(mapping: Mapping[str, Any], path: str) -> None:
    for key in mapping:
        if isinstance(key, str) and any(
            part in key.lower() for part in _FORBIDDEN_KEY_PARTS
        ):
            raise ModelError(f"{path}: forbidden field {key!r}")


def _require_mapping(value: Any, path: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ModelError(f"{path}: expected object, got {type(value).__name__}")
    _reject_forbidden(value, path)
    return value


def _optional_str(data: dict[str, Any], key: str, path: str) -> str | None:
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ModelError(f"{path}.{key}: expected string or null")
    if len(value) > 8192:
        raise ModelError(f"{path}.{key}: string too long")
    return value


def _parse_optional_bool(value: Any, path: str) -> bool | None:
    if value is None:
        return None
    if not isinstance(value, bool):
        raise ModelError(f"{path}: expected boolean or null")
    return value


def _required_id(data: dict[str, Any], key: str, path: str) -> str:
    value = data.get(key)
    full = f"{path}.{key}"
    _check_id(value, full)
    return value


def _parse_time(value: Any, path: str) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        text = value
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            raise ModelError(f"{path}: malformed timestamp {value!r}") from None
    else:
        raise ModelError(f"{path}: expected RFC3339 timestamp, got {type(value).__name__}")
    if parsed.tzinfo is None:
        raise ModelError(f"{path}: timestamp must carry a timezone")
    return parsed.astimezone(UTC)


def _format_time(value: datetime) -> str:
    _check_time(value, "timestamp")
    moment = value.astimezone(UTC)
    if moment.microsecond:
        return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_enum(
    cls: type[Enum],
    value: Any,
    path: str,
    warnings: list[ModelWarning],
) -> Enum:
    if not isinstance(value, str):
        raise ModelError(f"{path}: expected enum string, got {type(value).__name__}")
    try:
        return cls(value)  # type: ignore[call-arg]
    except ValueError:
        warnings.append(ModelWarning(code="unknown_enum", field=path))
        return cls("UNKNOWN")  # type: ignore[call-arg]


def _parse_count(value: Any, path: str) -> int | None:
    _check_count(value, path)
    return value


def _parse_cost(value: Any, path: str) -> float | None:
    _check_cost(value, path)
    return None if value is None else float(value)


def _parse_payload(value: Any, path: str) -> dict[str, str | int | float | bool | None]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ModelError(f"{path}: expected payload object or null")
    _reject_forbidden(value, path)
    out: dict[str, str | int | float | bool | None] = {}
    for key, item in value.items():
        item_path = f"{path}.{key}"
        if not isinstance(key, str) or not key or len(key) > 256:
            raise ModelError(f"{item_path}: expected non-empty string key")
        if item is None or isinstance(item, (bool, int, str)):
            if isinstance(item, str) and len(item) > 4096:
                raise ModelError(f"{item_path}: string value too long")
            out[key] = item
        elif isinstance(item, float):
            if not math.isfinite(item):
                raise ModelError(f"{item_path}: non-finite number")
            out[key] = item
        else:
            raise ModelError(f"{item_path}: nested values are not allowlisted")
    return out


def _parse_string_list(value: Any, path: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or any(not isinstance(v, str) for v in value):
        raise ModelError(f"{path}: expected string array")
    return tuple(value)


# ---------------------------------------------------------------------------
# Entity parsing
# ---------------------------------------------------------------------------


def _parse_machine(data: Any) -> Machine:
    mapping = _require_mapping(data, "machine")
    return Machine(
        id=_required_id(mapping, "id", "machine"),
        display_name=_required_id(mapping, "display_name", "machine"),
    )


def _parse_repository_ref(data: Any, path: str) -> RepositoryRef:
    mapping = _require_mapping(data, path)
    root = mapping.get("root")
    _check_text(root, f"{path}.root", allow_empty=False)
    return RepositoryRef(
        root=root,
        worktree_path=_optional_str(mapping, "worktree_path", path),
        branch=_optional_str(mapping, "branch", path),
        commit=_optional_str(mapping, "commit", path),
    )


def _parse_project(data: Any, path: str) -> Project:
    mapping = _require_mapping(data, path)
    worktrees = mapping.get("worktrees", [])
    if worktrees is None:
        worktrees = []
    if not isinstance(worktrees, list):
        raise ModelError(f"{path}.worktrees: expected array")
    return Project(
        id=_required_id(mapping, "id", path),
        label=_required_id(mapping, "label", path),
        roots=_parse_string_list(mapping.get("roots"), f"{path}.roots"),
        worktrees=tuple(
            _parse_repository_ref(item, f"{path}.worktrees[{i}]")
            for i, item in enumerate(worktrees)
        ),
        adapter_instance_ids=_parse_string_list(
            mapping.get("adapter_instance_ids"), f"{path}.adapter_instance_ids"
        ),
    )


def _parse_adapter(data: Any, path: str) -> AdapterInfo:
    mapping = _require_mapping(data, path)
    name = mapping.get("name")
    _check_text(name, f"{path}.name", allow_empty=False)
    return AdapterInfo(
        name=name,
        instance_id=_required_id(mapping, "instance_id", path),
        version=_optional_str(mapping, "version", path),
        capabilities=_parse_string_list(mapping.get("capabilities"), f"{path}.capabilities"),
        provider=_optional_str(mapping, "provider", path),
    )


def _parse_evidence(data: Any, path: str) -> Evidence:
    mapping = _require_mapping(data, path)
    kind = mapping.get("source_kind")
    _check_text(kind, f"{path}.source_kind", allow_empty=False)
    observed = mapping.get("observed_at")
    return Evidence(
        source_kind=kind,
        source_id=_required_id(mapping, "source_id", path),
        field_version=_optional_str(mapping, "field_version", path),
        observed_at=_parse_time(observed, f"{path}.observed_at") if observed is not None else None,
    )


def _parse_evidence_list(value: Any, path: str) -> tuple[Evidence, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise ModelError(f"{path}: expected array")
    return tuple(_parse_evidence(item, f"{path}[{i}]") for i, item in enumerate(value))


def _parse_usage(data: Any, path: str) -> Usage | None:
    if data is None:
        return None
    if not isinstance(data, dict):
        raise ModelError(f"{path}: expected object, got {type(data).__name__}")
    mapping = data
    for key in mapping:
        if not isinstance(key, str):
            continue
        if key in {"reasoning_tokens", "reasoning_in_output"}:
            continue
        if any(part in key.lower() for part in _FORBIDDEN_KEY_PARTS):
            raise ModelError(f"{path}: forbidden field {key!r}")
    allowed = {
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
        "cost_amount",
        "cost_currency",
        "cost_kind",
        "cache_in_input",
        "reasoning_in_output",
    }
    unknown = sorted(set(mapping) - allowed)
    if unknown:
        raise ModelError(f"{path}: unknown usage field {unknown[0]!r}")
    measured_raw = mapping.get("measured_at")
    return Usage(
        scope=_optional_str(mapping, "scope", path),
        mode=_optional_str(mapping, "mode", path),
        measured_at=(
            _parse_time(measured_raw, f"{path}.measured_at") if measured_raw is not None else None
        ),
        request_id=_optional_str(mapping, "request_id", path),
        model=_optional_str(mapping, "model", path),
        provider=_optional_str(mapping, "provider", path),
        input_tokens=_parse_count(mapping.get("input_tokens"), f"{path}.input_tokens"),
        output_tokens=_parse_count(mapping.get("output_tokens"), f"{path}.output_tokens"),
        cache_read_tokens=_parse_count(mapping.get("cache_read_tokens"), f"{path}.cache_read"),
        cache_write_tokens=_parse_count(mapping.get("cache_write_tokens"), f"{path}.cache_write"),
        reasoning_tokens=_parse_count(mapping.get("reasoning_tokens"), f"{path}.reasoning_tokens"),
        total_tokens=_parse_count(mapping.get("total_tokens"), f"{path}.total_tokens"),
        request_count=_parse_count(mapping.get("request_count"), f"{path}.request_count"),
        message_count=_parse_count(mapping.get("message_count"), f"{path}.message_count"),
        context_used_tokens=_parse_count(
            mapping.get("context_used_tokens"), f"{path}.context_used"
        ),
        context_limit_tokens=_parse_count(
            mapping.get("context_limit_tokens"), f"{path}.context_limit"
        ),
        duration_seconds=_parse_cost(mapping.get("duration_seconds"), f"{path}.duration_seconds"),
        cost_amount=_parse_cost(mapping.get("cost_amount"), f"{path}.cost_amount"),
        cost_currency=_optional_str(mapping, "cost_currency", path),
        cost_kind=_optional_str(mapping, "cost_kind", path),
        cache_in_input=_parse_optional_bool(
            mapping.get("cache_in_input"), f"{path}.cache_in_input"
        ),
        reasoning_in_output=_parse_optional_bool(
            mapping.get("reasoning_in_output"), f"{path}.reasoning_in_output"
        ),
    )


def _parse_session(data: Any, path: str, warnings: list[ModelWarning]) -> Session:
    mapping = _require_mapping(data, path)
    native_id = _required_id(mapping, "native_id", path)
    # Whole-session scope defaults the work id to the native id.
    work_id = mapping.get("work_id")
    if work_id is None:
        work_id = native_id
    _check_id(work_id, f"{path}.work_id")
    observed_raw = mapping.get("observed_at")
    if observed_raw is None:
        raise ModelError(f"{path}.observed_at: required timestamp missing")
    activity_raw = mapping.get("last_activity_at")
    return Session(
        id=_required_id(mapping, "id", path),
        adapter_instance_id=_required_id(mapping, "adapter_instance_id", path),
        native_id=native_id,
        work_id=work_id,
        project_id=_optional_str(mapping, "project_id", path),
        role=_parse_enum(SessionRole, mapping.get("role", "UNKNOWN"), f"{path}.role", warnings),
        parent_session_id=_optional_str(mapping, "parent_session_id", path),
        replaces_session_id=_optional_str(mapping, "replaces_session_id", path),
        title=_optional_str(mapping, "title", path),
        model=_optional_str(mapping, "model", path),
        provider=_optional_str(mapping, "provider", path),
        lifecycle=_parse_enum(
            Lifecycle, mapping.get("lifecycle", "UNKNOWN"), f"{path}.lifecycle", warnings
        ),
        observed_at=_parse_time(observed_raw, f"{path}.observed_at"),
        last_activity_at=(
            _parse_time(activity_raw, f"{path}.last_activity_at")
            if activity_raw is not None
            else None
        ),
        freshness=_parse_enum(
            Freshness, mapping.get("freshness", "UNKNOWN"), f"{path}.freshness", warnings
        ),
        evidence=_parse_evidence_list(mapping.get("evidence"), f"{path}.evidence"),
        usage=_parse_usage(mapping.get("usage"), f"{path}.usage"),
    )


def _parse_blocker(data: Any, path: str) -> Blocker:
    mapping = _require_mapping(data, path)
    reason = mapping.get("reason")
    _check_text(reason, f"{path}.reason", allow_empty=False)
    summary = mapping.get("summary", "")
    _check_text(summary, f"{path}.summary")
    observed_raw = mapping.get("observed_at")
    if observed_raw is None:
        raise ModelError(f"{path}.observed_at: required timestamp missing")
    resolved_raw = mapping.get("resolved_at")
    return Blocker(
        id=_required_id(mapping, "id", path),
        reason=reason,
        summary=summary,
        observed_at=_parse_time(observed_raw, f"{path}.observed_at"),
        session_id=_optional_str(mapping, "session_id", path),
        project_id=_optional_str(mapping, "project_id", path),
        resolved_at=(
            _parse_time(resolved_raw, f"{path}.resolved_at") if resolved_raw is not None else None
        ),
    )


def _parse_check(data: Any, path: str, warnings: list[ModelWarning]) -> Check:
    mapping = _require_mapping(data, path)
    name = mapping.get("name")
    _check_text(name, f"{path}.name", allow_empty=False)
    observed_raw = mapping.get("observed_at")
    if observed_raw is None:
        raise ModelError(f"{path}.observed_at: required timestamp missing")
    return Check(
        id=_required_id(mapping, "id", path),
        name=name,
        observed_at=_parse_time(observed_raw, f"{path}.observed_at"),
        scope=_parse_enum(CheckScope, mapping.get("scope", "UNKNOWN"), f"{path}.scope", warnings),
        session_id=_optional_str(mapping, "session_id", path),
        project_id=_optional_str(mapping, "project_id", path),
        result=_parse_enum(
            CheckResult, mapping.get("result", "UNKNOWN"), f"{path}.result", warnings
        ),
        commit=_optional_str(mapping, "commit", path),
        evidence=_parse_evidence_list(mapping.get("evidence"), f"{path}.evidence"),
    )


def _parse_event(data: Any, path: str) -> Event:
    mapping = _require_mapping(data, path)
    kind = mapping.get("kind")
    _check_text(kind, f"{path}.kind", allow_empty=False)
    observed_raw = mapping.get("observed_at")
    if observed_raw is None:
        raise ModelError(f"{path}.observed_at: required timestamp missing")
    occurred_raw = mapping.get("occurred_at")
    return Event(
        id=_required_id(mapping, "id", path),
        source_id=_required_id(mapping, "source_id", path),
        kind=kind,
        observed_at=_parse_time(observed_raw, f"{path}.observed_at"),
        entity_id=_optional_str(mapping, "entity_id", path),
        occurred_at=(
            _parse_time(occurred_raw, f"{path}.occurred_at") if occurred_raw is not None else None
        ),
        payload=_parse_payload(mapping.get("payload"), f"{path}.payload"),
        cursor=_optional_str(mapping, "cursor", path),
        source_version=_optional_str(mapping, "source_version", path),
    )


def _parse_source_health(data: Any, path: str, warnings: list[ModelWarning]) -> SourceHealth:
    mapping = _require_mapping(data, path)
    observed_raw = mapping.get("observed_at")
    if observed_raw is None:
        raise ModelError(f"{path}.observed_at: required timestamp missing")
    return SourceHealth(
        source_id=_required_id(mapping, "source_id", path),
        status=_parse_enum(
            SourceStatus, mapping.get("status", "UNKNOWN"), f"{path}.status", warnings
        ),
        detail=_optional_str(mapping, "detail", path),
        observed_at=_parse_time(observed_raw, f"{path}.observed_at"),
    )


def _parse_error(data: Any, path: str) -> CollectionError:
    mapping = _require_mapping(data, path)
    code = mapping.get("code")
    _check_text(code, f"{path}.code", allow_empty=False)
    message = mapping.get("message", "")
    _check_text(message, f"{path}.message")
    return CollectionError(
        code=code,
        message=message,
        source_id=_optional_str(mapping, "source_id", path),
    )


def _parse_warning(data: Any, path: str) -> ModelWarning:
    mapping = _require_mapping(data, path)
    code = mapping.get("code")
    _check_text(code, f"{path}.code", allow_empty=False)
    field_name = mapping.get("field")
    _check_text(field_name, f"{path}.field", allow_empty=False)
    value = mapping.get("value")
    if value is not None and not isinstance(value, str):
        raise ModelError(f"{path}.value: expected string or null")
    return ModelWarning(code=code, field=field_name, value=value)


def _parse_list(
    value: Any,
    path: str,
    parse: Any,
) -> tuple[Any, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise ModelError(f"{path}: expected array")
    return tuple(parse(item, f"{path}[{i}]") for i, item in enumerate(value))


def _check_unique(items: tuple[Any, ...], path: str, key: str) -> None:
    seen: set[str] = set()
    for item in items:
        item_id = getattr(item, key)
        if item_id in seen:
            raise ModelError(f"{path}: duplicate {key} {item_id!r}")
        seen.add(item_id)


# ---------------------------------------------------------------------------
# Entity serialization
# ---------------------------------------------------------------------------


def _evidence_to_dict(item: Evidence) -> dict[str, Any]:
    return {
        "source_kind": item.source_kind,
        "source_id": item.source_id,
        "field_version": item.field_version,
        "observed_at": _format_time(item.observed_at) if item.observed_at is not None else None,
    }


def _usage_to_dict(item: Usage) -> dict[str, Any]:
    return {
        "scope": item.scope,
        "mode": item.mode,
        "measured_at": (_format_time(item.measured_at) if item.measured_at is not None else None),
        "request_id": item.request_id,
        "model": item.model,
        "provider": item.provider,
        "input_tokens": item.input_tokens,
        "output_tokens": item.output_tokens,
        "cache_read_tokens": item.cache_read_tokens,
        "cache_write_tokens": item.cache_write_tokens,
        "reasoning_tokens": item.reasoning_tokens,
        "total_tokens": item.total_tokens,
        "request_count": item.request_count,
        "message_count": item.message_count,
        "context_used_tokens": item.context_used_tokens,
        "context_limit_tokens": item.context_limit_tokens,
        "duration_seconds": item.duration_seconds,
        "cost_amount": item.cost_amount,
        "cost_currency": item.cost_currency,
        "cost_kind": item.cost_kind,
        "cache_in_input": item.cache_in_input,
        "reasoning_in_output": item.reasoning_in_output,
    }


def _session_to_dict(item: Session) -> dict[str, Any]:
    return {
        "id": item.id,
        "adapter_instance_id": item.adapter_instance_id,
        "native_id": item.native_id,
        "work_id": item.work_id,
        "project_id": item.project_id,
        "role": item.role.value,
        "parent_session_id": item.parent_session_id,
        "replaces_session_id": item.replaces_session_id,
        "title": item.title,
        "model": item.model,
        "provider": item.provider,
        "lifecycle": item.lifecycle.value,
        "observed_at": _format_time(item.observed_at),
        "last_activity_at": (
            _format_time(item.last_activity_at) if item.last_activity_at is not None else None
        ),
        "freshness": item.freshness.value,
        "evidence": [_evidence_to_dict(e) for e in item.evidence],
        "usage": _usage_to_dict(item.usage) if item.usage is not None else None,
    }


def _blocker_to_dict(item: Blocker) -> dict[str, Any]:
    return {
        "id": item.id,
        "session_id": item.session_id,
        "project_id": item.project_id,
        "reason": item.reason,
        "summary": item.summary,
        "observed_at": _format_time(item.observed_at),
        "resolved_at": _format_time(item.resolved_at) if item.resolved_at is not None else None,
    }


def _check_to_dict(item: Check) -> dict[str, Any]:
    return {
        "id": item.id,
        "scope": item.scope.value,
        "session_id": item.session_id,
        "project_id": item.project_id,
        "name": item.name,
        "result": item.result.value,
        "commit": item.commit,
        "observed_at": _format_time(item.observed_at),
        "evidence": [_evidence_to_dict(e) for e in item.evidence],
    }


def _event_to_dict(item: Event) -> dict[str, Any]:
    return {
        "id": item.id,
        "source_id": item.source_id,
        "kind": item.kind,
        "entity_id": item.entity_id,
        "observed_at": _format_time(item.observed_at),
        "occurred_at": _format_time(item.occurred_at) if item.occurred_at is not None else None,
        "payload": dict(item.payload),
        "cursor": item.cursor,
        "source_version": item.source_version,
    }


def _project_to_dict(item: Project) -> dict[str, Any]:
    return {
        "id": item.id,
        "label": item.label,
        "roots": list(item.roots),
        "worktrees": [
            {
                "root": ref.root,
                "worktree_path": ref.worktree_path,
                "branch": ref.branch,
                "commit": ref.commit,
            }
            for ref in item.worktrees
        ],
        "adapter_instance_ids": list(item.adapter_instance_ids),
    }


def _adapter_to_dict(item: AdapterInfo) -> dict[str, Any]:
    return {
        "name": item.name,
        "instance_id": item.instance_id,
        "version": item.version,
        "capabilities": list(item.capabilities),
        "provider": item.provider,
    }


# ---------------------------------------------------------------------------
# Snapshot serialization
# ---------------------------------------------------------------------------


def snapshot_to_dict(snapshot: Snapshot) -> dict[str, Any]:
    """Serialize a snapshot with deterministic entity ordering.

    Every optional field is emitted explicitly (``None`` becomes ``null``);
    lists are sorted by stable id so output bytes are deterministic.
    """
    return {
        "schema_version": SCHEMA_VERSION,
        "generated_at": _format_time(snapshot.generated_at),
        "machine": {"id": snapshot.machine.id, "display_name": snapshot.machine.display_name},
        "projects": [_project_to_dict(p) for p in sorted(snapshot.projects, key=lambda p: p.id)],
        "adapters": [
            _adapter_to_dict(a) for a in sorted(snapshot.adapters, key=lambda a: a.instance_id)
        ],
        "sessions": [_session_to_dict(s) for s in sorted(snapshot.sessions, key=lambda s: s.id)],
        "blockers": [_blocker_to_dict(b) for b in sorted(snapshot.blockers, key=lambda b: b.id)],
        "checks": [_check_to_dict(c) for c in sorted(snapshot.checks, key=lambda c: c.id)],
        "events": [_event_to_dict(e) for e in sorted(snapshot.events, key=lambda e: e.id)],
        "source_health": [
            {
                "source_id": h.source_id,
                "status": h.status.value,
                "detail": h.detail,
                "observed_at": _format_time(h.observed_at),
            }
            for h in sorted(snapshot.source_health, key=lambda h: h.source_id)
        ],
        "errors": [
            {"code": e.code, "message": e.message, "source_id": e.source_id}
            for e in sorted(snapshot.errors, key=lambda e: (e.code, e.source_id or "", e.message))
        ],
        "warnings": [
            {"code": w.code, "field": w.field, "value": w.value}
            for w in sorted(snapshot.warnings, key=lambda w: (w.code, w.field, w.value or ""))
        ],
        "omitted_sessions": snapshot.omitted_sessions,
        "omitted_events": snapshot.omitted_events,
    }


def snapshot_from_dict(data: Any) -> Snapshot:
    """Parse snapshot JSON data, rejecting malformed or unsupported input.

    Compatible unknown enum strings become ``UNKNOWN`` and are recorded in
    ``snapshot.warnings``. Non-string enum values, malformed measurements and
    unsupported ``schema_version`` values raise :class:`ModelError`.
    """
    mapping = _require_mapping(data, "snapshot")
    version = mapping.get("schema_version")
    if isinstance(version, bool) or version != SCHEMA_VERSION:
        raise ModelError(f"snapshot.schema_version: unsupported value {version!r}")
    generated_raw = mapping.get("generated_at")
    if generated_raw is None:
        raise ModelError("snapshot.generated_at: required timestamp missing")
    warnings: list[ModelWarning] = []
    projects = _parse_list(mapping.get("projects"), "projects", _parse_project)
    adapters = _parse_list(mapping.get("adapters"), "adapters", _parse_adapter)
    sessions = _parse_list(
        mapping.get("sessions"),
        "sessions",
        lambda item, path: _parse_session(item, path, warnings),
    )
    blockers = _parse_list(mapping.get("blockers"), "blockers", _parse_blocker)
    checks = _parse_list(
        mapping.get("checks"), "checks", lambda item, path: _parse_check(item, path, warnings)
    )
    events = _parse_list(mapping.get("events"), "events", _parse_event)
    health = _parse_list(
        mapping.get("source_health"),
        "source_health",
        lambda item, path: _parse_source_health(item, path, warnings),
    )
    errors = _parse_list(mapping.get("errors"), "errors", _parse_error)
    stored_warnings = _parse_list(mapping.get("warnings"), "warnings", _parse_warning)
    _check_unique(projects, "projects", "id")
    _check_unique(adapters, "adapters", "instance_id")
    _check_unique(sessions, "sessions", "id")
    _check_unique(blockers, "blockers", "id")
    _check_unique(checks, "checks", "id")
    _check_unique(events, "events", "id")
    _check_unique(health, "source_health", "source_id")
    omitted_sessions = mapping.get("omitted_sessions", 0)
    _check_omitted(omitted_sessions, "omitted_sessions")
    omitted_events = mapping.get("omitted_events", 0)
    _check_omitted(omitted_events, "omitted_events")
    # Store entities in canonical sorted order so in-memory snapshots are as
    # deterministic as their serialized form.
    all_warnings = tuple(
        sorted(
            tuple(warnings) + stored_warnings,
            key=lambda w: (w.code, w.field, w.value or ""),
        )
    )
    ordered_errors = sorted(errors, key=lambda e: (e.code, e.source_id or "", e.message))
    return Snapshot(
        machine=_parse_machine(mapping.get("machine")),
        generated_at=_parse_time(generated_raw, "snapshot.generated_at"),
        projects=tuple(sorted(projects, key=lambda p: p.id)),
        adapters=tuple(sorted(adapters, key=lambda a: a.instance_id)),
        sessions=tuple(sorted(sessions, key=lambda s: s.id)),
        blockers=tuple(sorted(blockers, key=lambda b: b.id)),
        checks=tuple(sorted(checks, key=lambda c: c.id)),
        events=tuple(sorted(events, key=lambda e: e.id)),
        source_health=tuple(sorted(health, key=lambda h: h.source_id)),
        errors=tuple(ordered_errors),
        warnings=all_warnings,
        omitted_sessions=omitted_sessions,
        omitted_events=omitted_events,
    )


def snapshot_to_json(snapshot: Snapshot) -> str:
    """Render deterministic JSON bytes: sorted keys, compact separators."""
    return json.dumps(
        snapshot_to_dict(snapshot), sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )


def snapshot_from_json(text: str | bytes, *, max_bytes: int = MAX_SNAPSHOT_BYTES) -> Snapshot:
    """Parse deterministic snapshot JSON, enforcing a size bound."""
    raw = text.encode("utf-8") if isinstance(text, str) else text
    if len(raw) > max_bytes:
        raise ModelError(f"snapshot: input exceeds {max_bytes} bytes")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise ModelError(f"snapshot: malformed JSON ({exc})") from None
    return snapshot_from_dict(data)
