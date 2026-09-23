"""Pure semantic reducer for evidence-backed byte-bot state.

The reducer stores only compact semantic baselines. It never interprets log text,
performs I/O, or treats absence as completion. First observations and explicit
rebaselines establish state without replaying historical transitions.
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from byte_bot.model import (
    Blocker,
    Check,
    CheckResult,
    Freshness,
    Lifecycle,
    ModelWarning,
    Session,
    SourceHealth,
    SourceStatus,
)

STATE_SCHEMA = 1
TERMINAL_LIFECYCLES = frozenset(
    {Lifecycle.DONE, Lifecycle.FAILED, Lifecycle.SUPERSEDED}
)


class TransitionKind(StrEnum):
    WORKER_STARTED = "worker_started"
    WORKER_REPLACED = "worker_replaced"
    LIFECYCLE_CHANGED = "lifecycle_changed"
    BLOCKER_OPENED = "blocker_opened"
    BLOCKER_RESOLVED = "blocker_resolved"
    VERIFICATION_CHANGED = "verification_changed"
    SOURCE_HEALTH = "source_health"


@dataclass(frozen=True)
class Transition:
    """One accepted semantic change with a persistent local sequence."""

    sequence: int
    kind: TransitionKind
    entity_id: str
    project_id: str | None = None
    source_id: str | None = None
    before: str | None = None
    after: str | None = None
    related_entity_id: str | None = None

    @property
    def replay_key(self) -> str:
        fields = (
            str(self.sequence),
            self.kind.value,
            self.entity_id,
            self.project_id or "",
            self.source_id or "",
            self.before or "",
            self.after or "",
            self.related_entity_id or "",
        )
        return hashlib.sha256("\0".join(fields).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class SessionState:
    id: str
    source_id: str
    native_id: str
    work_id: str
    project_id: str | None
    lifecycle: Lifecycle
    observed_at: datetime
    replaces_session_id: str | None = None


@dataclass(frozen=True)
class BlockerState:
    id: str
    source_id: str
    project_id: str | None
    session_id: str | None
    resolved: bool
    observed_at: datetime


@dataclass(frozen=True)
class CheckState:
    id: str
    source_id: str
    project_id: str | None
    session_id: str | None
    result: CheckResult
    observed_at: datetime


@dataclass(frozen=True)
class SourceState:
    source_id: str
    baselined: bool = False
    complete_baseline: bool = False
    status: SourceStatus = SourceStatus.UNKNOWN
    status_observed_at: datetime | None = None


@dataclass(frozen=True)
class ReducerState:
    """Persistable semantic baseline used by later notification storage."""

    sequence: int = 0
    sources: tuple[SourceState, ...] = ()
    sessions: tuple[SessionState, ...] = ()
    blockers: tuple[BlockerState, ...] = ()
    checks: tuple[CheckState, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "schema": STATE_SCHEMA,
            "sequence": self.sequence,
            "sources": [
                {
                    "source_id": item.source_id,
                    "baselined": item.baselined,
                    "complete_baseline": item.complete_baseline,
                    "status": item.status.value,
                    "status_observed_at": _format_time(item.status_observed_at),
                }
                for item in sorted(self.sources, key=lambda item: item.source_id)
            ],
            "sessions": [
                {
                    "id": item.id,
                    "source_id": item.source_id,
                    "native_id": item.native_id,
                    "work_id": item.work_id,
                    "project_id": item.project_id,
                    "lifecycle": item.lifecycle.value,
                    "observed_at": _format_time(item.observed_at),
                    "replaces_session_id": item.replaces_session_id,
                }
                for item in sorted(self.sessions, key=lambda item: item.id)
            ],
            "blockers": [
                {
                    "id": item.id,
                    "source_id": item.source_id,
                    "project_id": item.project_id,
                    "session_id": item.session_id,
                    "resolved": item.resolved,
                    "observed_at": _format_time(item.observed_at),
                }
                for item in sorted(self.blockers, key=lambda item: item.id)
            ],
            "checks": [
                {
                    "id": item.id,
                    "source_id": item.source_id,
                    "project_id": item.project_id,
                    "session_id": item.session_id,
                    "result": item.result.value,
                    "observed_at": _format_time(item.observed_at),
                }
                for item in sorted(self.checks, key=lambda item: item.id)
            ],
        }

    @classmethod
    def from_dict(cls, raw: object) -> ReducerState:
        if not isinstance(raw, dict) or raw.get("schema") != STATE_SCHEMA:
            raise ValueError("invalid reducer state schema")
        sequence = raw.get("sequence")
        if isinstance(sequence, bool) or not isinstance(sequence, int) or sequence < 0:
            raise ValueError("invalid reducer transition sequence")

        sources = tuple(
            SourceState(
                source_id=_required_text(item, "source_id"),
                baselined=_required_bool(item, "baselined"),
                complete_baseline=_required_bool(item, "complete_baseline"),
                status=_enum_value(SourceStatus, item, "status"),
                status_observed_at=_optional_time(item, "status_observed_at"),
            )
            for item in _object_array(raw, "sources")
        )
        sessions = tuple(
            SessionState(
                id=_required_text(item, "id"),
                source_id=_required_text(item, "source_id"),
                native_id=_required_text(item, "native_id"),
                work_id=_required_text(item, "work_id"),
                project_id=_optional_text(item, "project_id"),
                lifecycle=_enum_value(Lifecycle, item, "lifecycle"),
                observed_at=_required_time(item, "observed_at"),
                replaces_session_id=_optional_text(item, "replaces_session_id"),
            )
            for item in _object_array(raw, "sessions")
        )
        blockers = tuple(
            BlockerState(
                id=_required_text(item, "id"),
                source_id=_required_text(item, "source_id"),
                project_id=_optional_text(item, "project_id"),
                session_id=_optional_text(item, "session_id"),
                resolved=_required_bool(item, "resolved"),
                observed_at=_required_time(item, "observed_at"),
            )
            for item in _object_array(raw, "blockers")
        )
        checks = tuple(
            CheckState(
                id=_required_text(item, "id"),
                source_id=_required_text(item, "source_id"),
                project_id=_optional_text(item, "project_id"),
                session_id=_optional_text(item, "session_id"),
                result=_enum_value(CheckResult, item, "result"),
                observed_at=_required_time(item, "observed_at"),
            )
            for item in _object_array(raw, "checks")
        )
        _ensure_unique(sources, "source_id")
        _ensure_unique(sessions, "id")
        _ensure_unique(blockers, "id")
        _ensure_unique(checks, "id")
        return cls(
            sequence=sequence,
            sources=sources,
            sessions=sessions,
            blockers=blockers,
            checks=checks,
        )


@dataclass(frozen=True)
class SourceObservation:
    """One source's typed evidence for a reducer turn.

    complete is None for incremental evidence, False for a partial enumeration,
    and True for a complete enumeration. A first complete enumeration after only
    partial evidence becomes a silent baseline so recovery cannot replay history.
    """

    source_id: str
    sessions: tuple[Session, ...] = ()
    blockers: tuple[Blocker, ...] = ()
    checks: tuple[Check, ...] = ()
    health: SourceHealth | None = None
    complete: bool | None = None
    rebaseline: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.source_id, str) or not self.source_id:
            raise ValueError("source_id must be a non-empty string")
        if self.complete is not None and not isinstance(self.complete, bool):
            raise ValueError("complete must be boolean or null")
        if not isinstance(self.rebaseline, bool):
            raise ValueError("rebaseline must be boolean")
        if self.health is not None and self.health.source_id != self.source_id:
            raise ValueError("source health identity mismatch")


@dataclass(frozen=True)
class ReducerResult:
    state: ReducerState
    transitions: tuple[Transition, ...] = ()
    warnings: tuple[ModelWarning, ...] = ()


def derive_freshness(
    last_success_at: datetime | None,
    now: datetime,
    *,
    interval_seconds: float,
    ttl_seconds: float | None = None,
    expires_at: datetime | None = None,
) -> Freshness:
    """Derive freshness from successful observation age, never activity age."""

    _check_aware_utc(now, "now")
    if last_success_at is None:
        return Freshness.UNKNOWN
    _check_aware_utc(last_success_at, "last_success_at")
    interval = _positive_finite(interval_seconds, "interval_seconds")
    ttl = (
        3.0 * interval
        if ttl_seconds is None
        else _positive_finite(ttl_seconds, "ttl_seconds")
    )
    if ttl < interval:
        raise ValueError("ttl_seconds must be at least interval_seconds")
    if expires_at is not None:
        _check_aware_utc(expires_at, "expires_at")
        if now > expires_at:
            return Freshness.STALE
        ttl = min(ttl, max(0.0, (expires_at - last_success_at).total_seconds()))

    age = max(0.0, (now - last_success_at).total_seconds())
    if age <= min(interval, ttl):
        return Freshness.FRESH
    if age <= ttl:
        return Freshness.RECENT
    return Freshness.STALE


def reduce_observation(
    state: ReducerState,
    observation: SourceObservation,
) -> ReducerResult:
    """Apply typed source evidence and return a new immutable reducer state."""

    sources = {item.source_id: item for item in state.sources}
    sessions = {item.id: item for item in state.sessions}
    blockers = {item.id: item for item in state.blockers}
    checks = {item.id: item for item in state.checks}
    warnings: list[ModelWarning] = []
    transitions: list[Transition] = []
    sequence = state.sequence

    source = sources.get(observation.source_id)
    first_source_observation = source is None or not source.baselined
    if source is None:
        source = SourceState(source_id=observation.source_id)

    recovery_baseline = (
        observation.complete is True
        and source.baselined
        and not source.complete_baseline
    )
    suppress_transitions = (
        first_source_observation or observation.rebaseline or recovery_baseline
    )
    suppress_new_from_partial = observation.complete is False

    def emit(
        kind: TransitionKind,
        *,
        entity_id: str,
        project_id: str | None = None,
        before: str | None = None,
        after: str | None = None,
        related_entity_id: str | None = None,
    ) -> None:
        nonlocal sequence
        sequence += 1
        transitions.append(
            Transition(
                sequence=sequence,
                kind=kind,
                entity_id=entity_id,
                project_id=project_id,
                source_id=observation.source_id,
                before=before,
                after=after,
                related_entity_id=related_entity_id,
            )
        )

    for item in sorted(observation.sessions, key=lambda value: value.id):
        incoming_source = _session_source(item)
        if incoming_source is not None and incoming_source != observation.source_id:
            warnings.append(
                ModelWarning(
                    code="source_mismatch",
                    field="session.evidence.source_id",
                    value=incoming_source[:64],
                )
            )
            continue
        previous = sessions.get(item.id)
        if previous is None:
            replacement = item.replaces_session_id
            known_replacement = replacement is not None and replacement in sessions
            sessions[item.id] = SessionState(
                id=item.id,
                source_id=observation.source_id,
                native_id=item.native_id,
                work_id=item.work_id,
                project_id=item.project_id,
                lifecycle=item.lifecycle,
                observed_at=item.observed_at,
                replaces_session_id=replacement,
            )
            if known_replacement:
                old = sessions[replacement]
                if old.lifecycle not in TERMINAL_LIFECYCLES:
                    sessions[replacement] = SessionState(
                        id=old.id,
                        source_id=old.source_id,
                        native_id=old.native_id,
                        work_id=old.work_id,
                        project_id=old.project_id,
                        lifecycle=Lifecycle.SUPERSEDED,
                        observed_at=max(old.observed_at, item.observed_at),
                        replaces_session_id=old.replaces_session_id,
                    )
            elif replacement is not None:
                warnings.append(
                    ModelWarning(
                        code="unresolved_replacement",
                        field="session.replaces_session_id",
                        value=replacement[:64],
                    )
                )
            if not suppress_transitions and not suppress_new_from_partial:
                if known_replacement:
                    emit(
                        TransitionKind.WORKER_REPLACED,
                        entity_id=item.id,
                        project_id=item.project_id,
                        after=item.lifecycle.value,
                        related_entity_id=replacement,
                    )
                else:
                    emit(
                        TransitionKind.WORKER_STARTED,
                        entity_id=item.id,
                        project_id=item.project_id,
                        after=item.lifecycle.value,
                    )
            continue

        if item.work_id != previous.work_id:
            warnings.append(
                ModelWarning(
                    code="work_id_conflict",
                    field="session.work_id",
                    value=item.work_id[:64],
                )
            )
            continue
        ordering = _ordering(previous.observed_at, item.observed_at)
        if ordering < 0:
            warnings.append(
                ModelWarning(
                    code="out_of_order_evidence",
                    field="session.observed_at",
                    value=item.id[:64],
                )
            )
            continue

        next_lifecycle = previous.lifecycle
        lifecycle_changed = item.lifecycle != previous.lifecycle
        if ordering == 0 and lifecycle_changed:
            warnings.append(
                ModelWarning(
                    code="conflicting_evidence",
                    field="session.lifecycle",
                    value=item.id[:64],
                )
            )
            lifecycle_changed = False
        elif lifecycle_changed:
            if (
                item.lifecycle is Lifecycle.UNKNOWN
                and previous.lifecycle is not Lifecycle.UNKNOWN
            ):
                warnings.append(
                    ModelWarning(
                        code="unknown_lifecycle_ignored",
                        field="session.lifecycle",
                        value=item.id[:64],
                    )
                )
                lifecycle_changed = False
            elif (
                previous.lifecycle in TERMINAL_LIFECYCLES
                and item.lifecycle is not previous.lifecycle
            ):
                warnings.append(
                    ModelWarning(
                        code="terminal_lifecycle_conflict",
                        field="session.lifecycle",
                        value=item.id[:64],
                    )
                )
                lifecycle_changed = False
            else:
                next_lifecycle = item.lifecycle

        next_replaces = previous.replaces_session_id
        replacement_transition = False
        replacement_changed = item.replaces_session_id != previous.replaces_session_id
        if ordering == 0 and replacement_changed:
            warnings.append(
                ModelWarning(
                    code="conflicting_evidence",
                    field="session.replaces_session_id",
                    value=item.id[:64],
                )
            )
            replacement_changed = False
        if replacement_changed:
            if (
                previous.replaces_session_id is None
                and item.replaces_session_id is not None
            ):
                if (
                    item.replaces_session_id in sessions
                    and item.replaces_session_id != item.id
                ):
                    next_replaces = item.replaces_session_id
                    replacement_transition = True
                    old = sessions[item.replaces_session_id]
                    if old.lifecycle not in TERMINAL_LIFECYCLES:
                        sessions[item.replaces_session_id] = SessionState(
                            id=old.id,
                            source_id=old.source_id,
                            native_id=old.native_id,
                            work_id=old.work_id,
                            project_id=old.project_id,
                            lifecycle=Lifecycle.SUPERSEDED,
                            observed_at=max(old.observed_at, item.observed_at),
                            replaces_session_id=old.replaces_session_id,
                        )
                else:
                    warnings.append(
                        ModelWarning(
                            code="unresolved_replacement",
                            field="session.replaces_session_id",
                            value=item.replaces_session_id[:64],
                        )
                    )
            elif item.replaces_session_id is not None:
                warnings.append(
                    ModelWarning(
                        code="replacement_conflict",
                        field="session.replaces_session_id",
                        value=item.replaces_session_id[:64],
                    )
                )

        sessions[item.id] = SessionState(
            id=previous.id,
            source_id=previous.source_id,
            native_id=previous.native_id,
            work_id=previous.work_id,
            project_id=item.project_id,
            lifecycle=next_lifecycle,
            observed_at=max(previous.observed_at, item.observed_at),
            replaces_session_id=next_replaces,
        )
        if not suppress_transitions:
            if replacement_transition:
                emit(
                    TransitionKind.WORKER_REPLACED,
                    entity_id=item.id,
                    project_id=item.project_id,
                    after=next_lifecycle.value,
                    related_entity_id=next_replaces,
                )
            if lifecycle_changed:
                emit(
                    TransitionKind.LIFECYCLE_CHANGED,
                    entity_id=item.id,
                    project_id=item.project_id,
                    before=previous.lifecycle.value,
                    after=next_lifecycle.value,
                )

    for item in sorted(observation.blockers, key=lambda value: value.id):
        previous = blockers.get(item.id)
        resolved = item.resolved_at is not None
        if previous is None:
            blockers[item.id] = BlockerState(
                id=item.id,
                source_id=observation.source_id,
                project_id=item.project_id,
                session_id=item.session_id,
                resolved=resolved,
                observed_at=item.observed_at,
            )
            if (
                not resolved
                and not suppress_transitions
                and not suppress_new_from_partial
            ):
                emit(
                    TransitionKind.BLOCKER_OPENED,
                    entity_id=item.id,
                    project_id=item.project_id,
                    after="open",
                    related_entity_id=item.session_id,
                )
            continue
        ordering = _ordering(previous.observed_at, item.observed_at)
        if ordering < 0:
            warnings.append(
                ModelWarning(
                    code="out_of_order_evidence",
                    field="blocker.observed_at",
                    value=item.id[:64],
                )
            )
            continue
        if ordering == 0 and resolved != previous.resolved:
            warnings.append(
                ModelWarning(
                    code="conflicting_evidence",
                    field="blocker.resolved",
                    value=item.id[:64],
                )
            )
            continue
        blockers[item.id] = BlockerState(
            id=previous.id,
            source_id=previous.source_id,
            project_id=item.project_id,
            session_id=item.session_id,
            resolved=resolved,
            observed_at=max(previous.observed_at, item.observed_at),
        )
        if resolved != previous.resolved and not suppress_transitions:
            emit(
                (
                    TransitionKind.BLOCKER_RESOLVED
                    if resolved
                    else TransitionKind.BLOCKER_OPENED
                ),
                entity_id=item.id,
                project_id=item.project_id,
                before="resolved" if previous.resolved else "open",
                after="resolved" if resolved else "open",
                related_entity_id=item.session_id,
            )

    for item in sorted(observation.checks, key=lambda value: value.id):
        incoming_source = _check_source(item)
        if incoming_source is not None and incoming_source != observation.source_id:
            warnings.append(
                ModelWarning(
                    code="source_mismatch",
                    field="check.evidence.source_id",
                    value=incoming_source[:64],
                )
            )
            continue
        previous = checks.get(item.id)
        if previous is None:
            checks[item.id] = CheckState(
                id=item.id,
                source_id=observation.source_id,
                project_id=item.project_id,
                session_id=item.session_id,
                result=item.result,
                observed_at=item.observed_at,
            )
            if not suppress_transitions and not suppress_new_from_partial:
                emit(
                    TransitionKind.VERIFICATION_CHANGED,
                    entity_id=item.id,
                    project_id=item.project_id,
                    before=None,
                    after=item.result.value,
                )
            continue
        ordering = _ordering(previous.observed_at, item.observed_at)
        if ordering < 0:
            warnings.append(
                ModelWarning(
                    code="out_of_order_evidence",
                    field="check.observed_at",
                    value=item.id[:64],
                )
            )
            continue
        if ordering == 0 and item.result != previous.result:
            warnings.append(
                ModelWarning(
                    code="conflicting_evidence",
                    field="check.result",
                    value=item.id[:64],
                )
            )
            continue
        next_result = previous.result
        changed = item.result != previous.result
        if (
            changed
            and item.result is CheckResult.UNKNOWN
            and previous.result is not CheckResult.UNKNOWN
        ):
            warnings.append(
                ModelWarning(
                    code="unknown_check_result_ignored",
                    field="check.result",
                    value=item.id[:64],
                )
            )
            changed = False
        elif changed:
            next_result = item.result
        checks[item.id] = CheckState(
            id=previous.id,
            source_id=previous.source_id,
            project_id=item.project_id,
            session_id=item.session_id,
            result=next_result,
            observed_at=max(previous.observed_at, item.observed_at),
        )
        if changed and not suppress_transitions:
            emit(
                TransitionKind.VERIFICATION_CHANGED,
                entity_id=item.id,
                project_id=item.project_id,
                before=previous.result.value,
                after=next_result.value,
            )

    if observation.health is not None:
        health = observation.health
        if source.status_observed_at is None:
            source = SourceState(
                source_id=source.source_id,
                baselined=True,
                complete_baseline=source.complete_baseline,
                status=health.status,
                status_observed_at=health.observed_at,
            )
        else:
            ordering = _ordering(source.status_observed_at, health.observed_at)
            if ordering < 0:
                warnings.append(
                    ModelWarning(
                        code="out_of_order_evidence",
                        field="source_health.observed_at",
                        value=observation.source_id[:64],
                    )
                )
            elif ordering == 0 and health.status != source.status:
                warnings.append(
                    ModelWarning(
                        code="conflicting_evidence",
                        field="source_health.status",
                        value=observation.source_id[:64],
                    )
                )
            else:
                previous_status = source.status
                source = SourceState(
                    source_id=source.source_id,
                    baselined=True,
                    complete_baseline=source.complete_baseline,
                    status=health.status,
                    status_observed_at=max(
                        source.status_observed_at, health.observed_at
                    ),
                )
                if health.status != previous_status and not suppress_transitions:
                    emit(
                        TransitionKind.SOURCE_HEALTH,
                        entity_id=observation.source_id,
                        before=previous_status.value,
                        after=health.status.value,
                    )

    complete_baseline = (
        observation.complete is True
        if observation.rebaseline
        else source.complete_baseline or observation.complete is True
    )
    source = SourceState(
        source_id=source.source_id,
        baselined=True,
        complete_baseline=complete_baseline,
        status=source.status,
        status_observed_at=source.status_observed_at,
    )
    sources[source.source_id] = source

    return ReducerResult(
        state=ReducerState(
            sequence=sequence,
            sources=tuple(sorted(sources.values(), key=lambda item: item.source_id)),
            sessions=tuple(sorted(sessions.values(), key=lambda item: item.id)),
            blockers=tuple(sorted(blockers.values(), key=lambda item: item.id)),
            checks=tuple(sorted(checks.values(), key=lambda item: item.id)),
        ),
        transitions=tuple(transitions),
        warnings=tuple(warnings),
    )


def _session_source(item: Session) -> str | None:
    sources = {evidence.source_id for evidence in item.evidence}
    if not sources:
        return None
    if len(sources) == 1:
        return next(iter(sources))
    return "__conflict__"


def _check_source(item: Check) -> str | None:
    sources = {evidence.source_id for evidence in item.evidence}
    if not sources:
        return None
    if len(sources) == 1:
        return next(iter(sources))
    return "__conflict__"


def _ordering(previous: datetime, incoming: datetime) -> int:
    if incoming < previous:
        return -1
    if incoming > previous:
        return 1
    return 0


def _positive_finite(value: float, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a positive finite number")
    parsed = float(value)
    if not math.isfinite(parsed) or parsed <= 0:
        raise ValueError(f"{name} must be a positive finite number")
    return parsed


def _check_aware_utc(value: datetime, name: str) -> None:
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise ValueError(f"{name} must be timezone-aware")
    if value.utcoffset() != UTC.utcoffset(value):
        raise ValueError(f"{name} must use UTC")


def _format_time(value: datetime | None) -> str | None:
    if value is None:
        return None
    _check_aware_utc(value, "timestamp")
    return value.isoformat(timespec="microseconds").replace("+00:00", "Z")


def _parse_time(value: object) -> datetime:
    if not isinstance(value, str) or not value.endswith("Z"):
        raise ValueError("invalid reducer timestamp")
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError as exc:
        raise ValueError("invalid reducer timestamp") from exc
    _check_aware_utc(parsed, "timestamp")
    return parsed


def _object_array(raw: dict[str, Any], key: str) -> list[dict[str, Any]]:
    value = raw.get(key)
    if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
        raise ValueError(f"reducer state {key} must be an object array")
    return value


def _required_text(raw: dict[str, Any], key: str) -> str:
    value = raw.get(key)
    if not isinstance(value, str) or not value:
        raise ValueError(f"invalid reducer field {key}")
    return value


def _optional_text(raw: dict[str, Any], key: str) -> str | None:
    value = raw.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise ValueError(f"invalid reducer field {key}")
    return value


def _required_bool(raw: dict[str, Any], key: str) -> bool:
    value = raw.get(key)
    if not isinstance(value, bool):
        raise ValueError(f"invalid reducer field {key}")
    return value


def _required_time(raw: dict[str, Any], key: str) -> datetime:
    return _parse_time(raw.get(key))


def _optional_time(raw: dict[str, Any], key: str) -> datetime | None:
    value = raw.get(key)
    return None if value is None else _parse_time(value)


def _enum_value(enum_type: Any, raw: dict[str, Any], key: str) -> Any:
    value = raw.get(key)
    if not isinstance(value, str):
        raise ValueError(f"invalid reducer field {key}")
    try:
        return enum_type(value)
    except ValueError as exc:
        raise ValueError(f"invalid reducer field {key}") from exc


def _ensure_unique(items: tuple[Any, ...], field_name: str) -> None:
    values = [getattr(item, field_name) for item in items]
    if len(values) != len(set(values)):
        raise ValueError(f"duplicate reducer {field_name}")
