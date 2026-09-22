"""Pure snapshot-to-view-model projection for human presentation surfaces."""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path

from byte_bot.model import (
    CheckResult,
    Event,
    Freshness,
    Lifecycle,
    Project,
    Session,
    SessionRole,
    Snapshot,
    SourceStatus,
    Usage,
)


class ByteMood(StrEnum):
    ALERT = "ALERT"
    NEEDS_YOU = "NEEDS_YOU"
    WORKING = "WORKING"
    COMPLETE = "COMPLETE"
    RESTING = "RESTING"
    STALE = "STALE"
    UNKNOWN = "UNKNOWN"


@dataclass(frozen=True)
class ByteState:
    mood: ByteMood
    line: str


@dataclass(frozen=True)
class SessionActivitySummary:
    kind: str
    label: str
    state: str
    age_seconds: int
    freshness: Freshness


@dataclass(frozen=True)
class AgentSummary:
    label: str
    state: str
    model: str | None
    usage: str | None
    age_seconds: int
    intervention: str | None = None
    activity: SessionActivitySummary | None = None


@dataclass(frozen=True)
class CheckSummary:
    name: str
    result: str


@dataclass(frozen=True)
class AttentionSummary:
    level: str
    text: str


@dataclass(frozen=True)
class ActivitySummary:
    kind: str
    age_seconds: int


@dataclass(frozen=True)
class WorktreeSummary:
    label: str
    branch: str | None
    commit: str | None


@dataclass(frozen=True)
class ProjectSummary:
    project_id: str
    label: str
    lifecycle_counts: tuple[tuple[str, int], ...]
    check_counts: tuple[tuple[str, int], ...]
    source_health_counts: tuple[tuple[str, int], ...]
    unresolved_blockers: int
    stale_sessions: int
    agents: tuple[AgentSummary, ...]
    worktrees: tuple[WorktreeSummary, ...]
    checks: tuple[CheckSummary, ...]
    attention: tuple[AttentionSummary, ...]
    recent_activity: tuple[ActivitySummary, ...]

    @property
    def worker_count(self) -> int:
        return sum(count for _, count in self.lifecycle_counts)


@dataclass(frozen=True)
class DashboardModel:
    available: bool
    machine_name: str
    generated_at: datetime | None
    age_seconds: int | None
    projects: tuple[ProjectSummary, ...]
    source_health_counts: tuple[tuple[str, int], ...]
    error_count: int
    warning_count: int
    byte: ByteState

    @property
    def project_count(self) -> int:
        return len(self.projects)


_ACTIVITY_LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")
_ACTIVITY_KINDS = frozenset({"tool", "task"})
_ACTIVITY_STATES = frozenset({"RUNNING", "DONE", "FAILED", "UNKNOWN"})


def _ordered_counts(values: list[str]) -> tuple[tuple[str, int], ...]:
    counts = Counter(values)
    return tuple(sorted(counts.items()))


def _age_seconds(moment: datetime, observed_at: datetime) -> int:
    return max(0, int((moment - observed_at).total_seconds()))


def _activity_freshness(age_seconds: int) -> Freshness:
    if age_seconds < 0:
        return Freshness.UNKNOWN
    if age_seconds <= 30:
        return Freshness.FRESH
    if age_seconds <= 120:
        return Freshness.RECENT
    return Freshness.STALE


def session_activity_summary(
    events: tuple[Event, ...] | list[Event],
    session_id: str,
    *,
    now: datetime,
) -> SessionActivitySummary | None:
    """Return the newest recognized bounded activity for one session."""

    candidates = sorted(
        (
            item
            for item in events
            if item.kind == "session.activity" and item.entity_id == session_id
        ),
        key=lambda item: (item.occurred_at or item.observed_at, item.id),
        reverse=True,
    )
    for item in candidates:
        if set(item.payload) != {"kind", "label", "state"}:
            continue
        kind = item.payload.get("kind")
        label = item.payload.get("label")
        state = item.payload.get("state")
        if (
            kind not in _ACTIVITY_KINDS
            or not isinstance(label, str)
            or _ACTIVITY_LABEL_RE.fullmatch(label) is None
            or not isinstance(state, str)
            or state not in _ACTIVITY_STATES
        ):
            continue
        timestamp = item.occurred_at or item.observed_at
        raw_age = int((now - timestamp).total_seconds())
        return SessionActivitySummary(
            kind=kind,
            label=label,
            state=state,
            age_seconds=max(0, raw_age),
            freshness=_activity_freshness(raw_age),
        )
    return None


def _recent_event_text(item: Event, *, now: datetime) -> str:
    if item.kind != "session.activity":
        return item.kind.replace("_", " ")
    if set(item.payload) != {"kind", "label", "state"}:
        return "activity"
    kind = item.payload.get("kind")
    label = item.payload.get("label")
    state = item.payload.get("state")
    if (
        kind in _ACTIVITY_KINDS
        and isinstance(label, str)
        and _ACTIVITY_LABEL_RE.fullmatch(label) is not None
        and isinstance(state, str)
        and state in _ACTIVITY_STATES
    ):
        timestamp = item.occurred_at or item.observed_at
        display_state = "UNKNOWN" if timestamp > now else state
        return f"{kind}: {label} · {display_state}"
    return "activity"


def _usage_text(usage: Usage | None) -> str | None:
    if usage is None:
        return None
    parts: list[str] = []
    if usage.total_tokens is not None:
        parts.append(f"{usage.total_tokens:,} tokens")
    else:
        if usage.input_tokens is not None:
            parts.append(f"{usage.input_tokens:,} in")
        if usage.output_tokens is not None:
            parts.append(f"{usage.output_tokens:,} out")
    if usage.context_percent is not None:
        parts.append(f"context {usage.context_percent:.1f}%")
    return " · ".join(parts) if parts else None


def _session_state(lifecycle: Lifecycle, freshness: Freshness) -> str:
    if freshness is Freshness.STALE:
        return f"STALE · last {lifecycle.value}"
    if freshness is Freshness.UNKNOWN:
        return f"{lifecycle.value} · freshness UNKNOWN"
    return f"{lifecycle.value} · {freshness.value}"


def _compact_label(value: str, limit: int = 48) -> str:
    value = value.strip()
    if len(value) <= limit:
        return value
    return value[: limit - 1] + "…"


def _is_unnamed_opencode_session(item: Session) -> bool:
    return (
        not item.title
        and item.role is SessionRole.UNKNOWN
        and item.adapter_instance_id.startswith("opencode-http:")
    )


def _session_label(item: Session, *, disambiguate_opencode: bool = False) -> str:
    if item.title:
        return item.title
    if item.role is not SessionRole.UNKNOWN:
        return item.role.value.title()
    if _is_unnamed_opencode_session(item):
        label = "OpenCode session"
        if disambiguate_opencode:
            digest = hashlib.sha256(item.native_id.encode("utf-8")).hexdigest()[:6]
            label = f"{label} · {digest}"
        return label
    return item.role.value.title()


def _worktree_rows(project: Project) -> tuple[WorktreeSummary, ...]:
    rows: list[WorktreeSummary] = []
    for item in project.worktrees[:4]:
        path = item.worktree_path or item.root
        label = Path(path).name or "repository"
        rows.append(
            WorktreeSummary(
                label=_compact_label(label),
                branch=None if item.branch is None else _compact_label(item.branch),
                commit=None if item.commit is None else item.commit[:8],
            )
        )
    return tuple(rows)


def _project_source_ids(project: Project) -> set[str]:
    source_ids = set(project.adapter_instance_ids)
    for adapter_id in project.adapter_instance_ids:
        _, separator, source_id = adapter_id.partition(":")
        if separator and source_id:
            source_ids.add(source_id)
    return source_ids


def build_byte_state(snapshot: Snapshot | None) -> ByteState:
    """Derive Byte's mood only from typed cached evidence."""

    if snapshot is None:
        return ByteState(ByteMood.UNKNOWN, "Byte is not sure yet. UNKNOWN.")

    current = tuple(
        session
        for session in snapshot.sessions
        if session.freshness in {Freshness.FRESH, Freshness.RECENT}
    )
    current_lifecycle = {session.lifecycle for session in current}

    if (
        any(item.resolved_at is None for item in snapshot.blockers)
        or any(item.result is CheckResult.FAIL for item in snapshot.checks)
        or any(item.status is SourceStatus.ERROR for item in snapshot.source_health)
        or current_lifecycle & {Lifecycle.BLOCKED, Lifecycle.FAILED}
    ):
        return ByteState(ByteMood.ALERT, "Byte spotted something that needs attention.")
    if Lifecycle.READY in current_lifecycle:
        return ByteState(ByteMood.NEEDS_YOU, "Byte needs you.")
    if current_lifecycle & {Lifecycle.RUNNING, Lifecycle.QUEUED}:
        return ByteState(ByteMood.WORKING, "Byte is working.")
    if Lifecycle.DONE in current_lifecycle:
        return ByteState(ByteMood.COMPLETE, "Byte saw this work finish.")
    if (
        any(session.freshness is Freshness.STALE for session in snapshot.sessions)
        or any(item.status is SourceStatus.DEGRADED for item in snapshot.source_health)
    ):
        return ByteState(ByteMood.STALE, "Byte lost the trail. STALE.")
    if (
        current_lifecycle & {Lifecycle.IDLE, Lifecycle.SUPERSEDED}
        or (
            not snapshot.sessions
            and snapshot.source_health
            and all(item.status is SourceStatus.OK for item in snapshot.source_health)
        )
    ):
        return ByteState(ByteMood.RESTING, "Byte is taking a tiny nap.")
    return ByteState(ByteMood.UNKNOWN, "Byte is not sure yet. UNKNOWN.")


def build_dashboard_model(
    snapshot: Snapshot | None,
    *,
    now: datetime | None = None,
) -> DashboardModel:
    """Project a cached typed snapshot without reading or executing any source."""

    if snapshot is None:
        return DashboardModel(
            available=False,
            machine_name="byte-bot",
            generated_at=None,
            age_seconds=None,
            projects=(),
            source_health_counts=(),
            error_count=0,
            warning_count=0,
            byte=build_byte_state(None),
        )

    moment = now if now is not None else datetime.now(UTC)
    if moment.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    age_seconds = max(0, int((moment - snapshot.generated_at).total_seconds()))
    project_rows: list[ProjectSummary] = []
    for project in sorted(snapshot.projects, key=lambda item: (item.label, item.id)):
        sessions = sorted(
            (item for item in snapshot.sessions if item.project_id == project.id),
            key=lambda item: (item.observed_at, item.id),
            reverse=True,
        )
        checks = sorted(
            (item for item in snapshot.checks if item.project_id == project.id),
            key=lambda item: (item.observed_at, item.id),
            reverse=True,
        )
        blockers = sorted(
            (
                item
                for item in snapshot.blockers
                if item.project_id == project.id and item.resolved_at is None
            ),
            key=lambda item: (item.observed_at, item.id),
            reverse=True,
        )
        source_ids = _project_source_ids(project)
        source_health = tuple(
            item for item in snapshot.source_health if item.source_id in source_ids
        )
        events = sorted(
            (item for item in snapshot.events if item.source_id in source_ids),
            key=lambda item: (item.occurred_at or item.observed_at, item.id),
            reverse=True,
        )

        unnamed_opencode_count = sum(_is_unnamed_opencode_session(item) for item in sessions)
        agent_rows = tuple(
            AgentSummary(
                label=_session_label(
                    item,
                    disambiguate_opencode=unnamed_opencode_count > 1,
                ),
                state=_session_state(item.lifecycle, item.freshness),
                model=item.model or (item.usage.model if item.usage is not None else None),
                usage=_usage_text(item.usage),
                age_seconds=_age_seconds(moment, item.observed_at),
                intervention=next(
                    (
                        blocker.summary
                        for blocker in blockers
                        if blocker.session_id == item.id
                        and blocker.reason
                        in {"opencode_pending_permission", "opencode_pending_form"}
                    ),
                    None,
                ),
                activity=session_activity_summary(events, item.id, now=moment),
            )
            for item in sessions[:8]
        )
        check_rows = tuple(
            CheckSummary(name=item.name, result=item.result.value) for item in checks[:8]
        )

        attention: list[AttentionSummary] = []
        attention.extend(
            AttentionSummary("alert", f"BLOCKED · {item.summary}") for item in blockers[:3]
        )
        attention.extend(
            AttentionSummary("alert", f"FAIL · {item.name}")
            for item in checks
            if item.result is CheckResult.FAIL
        )
        attention.extend(
            AttentionSummary(
                "alert",
                f"{item.lifecycle.value} · {_session_label(item)}",
            )
            for item in sessions
            if item.freshness in {Freshness.FRESH, Freshness.RECENT}
            and (
                item.lifecycle is Lifecycle.FAILED
                or (item.lifecycle is Lifecycle.BLOCKED and not blockers)
            )
        )
        attention.extend(
            AttentionSummary("ready", f"READY · {_session_label(item)}")
            for item in sessions
            if item.freshness in {Freshness.FRESH, Freshness.RECENT}
            and item.lifecycle is Lifecycle.READY
        )
        attention.extend(
            AttentionSummary("alert", "Source health ERROR")
            for item in source_health
            if item.status is SourceStatus.ERROR
        )
        attention.extend(
            AttentionSummary("warn", "Source health DEGRADED")
            for item in source_health
            if item.status is SourceStatus.DEGRADED
        )
        attention.extend(
            AttentionSummary("warn", f"STALE · {_session_label(item)}")
            for item in sessions
            if item.freshness is Freshness.STALE
        )

        project_rows.append(
            ProjectSummary(
                project_id=project.id,
                label=project.label,
                lifecycle_counts=_ordered_counts([item.lifecycle.value for item in sessions]),
                check_counts=_ordered_counts([item.result.value for item in checks]),
                source_health_counts=_ordered_counts([item.status.value for item in source_health]),
                unresolved_blockers=len(blockers),
                stale_sessions=sum(item.freshness is Freshness.STALE for item in sessions),
                agents=agent_rows,
                worktrees=_worktree_rows(project),
                checks=check_rows,
                attention=tuple(attention[:8]),
                recent_activity=tuple(
                    ActivitySummary(
                        kind=_recent_event_text(item, now=moment),
                        age_seconds=_age_seconds(moment, item.occurred_at or item.observed_at),
                    )
                    for item in events[:6]
                ),
            )
        )

    return DashboardModel(
        available=True,
        machine_name=snapshot.machine.display_name,
        generated_at=snapshot.generated_at,
        age_seconds=age_seconds,
        projects=tuple(project_rows),
        source_health_counts=_ordered_counts(
            [item.status.value for item in snapshot.source_health]
        ),
        error_count=len(snapshot.errors),
        warning_count=len(snapshot.warnings),
        byte=build_byte_state(snapshot),
    )
