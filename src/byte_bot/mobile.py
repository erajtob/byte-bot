"""Pure cached semantic query router and compact mobile renderer.

This module accepts only normalized Snapshot data and stable configured project
identities. It performs no filesystem, subprocess, adapter, network, Telegram,
or configuration-source I/O.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum

from byte_bot.model import (
    Blocker,
    Check,
    Event,
    Freshness,
    Project,
    Session,
    Snapshot,
)
from byte_bot.presentation import session_activity_summary
from byte_bot.projects import clean_text

MOBILE_UTF16_LIMIT = 3800
MOBILE_LIST_LIMIT = 5


class CachedQueryVerb(StrEnum):
    STATUS = "status"
    AGENTS = "agents"
    CHECKS = "checks"
    BLOCKERS = "blockers"
    EVENTS = "events"


@dataclass(frozen=True)
class CachedQuery:
    verb: CachedQueryVerb
    project_ids: tuple[str, ...]


@dataclass(frozen=True)
class CachedQueryResult:
    query: CachedQuery
    text: str


def utf16_units(text: str) -> int:
    """Return Telegram-style UTF-16 code units for valid Unicode text."""

    return sum(2 if ord(char) > 0xFFFF else 1 for char in text)


def clip_utf16(text: str, limit: int = MOBILE_UTF16_LIMIT) -> str:
    """Sanitize and bound text without splitting a Unicode code point."""

    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 32:
        raise ValueError("mobile text limit must be an integer >= 32")
    sanitized = _sanitize_mobile_text(text)
    if utf16_units(sanitized) <= limit:
        return sanitized

    suffix = "\n… truncated …"
    budget = limit - utf16_units(suffix)
    output: list[str] = []
    used = 0
    for char in sanitized:
        units = 2 if ord(char) > 0xFFFF else 1
        if used + units > budget:
            break
        output.append(char)
        used += units
    return "".join(output).rstrip() + suffix


def route_cached_query(
    snapshot: Snapshot | None,
    *,
    verb: CachedQueryVerb,
    configured_project_ids: tuple[str, ...],
    project_id: str | None = None,
    now: datetime | None = None,
) -> CachedQueryResult:
    """Route a closed semantic query against cached snapshot data only."""

    configured = tuple(dict.fromkeys(configured_project_ids))
    if project_id is not None and project_id not in configured:
        return CachedQueryResult(
            CachedQuery(verb=verb, project_ids=()),
            clip_utf16(
                f"Unknown project: {project_id}\nUse /projects to list configured projects."
            ),
        )

    requested = (project_id,) if project_id is not None else configured
    query = CachedQuery(verb=verb, project_ids=requested)
    if snapshot is None:
        return CachedQueryResult(
            query,
            "Cached snapshot unavailable. Run byte-bot locally and try again.",
        )

    snapshot_projects = {project.id: project for project in snapshot.projects}
    available_ids = tuple(
        value for value in requested if value in snapshot_projects
    )
    if project_id is not None and not available_ids:
        return CachedQueryResult(
            query,
            clip_utf16(
                f"{project_id}: cached semantic snapshot unavailable."
            ),
        )

    moment = now if now is not None else datetime.now(UTC)
    if moment.tzinfo is None:
        raise ValueError("now must be timezone-aware")

    if not available_ids:
        return CachedQueryResult(
            query,
            "No configured projects are present in the cached semantic snapshot.",
        )

    sections: list[str] = []
    for current_id in available_ids:
        project = snapshot_projects[current_id]
        if verb is CachedQueryVerb.STATUS:
            sections.append(_render_status(snapshot, project, moment))
        elif verb is CachedQueryVerb.AGENTS:
            sections.append(_render_agents(snapshot, project, moment))
        elif verb is CachedQueryVerb.CHECKS:
            sections.append(_render_checks(snapshot, project))
        elif verb is CachedQueryVerb.BLOCKERS:
            sections.append(_render_blockers(snapshot, project))
        elif verb is CachedQueryVerb.EVENTS:
            sections.append(_render_events(snapshot, project))
        else:  # pragma: no cover - StrEnum exhaustiveness guard
            raise ValueError("unsupported cached query verb")

    header = _snapshot_header(snapshot, moment)
    body = "\n\n".join(sections)
    return CachedQueryResult(query, clip_utf16(f"{header}\n\n{body}"))


def _snapshot_header(snapshot: Snapshot, now: datetime) -> str:
    age = max(0, int((now - snapshot.generated_at).total_seconds()))
    if age < 60:
        age_text = f"{age}s ago"
    elif age < 3600:
        age_text = f"{age // 60}m ago"
    else:
        age_text = f"{age // 3600}h ago"
    return f"🐾 Byte · cached {age_text}"


def _sessions(snapshot: Snapshot, project_id: str) -> tuple[Session, ...]:
    return tuple(
        sorted(
            (
                item
                for item in snapshot.sessions
                if item.project_id == project_id
            ),
            key=lambda item: (item.observed_at, item.id),
            reverse=True,
        )
    )


def _checks(snapshot: Snapshot, project_id: str) -> tuple[Check, ...]:
    return tuple(
        sorted(
            (item for item in snapshot.checks if item.project_id == project_id),
            key=lambda item: (item.observed_at, item.id),
            reverse=True,
        )
    )


def _blockers(snapshot: Snapshot, project_id: str) -> tuple[Blocker, ...]:
    return tuple(
        sorted(
            (
                item
                for item in snapshot.blockers
                if item.project_id == project_id
            ),
            key=lambda item: (item.observed_at, item.id),
            reverse=True,
        )
    )


def _project_source_ids(project: Project) -> set[str]:
    """Return adapter instance IDs plus their conventional source-ID suffixes."""
    source_ids = set(project.adapter_instance_ids)
    for adapter_id in project.adapter_instance_ids:
        _, separator, source_id = adapter_id.partition(":")
        if separator and source_id:
            source_ids.add(source_id)
    return source_ids


def _events(snapshot: Snapshot, project: Project) -> tuple[Event, ...]:
    source_ids = _project_source_ids(project)
    return tuple(
        sorted(
            (
                item
                for item in snapshot.events
                if item.source_id in source_ids
            ),
            key=lambda item: (
                item.occurred_at or item.observed_at,
                item.observed_at,
                item.id,
            ),
            reverse=True,
        )
    )


def _state_icon(state: str) -> str:
    return {
        "RUNNING": "🟢",
        "QUEUED": "🟡",
        "READY": "🟣",
        "BLOCKED": "🚨",
        "FAILED": "🔴",
        "DONE": "✅",
        "IDLE": "⚪",
        "SUPERSEDED": "⚪",
        "UNKNOWN": "❔",
    }.get(state, "•")


def _mobile_session_label(session: Session, index: int) -> str:
    adapter = session.adapter_instance_id.partition(":")[0]
    if adapter == "opencode-http":
        return f"OpenCode session {index}"
    if adapter == "codex-exec-jsonl":
        return f"Codex session {index}"
    return f"Agent {index}"


def _safe_intervention(blocker: Blocker) -> str | None:
    return {
        "opencode_pending_permission": "waiting for permission",
        "opencode_pending_form": "waiting for input",
    }.get(blocker.reason)


def _render_status(snapshot: Snapshot, project: Project, now: datetime) -> str:
    sessions = _sessions(snapshot, project.id)
    checks = _checks(snapshot, project.id)
    blockers = _blockers(snapshot, project.id)
    label = _label(project.label)

    lifecycle_counts: dict[str, int] = {}
    freshness_counts: dict[str, int] = {}
    for session in sessions:
        lifecycle_counts[session.lifecycle.value] = (
            lifecycle_counts.get(session.lifecycle.value, 0) + 1
        )
        freshness_counts[session.freshness.value] = (
            freshness_counts.get(session.freshness.value, 0) + 1
        )

    check_counts: dict[str, int] = {}
    for check in checks:
        check_counts[check.result.value] = check_counts.get(check.result.value, 0) + 1

    unresolved = sum(1 for blocker in blockers if blocker.resolved_at is None)
    failed_checks = sum(1 for check in checks if check.result.value == "FAIL")
    current_attention = any(
        session.freshness in {Freshness.FRESH, Freshness.RECENT}
        and session.lifecycle.value in {"READY", "BLOCKED", "FAILED"}
        for session in sessions
    )
    current_work = any(
        session.freshness in {Freshness.FRESH, Freshness.RECENT}
        and session.lifecycle.value in {"RUNNING", "QUEUED"}
        for session in sessions
    )

    lines = [f"{label} · status"]
    if lifecycle_counts:
        summary = " · ".join(
            f"{name} {count}" for name, count in sorted(lifecycle_counts.items())
        )
        lines.append(f"Workers: {summary}")
    else:
        lines.append("Workers: no typed sessions observed")

    if unresolved or failed_checks or current_attention:
        lines.append("🚨 Byte needs you.")
    elif current_work:
        lines.append("🟢 Byte is watching the work.")
    else:
        lines.append("✅ Nothing needs you right now.")

    if freshness_counts:
        lines.append(
            "Freshness: "
            + " · ".join(
                f"{name} {count}"
                for name, count in sorted(freshness_counts.items())
            )
        )
    if check_counts:
        lines.append(
            "Checks: "
            + " · ".join(
                f"{name} {count}"
                for name, count in sorted(check_counts.items())
            )
        )
    else:
        lines.append("Checks: none observed")
    lines.append(f"Blockers: {unresolved} unresolved")

    if any(session.freshness.value == "STALE" for session in sessions):
        lines.append("⚠️ Cached worker evidence includes stale observations.")
    project_health = _project_health(snapshot, project)
    if project_health:
        lines.append("Source health: " + " · ".join(project_health))

    age = max(0, int((now - snapshot.generated_at).total_seconds()))
    if age >= 300:
        lines.append("⚠️ Cached snapshot is older than 5 minutes.")
    return "\n".join(lines)


def _render_agents(snapshot: Snapshot, project: Project, now: datetime) -> str:
    sessions = _sessions(snapshot, project.id)
    label = _label(project.label)
    lines = [f"{label} · agents"]
    if not sessions:
        lines.append("😴 No active typed sessions observed.")
        return "\n".join(lines)

    shown = sessions[:MOBILE_LIST_LIMIT]
    for index, session in enumerate(shown, start=1):
        lines.append(
            f"{_state_icon(session.lifecycle.value)} "
            f"{_mobile_session_label(session, index)} · "
            f"{session.lifecycle.value} · {session.freshness.value}"
        )
        intervention = next(
            (
                label
                for blocker in _blockers(snapshot, project.id)
                if blocker.resolved_at is None
                and blocker.session_id == session.id
                and (label := _safe_intervention(blocker)) is not None
            ),
            None,
        )
        activity = session_activity_summary(snapshot.events, session.id, now=now)
        if intervention is not None:
            lines.append(f"   ↳ {intervention}")
        elif activity is not None:
            state = (
                activity.freshness.value
                if activity.freshness in {Freshness.STALE, Freshness.UNKNOWN}
                else activity.state
            )
            lines.append(
                f'   ↳ {activity.label.replace("-", " ")} · {state}'
            )
        elif (
            session.lifecycle.value in {"RUNNING", "QUEUED"}
            and session.freshness in {Freshness.FRESH, Freshness.RECENT}
        ):
            lines.append("   ↳ working · activity detail unavailable")
    omitted = max(0, len(sessions) - len(shown))
    if omitted:
        lines.append(f"… {omitted} more cached session(s) for this project")
    if snapshot.omitted_sessions:
        lines.append(
            f"Snapshot omitted {snapshot.omitted_sessions} additional session(s) overall."
        )
    return "\n".join(lines)


def _render_checks(snapshot: Snapshot, project: Project) -> str:
    checks = _checks(snapshot, project.id)
    label = _label(project.label)
    lines = [f"{label} · checks"]
    if not checks:
        lines.append("No typed checks observed.")
        return "\n".join(lines)

    shown = checks[:MOBILE_LIST_LIMIT]
    for check in shown:
        icon = {
            "PASS": "✅",
            "FAIL": "🔴",
            "PENDING": "🧪",
            "UNKNOWN": "❔",
        }.get(check.result.value, "•")
        lines.append(f"{icon} {_safe_inline(check.name, 80)} · {check.result.value}")
    omitted = max(0, len(checks) - len(shown))
    if omitted:
        lines.append(f"… {omitted} more check(s)")
    return "\n".join(lines)


def _render_blockers(snapshot: Snapshot, project: Project) -> str:
    blockers = _blockers(snapshot, project.id)
    unresolved = sum(1 for item in blockers if item.resolved_at is None)
    resolved = len(blockers) - unresolved
    label = _label(project.label)
    lines = [
        f"{label} · blockers",
        (
            f"🚨 Unresolved: {unresolved} · Resolved in cache: {resolved}"
            if unresolved
            else f"✅ Unresolved: 0 · Resolved in cache: {resolved}"
        ),
    ]
    if unresolved:
        lines.append(
            "Open the local workspace for blocker details; raw summaries are not sent by default."
        )
    return "\n".join(lines)


def _render_events(snapshot: Snapshot, project: Project) -> str:
    events = _events(snapshot, project)
    label = _label(project.label)
    lines = [f"{label} · events"]
    if not events:
        lines.append("No typed events observed.")
        return "\n".join(lines)

    shown = events[:MOBILE_LIST_LIMIT]
    for event in shown:
        lines.append(f"• {_safe_inline(event.kind, 80)}")
    omitted = max(0, len(events) - len(shown))
    if omitted:
        lines.append(f"… {omitted} more cached event(s) for this project")
    if snapshot.omitted_events:
        lines.append(
            f"Snapshot omitted {snapshot.omitted_events} additional event(s) overall."
        )
    return "\n".join(lines)


def _project_health(snapshot: Snapshot, project: Project) -> list[str]:
    source_ids = _project_source_ids(project)
    statuses = [
        item.status.value
        for item in snapshot.source_health
        if item.source_id in source_ids
    ]
    return sorted(set(statuses))


def _label(value: str) -> str:
    return _safe_inline(value, 120) or "Project"


def _safe_inline(value: str, limit: int) -> str:
    cleaned = _sanitize_mobile_text(value).replace("\n", " ").replace("\t", " ")
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(1, limit - 1)].rstrip() + "…"


def _sanitize_mobile_text(text: str) -> str:
    replaced = "".join(
        "\uFFFD" if 0xD800 <= ord(char) <= 0xDFFF else char
        for char in str(text)
    )
    return clean_text(replaced)
