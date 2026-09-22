from __future__ import annotations

import hashlib
import hmac
import math
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from byte_bot.adapters.codex_exec_jsonl import (
    ADAPTER_NAME as CODEX_ADAPTER_NAME,
)
from byte_bot.adapters.codex_exec_jsonl import (
    CAPABILITIES as CODEX_CAPABILITIES,
)
from byte_bot.adapters.codex_exec_jsonl import (
    observe_codex_capture,
)
from byte_bot.adapters.legacy import (
    SNAPSHOT_CAPABILITIES,
    CompatibilityCache,
    LegacySource,
    build_legacy_source,
    legacy_source_id,
    observe_legacy,
)
from byte_bot.adapters.opencode_http import (
    ADAPTER_NAME as OPENCODE_ADAPTER_NAME,
)
from byte_bot.adapters.opencode_http import (
    CAPABILITIES as OPENCODE_CAPABILITIES,
)
from byte_bot.adapters.opencode_http import (
    observe_opencode,
)
from byte_bot.config import (
    Config,
    ProjectConfig,
    SourceConfig,
    telegram_transport,
    telegram_transport_enabled,
)
from byte_bot.disclosure import (
    LegacyConsent,
    LegacySourceConsent,
    consent_path_for_state,
    parse_legacy_consent,
)
from byte_bot.journal_bridge import (
    FIELD_VERSION as JOURNAL_FIELD_VERSION,
)
from byte_bot.journal_bridge import (
    JournalFeedState,
    baseline_feed_cursor,
    empty_feed_state,
    observe_journal,
)
from byte_bot.mobile import CachedQueryVerb, clip_utf16, route_cached_query
from byte_bot.model import (
    AdapterInfo,
    Blocker,
    Check,
    CollectionError,
    Event,
    Machine,
    ModelWarning,
    Project,
    Session,
    Snapshot,
    SourceHealth,
    SourceStatus,
    snapshot_from_dict,
    snapshot_to_dict,
)
from byte_bot.notifications import (
    SAFE_NOTIFICATION_FIELDS,
    TELEGRAM_DESTINATION_ID,
    DeliveryAuthorization,
    NotificationFailureReason,
    NotificationItem,
    NotificationState,
    ReauthorizationAction,
    acknowledge_notification,
    enqueue_transitions,
    fail_notification,
    next_due_notification,
    prune_notification_state,
    reauthorize_notification,
    render_notification,
    replace_notification,
    schedule_notification_retry,
    seconds_until_notification,
    suppress_notification,
)
from byte_bot.projects import (
    JournalCursor,
    blocker_lines,
    clean_text,
    run_command,
    tail_lines,
)
from byte_bot.repository import observe_repository
from byte_bot.state import ReducerState, SourceObservation, reduce_observation
from byte_bot.storage import load_json, write_private_json
from byte_bot.structured_source import (
    SnapshotFeedState,
    StructuredSnapshotResult,
    observe_snapshot,
)
from byte_bot.telegram import (
    TelegramClient,
    TelegramError,
    TelegramPermanentError,
    TelegramRateLimitedError,
    TelegramUncertainError,
    parse_navigation_callback,
)
from byte_bot.telegram_setup import normalize_pair_code

MAX_RENDER = 3800

PAIR_EXPIRY_SECONDS = 600
PAIR_MAX_ATTEMPTS = 5

JOURNAL_INTERVAL_SECONDS = 5.0
TRANSPORT_BACKOFF_SECONDS = 5.0
PERMANENT_TRANSPORT_PAUSE_SECONDS = 300.0
MAX_SESSIONS = 100
MAX_EVENTS = 1000
MAX_OTHER_ENTITIES = 1000
MAX_ACCEPTED_EVENT_IDS = 1000
NOTIFICATION_HEALTH_SOURCE_ID = "notifications:outbox"
_UNASSIGNED_PROJECT_BASE_ID = "__byte_unassigned__"
_UNASSIGNED_PROJECT_LABEL = "Other / unassigned"


def _unassigned_project_id(config: Config) -> str:
    configured = {project.project_id.casefold() for project in config.projects}
    candidate = _UNASSIGNED_PROJECT_BASE_ID
    while candidate.casefold() in configured:
        candidate = f"_{candidate}"
    return candidate


@dataclass
class _ScheduledObservation:
    key: str
    kind: str
    project: ProjectConfig | None
    source_id: str
    interval_seconds: float
    view: str | None = None
    source: SourceConfig | None = None
    next_due: float = 0.0


def snapshot_path_for_state(state_file: Path) -> Path:
    return Path(state_file).with_name("snapshot.json")


def compatibility_path_for_state(state_file: Path) -> Path:
    return Path(state_file).with_name("compatibility.json")


def load_cached_snapshot(state_file: Path) -> Snapshot | None:
    path = snapshot_path_for_state(state_file)
    if not path.exists():
        return None
    return snapshot_from_dict(load_json(path))


def load_compatibility_cache(state_file: Path) -> CompatibilityCache:
    path = compatibility_path_for_state(state_file)
    if not path.exists():
        return CompatibilityCache()
    return CompatibilityCache.from_dict(load_json(path))


def load_legacy_consent(state_file: Path) -> LegacyConsent | None:
    """Load the private disclosure sidecar fail-closed."""

    path = consent_path_for_state(state_file)
    if not path.exists():
        return None
    try:
        return parse_legacy_consent(load_json(path))
    except Exception:
        return None


def config_legacy_consent(
    config: Config,
    state: dict[str, Any],
) -> LegacyConsent | None:
    """Project schema-2 disclosure settings into the existing B18 consent gate."""

    if config.schema != 2:
        return None
    transport = next(
        (
            item
            for item in config.transports
            if item.type == "telegram" and item.enabled
        ),
        None,
    )
    if transport is None:
        return None
    pairing_generation = _parse_nonnegative_int(state.get("pairing_generation"))
    revision = _parse_nonnegative_int(state.get("disclosure_revision"))
    if pairing_generation is None or revision is None:
        return None
    if transport.disclosure_revision != revision:
        return None

    source_projects = {
        source.source_id: source.project_id
        for source in config.sources
        if source.adapter == "legacy-command"
    }
    policies: dict[str, LegacySourceConsent] = {}
    for source_id, policy in transport.legacy_disclosure:
        policies[source_id] = LegacySourceConsent(
            opaque_views=policy.opaque_views,
            raw_log=policy.raw_log,
        )
        project_id = source_projects.get(source_id)
        if policy.raw_log and project_id is not None:
            policies[_journal_source_id(project_id)] = LegacySourceConsent(
                raw_log=True
            )
    return LegacyConsent(
        destination_id=TELEGRAM_DESTINATION_ID,
        pairing_generation=pairing_generation,
        revision=revision,
        sources=tuple(sorted(policies.items())),
    )


def _journal_source_id(project_id: str) -> str:
    return f"journal-{project_id.casefold()}"


def _parse_id(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    return None


def _parse_nonnegative_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _parse_epoch(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        result = float(value)
        if result != result or result in (float("inf"), float("-inf")):
            return None
        return result
    return None


def clip(text: str, limit: int = MAX_RENDER) -> str:
    text = clean_text(text)
    if len(text) <= limit:
        return text
    return text[: limit - 24].rstrip() + "\n… output truncated …"


def select_project(config: Config, selector: str | None) -> ProjectConfig | None:
    if not selector:
        return None
    wanted = selector.strip().lower()
    for project in config.projects:
        if wanted in {project.project_id.lower(), project.name.lower()}:
            return project
    return None


def project_status(
    project: ProjectConfig,
    config: Config,
    agents: bool = False,
    *,
    clip_output: bool = True,
    telegram: bool = False,
) -> str:
    surface_specific = False
    if telegram and agents and project.telegram_agents_command:
        argv = project.telegram_agents_command
        surface_specific = True
    elif telegram and not agents and project.telegram_status_command:
        argv = project.telegram_status_command
        surface_specific = True
    else:
        argv = (
            project.agents_command if agents and project.agents_command else project.status_command
        )
    timeout = project.command_timeout_seconds or config.command_timeout_seconds
    result = run_command(argv, timeout)
    icon = "✅" if result.ok else "⚠️"
    text = (
        result.text if result.ok and surface_specific else f"{icon} {project.name}\n{result.text}"
    )
    return clip(text) if clip_output else clean_text(text)


def render_status(
    config: Config,
    selector: str | None = None,
    agents: bool = False,
    *,
    clip_output: bool = True,
    telegram: bool = False,
) -> str:
    if selector:
        project = select_project(config, selector)
        if project is None:
            return f"Unknown project: {selector}\nUse /projects to list configured projects."
        return project_status(
            project, config, agents=agents, clip_output=clip_output, telegram=telegram
        )
    if not config.projects:
        return "No projects are configured."
    pieces = [
        project_status(project, config, agents=agents, clip_output=clip_output, telegram=telegram)
        for project in config.projects
    ]
    text = "\n\n".join(pieces)
    return clip(text) if clip_output else clean_text(text)


def render_cached_status(
    config: Config,
    cache: CompatibilityCache,
    selector: str | None = None,
    agents: bool = False,
    *,
    now: float | None = None,
) -> str:
    """Render only precollected local legacy text; never execute a source."""
    projects = config.projects
    if selector:
        project = select_project(config, selector)
        if project is None:
            return clean_text(f"Unknown project: {selector}")
        projects = (project,)
    if not projects:
        return "No projects are configured."

    pieces: list[str] = []
    for project in projects:
        source_id = legacy_source_id(project.project_id)
        view = "agents" if agents and project.agents_command else "status"
        text = cache.get_local(source_id, view, now=now)
        if text is None:
            pieces.append(f"⚠️ {project.name}\nCached {view} unavailable.")
        else:
            pieces.append(f"✅ {project.name}\n{text}")
    return clean_text("\n\n".join(pieces))


def render_projects(config: Config) -> str:
    if not config.projects:
        return "No projects are configured."
    lines = ["🐾 Byte · projects"]
    for project in config.projects:
        source_count = sum(
            1 for source in config.sources if source.project_id == project.project_id
        )
        if source_count == 0:
            source_count += int(bool(project.status_command))
            source_count += int(project.journal is not None)
        source_summary = (
            f"{source_count} source configured"
            if source_count == 1
            else f"{source_count} sources configured"
        )
        lines.append(
            f"• {project.name} ({project.project_id}) — {source_summary}"
        )
    return "\n".join(lines)


def render_blockers(config: Config, selector: str | None = None) -> str:
    projects = config.projects
    if selector:
        project = select_project(config, selector)
        if project is None:
            return clean_text(f"Unknown project: {selector}")
        projects = (project,)
    sections = []
    for project in projects:
        lines = blocker_lines(project)
        if lines:
            sections.append(f"🔴 {project.name} — recent blocker markers\n" + "\n".join(lines))
        else:
            sections.append(f"🟢 {project.name} — no blocker markers in the recent journal window")
    return clip("\n\n".join(sections) if sections else "No projects are configured.")


def render_log(config: Config, selector: str | None = None) -> str:
    projects = config.projects
    if selector:
        project = select_project(config, selector)
        if project is None:
            return clean_text(f"Unknown project: {selector}")
        projects = (project,)
    sections = []
    for project in projects:
        if project.journal is None:
            sections.append(f"{project.name}: no journal configured")
            continue
        lines = tail_lines(project.journal, 12)
        sections.append(
            f"{project.name} — recent events\n"
            + ("\n".join(lines) if lines else "No journal entries.")
        )
    return clip("\n\n".join(sections) if sections else "No projects are configured.")


class ByteApp:
    def __init__(
        self,
        config: Config,
        client: TelegramClient | None,
        state_file: Path,
        *,
        clock: Callable[[], float] | None = None,
        monotonic: Callable[[], float] | None = None,
        sleep: Callable[[float], None] | None = None,
        utcnow: Callable[[], datetime] | None = None,
    ) -> None:
        self.config = config
        self._unassigned_project_id = _unassigned_project_id(config)
        self.client = client
        self.state_file = Path(state_file)
        self._clock = clock if clock is not None else time.time
        self._monotonic = monotonic if monotonic is not None else time.monotonic
        self._sleep = sleep if sleep is not None else time.sleep
        self._utcnow = utcnow if utcnow is not None else lambda: datetime.now(UTC)
        self.state = load_json(
            self.state_file,
            {"schema": 1, "telegram_offset": 0, "journal_positions": {}},
        )
        self.state.setdefault("schema", 1)
        self.state.setdefault("telegram_offset", 0)
        self.state.setdefault("journal_positions", {})
        self.state.setdefault("normalized_journals", {})
        self.state.setdefault("structured_snapshots", {})

        raw_reducer = self.state.get("semantic_reducer")
        self._reducer_state = (
            ReducerState()
            if raw_reducer is None
            else ReducerState.from_dict(raw_reducer)
        )
        raw_notifications = self.state.get("notifications")
        self._notification_state = NotificationState.from_dict(raw_notifications)
        self.state["semantic_reducer"] = self._reducer_state.to_dict()
        self.state["notifications"] = self._notification_state.to_dict()

        accepted = self.state.get("accepted_event_ids", [])
        if not isinstance(accepted, list) or any(
            not isinstance(value, str) for value in accepted
        ):
            raise ValueError("accepted_event_ids state must be a string array")
        self.state["accepted_event_ids"] = accepted[-MAX_ACCEPTED_EVENT_IDS:]

        pairing_generation = _parse_nonnegative_int(
            self.state.get("pairing_generation")
        )
        if pairing_generation is None:
            pairing_generation = 0
        if (
            pairing_generation == 0
            and _parse_id(self.state.get("chat_id")) is not None
            and _parse_id(self.state.get("user_id")) is not None
        ):
            pairing_generation = 1
        self.state["pairing_generation"] = pairing_generation

        disclosure_revision = _parse_nonnegative_int(
            self.state.get("disclosure_revision")
        )
        self.state["disclosure_revision"] = (
            0 if disclosure_revision is None else disclosure_revision
        )

        previous = load_cached_snapshot(self.state_file)
        machine_id = self.state.get("machine_id")
        if not isinstance(machine_id, str) or not machine_id:
            machine_id = previous.machine.id if previous is not None else uuid.uuid4().hex
            self.state["machine_id"] = machine_id
        self.machine = Machine(id=machine_id, display_name="Local machine")

        self.compatibility = load_compatibility_cache(self.state_file)
        self.legacy_consent = (
            config_legacy_consent(self.config, self.state)
            if self.config.schema == 2
            else load_legacy_consent(self.state_file)
        )
        self._snapshot = previous
        self._adapters = {
            item.instance_id: item for item in (() if previous is None else previous.adapters)
        }
        self._health = {
            item.source_id: item for item in (() if previous is None else previous.source_health)
        }
        self._sessions = {item.id: item for item in (() if previous is None else previous.sessions)}
        self._checks = {item.id: item for item in (() if previous is None else previous.checks)}
        self._blockers = {item.id: item for item in (() if previous is None else previous.blockers)}
        self._events = {item.id: item for item in (() if previous is None else previous.events)}
        self._errors_by_source: dict[str | None, tuple[CollectionError, ...]] = {}
        if previous is not None:
            for error in previous.errors:
                key = error.source_id
                self._errors_by_source[key] = self._errors_by_source.get(key, ()) + (error,)
        self._warnings_by_source: dict[str, tuple[ModelWarning, ...]] = {}
        self._sync_notification_health(self._utcnow())

        self._schedule = self._build_schedule()
        self._schedule_cursor = 0
        self._transport_retry_at = 0.0

    def _now(self) -> float:
        return float(self._clock())

    def _mono(self) -> float:
        return float(self._monotonic())

    def save(self) -> None:
        write_private_json(self.state_file, self.state)

    def _build_schedule(self) -> list[_ScheduledObservation]:
        schedule: list[_ScheduledObservation] = []
        projects_by_id = {
            project.project_id: project
            for project in self.config.projects
        }
        for project in self.config.projects:
            source = build_legacy_source(
                project,
                self.config.command_timeout_seconds,
            )
            if project.status_command:
                schedule.append(
                    _ScheduledObservation(
                        key=f"{source.source_id}:status",
                        kind="legacy",
                        project=project,
                        source_id=source.source_id,
                        view="status",
                        interval_seconds=float(source.interval_seconds),
                    )
                )
            if project.agents_command:
                schedule.append(
                    _ScheduledObservation(
                        key=f"{source.source_id}:agents",
                        kind="legacy",
                        project=project,
                        source_id=source.source_id,
                        view="agents",
                        interval_seconds=float(source.interval_seconds),
                    )
                )
            if project.journal is not None:
                source_id = _journal_source_id(project.project_id)
                schedule.append(
                    _ScheduledObservation(
                        key=source_id,
                        kind="journal",
                        project=project,
                        source_id=source_id,
                        interval_seconds=JOURNAL_INTERVAL_SECONDS,
                    )
                )

        for source in self.config.sources:
            if source.adapter not in {
                "structured-file",
                "opencode-http",
                "codex-exec-jsonl",
            }:
                continue
            project = (
                None
                if source.project_id is None
                else projects_by_id[source.project_id]
            )
            if source.adapter == "opencode-http":
                kind = "opencode-http"
            elif source.adapter == "codex-exec-jsonl":
                kind = "codex-exec-jsonl"
            elif source.format == "snapshot-v1":
                kind = "structured-snapshot"
            elif source.format == "events-v1":
                kind = "structured-events"
            else:  # Config validation owns the closed format allowlist.
                continue
            schedule.append(
                _ScheduledObservation(
                    key=source.source_id,
                    kind=kind,
                    project=project,
                    source_id=source.source_id,
                    interval_seconds=float(source.interval_seconds),
                    source=source,
                )
            )
        return schedule

    def _project_models(self) -> tuple[Project, ...]:
        adapters_by_project: dict[str, list[str]] = {}
        for source in self.config.sources:
            if source.project_id is None:
                continue
            if source.adapter == "structured-file":
                adapter_id = f"structured-file:{source.source_id}"
            elif source.adapter == "opencode-http":
                continue
            elif source.adapter == "codex-exec-jsonl":
                adapter_id = f"{CODEX_ADAPTER_NAME}:{source.source_id}"
            else:
                continue
            adapters_by_project.setdefault(
                source.project_id,
                [],
            ).append(adapter_id)

        for session in self._sessions.values():
            if (
                session.project_id is not None
                and session.adapter_instance_id.startswith(f"{OPENCODE_ADAPTER_NAME}:")
            ):
                adapters_by_project.setdefault(session.project_id, []).append(
                    session.adapter_instance_id
                )

        projects: list[Project] = []
        for project in self.config.projects:
            adapters: list[str] = []
            if project.status_command or project.agents_command:
                adapters.append(legacy_source_id(project.project_id))
            if project.journal is not None:
                adapters.append(
                    f"journal:{_journal_source_id(project.project_id)}"
                )
            adapters.extend(
                sorted(set(adapters_by_project.get(project.project_id, [])))
            )
            worktrees = tuple(
                repository
                for root in project.roots
                if (repository := observe_repository(root)) is not None
            )
            projects.append(
                Project(
                    id=project.project_id,
                    label=project.name,
                    roots=project.roots,
                    worktrees=worktrees,
                    adapter_instance_ids=tuple(adapters),
                )
            )

        unassigned_sessions = tuple(
            session
            for session in self._sessions.values()
            if session.project_id == self._unassigned_project_id
        )
        if unassigned_sessions:
            projects.append(
                Project(
                    id=self._unassigned_project_id,
                    label=_UNASSIGNED_PROJECT_LABEL,
                    adapter_instance_ids=tuple(
                        sorted(
                            {
                                session.adapter_instance_id
                                for session in unassigned_sessions
                            }
                        )
                    ),
                )
            )
        return tuple(projects)

    def _load_journal_runtime(
        self, item: _ScheduledObservation
    ) -> tuple[JournalCursor, JournalFeedState]:
        feeds = self.state.get("normalized_journals")
        if not isinstance(feeds, dict):
            raise ValueError("normalized_journals state must be an object")
        raw = feeds.get(item.source_id)
        if raw is None:
            if item.kind == "structured-events":
                return JournalCursor(), empty_feed_state()
            assert item.project is not None
            assert item.project.journal is not None
            return baseline_feed_cursor(
                item.project.journal
            ), empty_feed_state()
        if not isinstance(raw, dict):
            raise ValueError("normalized journal state must be an object")
        cursor = JournalCursor.from_dict(raw.get("cursor", {}))
        feed = JournalFeedState.from_dict(raw.get("feed", {}))
        return cursor, feed

    def _load_snapshot_runtime(
        self,
        source_id: str,
    ) -> SnapshotFeedState:
        feeds = self.state.get("structured_snapshots")
        if not isinstance(feeds, dict):
            raise ValueError("structured_snapshots state must be an object")
        raw = feeds.get(source_id)
        if raw is None:
            return SnapshotFeedState()
        return SnapshotFeedState.from_dict(raw)

    def _store_snapshot_runtime(
        self,
        source_id: str,
        feed: SnapshotFeedState,
    ) -> None:
        feeds = self.state.setdefault("structured_snapshots", {})
        if not isinstance(feeds, dict):
            raise ValueError("structured_snapshots state must be an object")
        feeds[source_id] = feed.to_dict()

    def _store_journal_runtime(
        self,
        source_id: str,
        cursor: JournalCursor,
        feed: JournalFeedState,
    ) -> None:
        feeds = self.state.setdefault("normalized_journals", {})
        if not isinstance(feeds, dict):
            raise ValueError("normalized_journals state must be an object")
        feeds[source_id] = {"cursor": cursor.to_dict(), "feed": feed.to_dict()}

    def _record_legacy(self, item: _ScheduledObservation) -> None:
        assert item.project is not None
        source: LegacySource = build_legacy_source(
            item.project, self.config.command_timeout_seconds
        )
        assert item.view is not None
        batch = observe_legacy(source, item.view, now=self._utcnow())
        self._adapters[batch.source_id] = AdapterInfo(
            name=batch.adapter_name,
            instance_id=batch.source_id,
            version=batch.adapter_version,
            capabilities=SNAPSHOT_CAPABILITIES,
        )
        self._health[batch.source_id] = batch.health
        self._errors_by_source[batch.source_id] = () if batch.error is None else (batch.error,)
        self.compatibility.update(
            batch,
            now=self._now(),
            ttl_seconds=3.0 * item.interval_seconds,
        )

    @staticmethod
    def _entity_from_source(entity: object, source_id: str) -> bool:
        evidence = getattr(entity, "evidence", ())
        return any(
            getattr(item, "source_id", None) == source_id
            for item in evidence
        )

    def _apply_current_membership(
        self,
        *,
        source_id: str,
        sessions: tuple[Session, ...],
        checks: tuple[Check, ...],
        blockers: tuple[Blocker, ...],
        events: tuple[Event, ...],
        complete: bool | None,
    ) -> None:
        if complete is True:
            current_session_ids = {item.id for item in sessions}
            current_check_ids = {item.id for item in checks}
            for entity_id, existing in tuple(self._sessions.items()):
                if (
                    self._entity_from_source(existing, source_id)
                    and entity_id not in current_session_ids
                ):
                    self._sessions.pop(entity_id, None)
            for entity_id, existing in tuple(self._checks.items()):
                if (
                    self._entity_from_source(existing, source_id)
                    and entity_id not in current_check_ids
                ):
                    self._checks.pop(entity_id, None)

        session_by_id = {item.id: item for item in sessions}
        journal_membership_events = any(
            event.kind in {"journal.session", "journal.remove_session"}
            for event in events
        )
        if journal_membership_events:
            for event in events:
                if (
                    event.kind == "journal.session"
                    and event.entity_id in session_by_id
                ):
                    session = session_by_id[event.entity_id]
                    self._sessions[session.id] = session
                elif event.kind == "journal.remove_session":
                    native_id = event.payload.get("native_id")
                    if isinstance(native_id, str):
                        for entity_id, existing in tuple(
                            self._sessions.items()
                        ):
                            if (
                                existing.native_id == native_id
                                and self._entity_from_source(
                                    existing,
                                    source_id,
                                )
                            ):
                                self._sessions.pop(entity_id, None)
        else:
            for session in sessions:
                self._sessions[session.id] = session

        for check in checks:
            self._checks[check.id] = check
        for blocker in blockers:
            self._blockers[blocker.id] = blocker
        for event in events:
            self._events[event.id] = event

    def _record_typed_observation(
        self,
        item: _ScheduledObservation,
        *,
        sessions: tuple[Session, ...],
        checks: tuple[Check, ...],
        blockers: tuple[Blocker, ...],
        events: tuple[Event, ...],
        health: SourceHealth | None,
        errors: tuple[CollectionError, ...],
        warnings: tuple[ModelWarning, ...],
        complete: bool | None,
        reset: bool,
        adapter_id: str,
        adapter_name: str,
        adapter_version: str | None,
        capabilities: tuple[str, ...],
        runtime_commit: Callable[[], None],
    ) -> None:
        configured_project_id = (
            None if item.project is None else item.project.project_id
        )
        fallback_project_id = (
            configured_project_id
            if configured_project_id is not None
            else self._unassigned_project_id
            if item.kind == "opencode-http"
            else None
        )
        sessions = tuple(
            (
                replace(session, project_id=fallback_project_id)
                if fallback_project_id is not None and session.project_id is None
                else session
            )
            for session in sessions
        )
        checks = tuple(
            (
                replace(check, project_id=fallback_project_id)
                if fallback_project_id is not None and check.project_id is None
                else check
            )
            for check in checks
        )
        blockers = tuple(
            (
                replace(blocker, project_id=fallback_project_id)
                if fallback_project_id is not None and blocker.project_id is None
                else blocker
            )
            for blocker in blockers
        )

        reduced = reduce_observation(
            self._reducer_state,
            SourceObservation(
                source_id=item.source_id,
                sessions=sessions,
                checks=checks,
                blockers=blockers,
                health=health,
                complete=complete,
                rebaseline=reset,
            ),
        )
        transitions = tuple(
            (
                replace(transition, project_id=fallback_project_id)
                if fallback_project_id is not None and transition.project_id is None
                else transition
            )
            for transition in reduced.transitions
        )

        notification_now = self._utcnow()
        notification_state = prune_notification_state(
            self._notification_state,
            notification_now,
        )
        authorization = self._notification_authorization()
        pairing_generation = authorization.pairing_generation
        if authorization.active and pairing_generation > 0:
            grouped: dict[str, list[str]] = {}
            for event in events:
                if event.entity_id is not None:
                    grouped.setdefault(event.entity_id, []).append(event.id)
            event_map = {
                entity_id: tuple(event_ids)
                for entity_id, event_ids in grouped.items()
            }
            authorized_transitions = tuple(
                transition
                for transition in transitions
                if transition.project_id is None
                or transition.project_id in authorization.allowed_projects
            )
            enqueue = enqueue_transitions(
                notification_state,
                authorized_transitions,
                destination_id=TELEGRAM_DESTINATION_ID,
                pairing_generation=pairing_generation,
                disclosure_revision=authorization.disclosure_revision,
                created_at=notification_now,
                event_ids_by_entity=event_map,
                allowed_fields=authorization.allowed_fields,
            )
            notification_state = enqueue.state

        accepted = self.state.get("accepted_event_ids", [])
        assert isinstance(accepted, list)
        accepted_ids = list(
            dict.fromkeys(
                [*accepted, *(event.id for event in events)]
            )
        )[-MAX_ACCEPTED_EVENT_IDS:]

        runtime_commit()
        self._reducer_state = reduced.state
        self._notification_state = notification_state
        self.state["semantic_reducer"] = self._reducer_state.to_dict()
        self.state["notifications"] = self._notification_state.to_dict()
        self.state["accepted_event_ids"] = accepted_ids

        self._adapters[adapter_id] = AdapterInfo(
            name=adapter_name,
            instance_id=adapter_id,
            version=adapter_version,
            capabilities=capabilities,
        )
        if health is not None:
            self._health[item.source_id] = health
        self._errors_by_source[item.source_id] = errors
        self._warnings_by_source[item.source_id] = (
            *warnings,
            *reduced.warnings,
        )
        self._sync_notification_health(notification_now)
        self._apply_current_membership(
            source_id=item.source_id,
            sessions=sessions,
            checks=checks,
            blockers=blockers,
            events=events,
            complete=complete,
        )

    def _record_journal(self, item: _ScheduledObservation) -> None:
        assert item.project is not None
        assert item.project.journal is not None
        cursor, feed = self._load_journal_runtime(item)
        result = observe_journal(
            item.project.journal,
            cursor,
            feed,
            item.source_id,
        )
        self._record_typed_observation(
            item,
            sessions=result.sessions,
            checks=result.checks,
            blockers=result.blockers,
            events=result.events,
            health=result.health,
            errors=result.errors,
            warnings=result.warnings,
            complete=None,
            reset=result.reset,
            adapter_id=f"journal:{item.source_id}",
            adapter_name="journal",
            adapter_version=JOURNAL_FIELD_VERSION,
            capabilities=(
                "sessions",
                "checks",
                "blockers",
                "events",
                "source-health",
            ),
            runtime_commit=lambda: self._store_journal_runtime(
                item.source_id,
                result.cursor,
                result.feed_state,
            ),
        )

    def _record_structured_events(
        self,
        item: _ScheduledObservation,
    ) -> None:
        assert item.source is not None
        assert item.source.path is not None
        cursor, feed = self._load_journal_runtime(item)
        result = observe_journal(
            item.source.path,
            cursor,
            feed,
            item.source_id,
            adapter_instance_id=f"structured-file:{item.source_id}",
            source_kind="structured-file",
            identity_scope=self.machine.id,
        )
        self._record_typed_observation(
            item,
            sessions=result.sessions,
            checks=result.checks,
            blockers=result.blockers,
            events=result.events,
            health=result.health,
            errors=result.errors,
            warnings=result.warnings,
            complete=None,
            reset=result.reset,
            adapter_id=f"structured-file:{item.source_id}",
            adapter_name="structured-file",
            adapter_version="events-v1",
            capabilities=(
                "sessions",
                "checks",
                "blockers",
                "events",
                "source-health",
            ),
            runtime_commit=lambda: self._store_journal_runtime(
                item.source_id,
                result.cursor,
                result.feed_state,
            ),
        )

    def _record_structured_snapshot(
        self,
        item: _ScheduledObservation,
    ) -> None:
        assert item.source is not None
        assert item.source.path is not None
        feed = self._load_snapshot_runtime(item.source_id)
        result: StructuredSnapshotResult = observe_snapshot(
            item.source.path,
            feed,
            item.source_id,
            identity_scope=self.machine.id,
        )
        self._record_typed_observation(
            item,
            sessions=result.sessions,
            checks=result.checks,
            blockers=result.blockers,
            events=(),
            health=result.health,
            errors=result.errors,
            warnings=result.warnings,
            complete=result.complete,
            reset=result.reset,
            adapter_id=f"structured-file:{item.source_id}",
            adapter_name="structured-file",
            adapter_version="snapshot-v1",
            capabilities=(
                "sessions",
                "checks",
                "blockers",
                "source-health",
            ),
            runtime_commit=lambda: self._store_snapshot_runtime(
                item.source_id,
                result.feed_state,
            ),
        )

    def _record_codex_capture(self, item: _ScheduledObservation) -> None:
        assert item.source is not None
        assert item.source.path is not None
        assert item.source.source_version is not None
        result = observe_codex_capture(
            source_id=item.source_id,
            path=item.source.path,
            source_version=item.source.source_version,
            now=self._utcnow(),
        )
        self._record_typed_observation(
            item,
            sessions=result.sessions,
            checks=(),
            blockers=(),
            events=(),
            health=result.health,
            errors=result.errors,
            warnings=(),
            complete=result.complete,
            reset=False,
            adapter_id=f"{CODEX_ADAPTER_NAME}:{item.source_id}",
            adapter_name=CODEX_ADAPTER_NAME,
            adapter_version=result.version,
            capabilities=CODEX_CAPABILITIES,
            runtime_commit=lambda: None,
        )

    def _record_opencode(self, item: _ScheduledObservation) -> None:
        assert item.source is not None
        assert item.source.base_url is not None
        observed_at = self._utcnow()
        result = observe_opencode(
            source_id=item.source_id,
            base_url=item.source.base_url,
            password_file=item.source.password_file,
            timeout_seconds=item.source.request_timeout_seconds,
            now=observed_at,
            project_roots=tuple(
                (project.project_id, root)
                for project in self.config.projects
                for root in project.roots
            ),
        )
        blockers = list(result.blockers)
        if result.interventions_complete:
            current_ids = {blocker.id for blocker in result.blockers}
            prefix = f"{OPENCODE_ADAPTER_NAME}:{item.source_id}/"
            reasons = {"opencode_pending_permission", "opencode_pending_form"}
            blockers.extend(
                replace(
                    existing,
                    observed_at=observed_at,
                    resolved_at=observed_at,
                )
                for existing in self._blockers.values()
                if existing.resolved_at is None
                and existing.id.startswith(prefix)
                and existing.reason in reasons
                and existing.id not in current_ids
            )
        self._record_typed_observation(
            replace(item, project=None),
            sessions=result.sessions,
            checks=(),
            blockers=tuple(blockers),
            events=result.events,
            health=result.health,
            errors=result.errors,
            warnings=(),
            complete=result.complete,
            reset=False,
            adapter_id=f"{OPENCODE_ADAPTER_NAME}:{item.source_id}",
            adapter_name=OPENCODE_ADAPTER_NAME,
            adapter_version=result.version,
            capabilities=OPENCODE_CAPABILITIES,
            runtime_commit=lambda: None,
        )

    def _record_collection_failure(self, item: _ScheduledObservation) -> None:
        moment = self._utcnow()
        self._health[item.source_id] = SourceHealth(
            source_id=item.source_id,
            status=SourceStatus.ERROR,
            detail="collection failed",
            observed_at=moment,
        )
        self._errors_by_source[item.source_id] = (
            CollectionError(
                code="collection_failed",
                message="source collection failed",
                source_id=item.source_id,
            ),
        )

    @staticmethod
    def _newest(items: list[Any], limit: int) -> tuple[list[Any], int]:
        floor = datetime.min.replace(tzinfo=UTC)
        ordered = sorted(
            items,
            key=lambda item: (getattr(item, "observed_at", floor), item.id),
            reverse=True,
        )
        return ordered[:limit], max(0, len(ordered) - limit)

    def _build_snapshot(self) -> Snapshot:
        sessions, omitted_sessions = self._newest(list(self._sessions.values()), MAX_SESSIONS)
        events, omitted_events = self._newest(list(self._events.values()), MAX_EVENTS)
        checks, _ = self._newest(list(self._checks.values()), MAX_OTHER_ENTITIES)
        blockers, _ = self._newest(list(self._blockers.values()), MAX_OTHER_ENTITIES)
        errors = [
            error
            for key in sorted(self._errors_by_source, key=lambda value: value or "")
            for error in self._errors_by_source[key]
        ]
        warnings = [
            warning
            for key in sorted(self._warnings_by_source)
            for warning in self._warnings_by_source[key]
        ]
        return Snapshot(
            machine=self.machine,
            generated_at=self._utcnow(),
            projects=self._project_models(),
            adapters=tuple(sorted(self._adapters.values(), key=lambda item: item.instance_id)),
            sessions=tuple(sessions),
            blockers=tuple(blockers),
            checks=tuple(checks),
            events=tuple(events),
            source_health=tuple(sorted(self._health.values(), key=lambda item: item.source_id)),
            errors=tuple(errors),
            warnings=tuple(warnings),
            omitted_sessions=omitted_sessions,
            omitted_events=omitted_events,
        )

    def _commit_observation(self) -> None:
        snapshot = self._build_snapshot()
        self.save()
        write_private_json(snapshot_path_for_state(self.state_file), snapshot_to_dict(snapshot))
        write_private_json(
            compatibility_path_for_state(self.state_file),
            self.compatibility.to_dict(),
        )
        self._snapshot = snapshot

    @property
    def current_snapshot(self) -> Snapshot | None:
        return self._snapshot

    def seconds_until_observation(self) -> float | None:
        if not self._schedule:
            return None
        now = self._mono()
        return min(max(0.0, item.next_due - now) for item in self._schedule)

    def collect_due(self) -> bool:
        """Collect at most one due source, rotating fairly between sources."""
        count = len(self._schedule)
        if count == 0:
            if self._snapshot is None:
                self._commit_observation()
            return False
        now = self._mono()
        for offset in range(count):
            index = (self._schedule_cursor + offset) % count
            item = self._schedule[index]
            if item.next_due > now:
                continue
            self._schedule_cursor = (index + 1) % count
            try:
                if item.kind == "legacy":
                    self._record_legacy(item)
                elif item.kind == "journal":
                    self._record_journal(item)
                elif item.kind == "structured-events":
                    self._record_structured_events(item)
                elif item.kind == "structured-snapshot":
                    self._record_structured_snapshot(item)
                elif item.kind == "opencode-http":
                    self._record_opencode(item)
                elif item.kind == "codex-exec-jsonl":
                    self._record_codex_capture(item)
                else:
                    raise ValueError("unknown observation kind")
            except Exception:
                self._record_collection_failure(item)
            item.next_due = self._mono() + item.interval_seconds
            self._commit_observation()
            return True
        return False

    @property
    def paired_chat_id(self) -> int | None:
        return _parse_id(self.state.get("chat_id"))

    @property
    def paired_user_id(self) -> int | None:
        return _parse_id(self.state.get("user_id"))

    @property
    def pairing_generation(self) -> int:
        value = _parse_nonnegative_int(self.state.get("pairing_generation"))
        return 0 if value is None else value

    @property
    def disclosure_revision(self) -> int:
        value = _parse_nonnegative_int(self.state.get("disclosure_revision"))
        return 0 if value is None else value

    def _remote_project_ids(self) -> frozenset[str]:
        if self.config.schema == 1:
            return frozenset(
                project.project_id for project in self.config.projects
            )
        if not telegram_transport_enabled(self.config):
            return frozenset()
        transport = telegram_transport(self.config)
        if transport is None:
            return frozenset()
        return frozenset(transport.projects)

    def _notification_authorization(self) -> DeliveryAuthorization:
        raw_fields = self.state.get("notification_allowed_fields")
        if raw_fields is None:
            allowed_fields = SAFE_NOTIFICATION_FIELDS
        elif isinstance(raw_fields, list) and all(
            isinstance(value, str) for value in raw_fields
        ):
            allowed_fields = frozenset(raw_fields) & SAFE_NOTIFICATION_FIELDS
        else:
            allowed_fields = frozenset()
        return DeliveryAuthorization(
            destination_id=TELEGRAM_DESTINATION_ID,
            pairing_generation=self.pairing_generation,
            disclosure_revision=self.disclosure_revision,
            active=(
                telegram_transport_enabled(self.config)
                and self.paired_chat_id is not None
                and self.paired_user_id is not None
            ),
            allowed_projects=self._remote_project_ids(),
            allowed_fields=frozenset(allowed_fields),
        )

    def _pair_attempts(self) -> int:
        value = self.state.get("pair_attempts", 0)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return 0
        return value

    def _clear_pairing_material(self) -> None:
        self.state.pop("pair_code_sha256", None)
        self.state.pop("pair_created_at", None)
        self.state.pop("pair_expires_at", None)
        self.state.pop("pair_attempts", None)

    def _authorized_identity(
        self,
        chat: object,
        sender: object,
    ) -> bool:
        if not isinstance(chat, dict) or not isinstance(sender, dict):
            return False
        try:
            if chat.get("type") != "private":
                return False
            chat_id = _parse_id(chat.get("id"))
            sender_id = _parse_id(sender.get("id"))
            expected_chat = self.paired_chat_id
            expected_user = self.paired_user_id
            if chat_id is None or sender_id is None:
                return False
            if expected_chat is None or expected_user is None:
                return False
            return chat_id == expected_chat and sender_id == expected_user
        except Exception:
            return False

    def _authorized(self, message: dict[str, Any]) -> bool:
        if not isinstance(message, dict):
            return False
        return self._authorized_identity(message.get("chat"), message.get("from"))

    def _record_rejection(self, chat_id: int, *, expire: bool = False) -> None:
        attempts = self._pair_attempts() + 1
        self.state["pair_attempts"] = attempts
        if attempts >= PAIR_MAX_ATTEMPTS or expire:
            self._clear_pairing_material()
            self.save()
            if not expire and attempts == PAIR_MAX_ATTEMPTS:
                self.client.send_message(chat_id, "Pairing code rejected.")
            elif expire:
                self.client.send_message(chat_id, "Pairing code expired. Run setup again.")
            return
        self.save()
        self.client.send_message(chat_id, "Pairing code rejected.")

    def _handle_pair(self, message: dict[str, Any], text: str) -> None:
        try:
            if not isinstance(message, dict):
                return
            chat = message.get("chat")
            sender = message.get("from")
            if not isinstance(chat, dict) or not isinstance(sender, dict):
                return
            if chat.get("type") != "private":
                return
            chat_id = _parse_id(chat.get("id"))
            sender_id = _parse_id(sender.get("id"))
            if chat_id is None or sender_id is None:
                return
            expected = self.state.get("pair_code_sha256")
            if not isinstance(expected, str) or not expected:
                return
            expires_at = _parse_epoch(self.state.get("pair_expires_at"))
            if expires_at is None or self._now() > expires_at:
                self._record_rejection(chat_id, expire=True)
                return
            if self._pair_attempts() >= PAIR_MAX_ATTEMPTS:
                self._clear_pairing_material()
                self.save()
                return
            parts = text.split(maxsplit=1)
            if len(parts) != 2 or not parts[1].strip():
                self._record_rejection(chat_id)
                return
            supplied = hashlib.sha256(
                normalize_pair_code(parts[1]).encode("utf-8")
            ).hexdigest()
            if not hmac.compare_digest(expected, supplied):
                self._record_rejection(chat_id)
                return
            self.state["chat_id"] = chat_id
            self.state["user_id"] = sender_id
            if self.pairing_generation == 0:
                self.state["pairing_generation"] = 1
            self.state.setdefault("disclosure_revision", 0)
            username = sender.get("username")
            self.state["telegram_username"] = username if isinstance(username, str) else None
            self._clear_pairing_material()
            positions: dict[str, int] = {}
            for project in self.config.projects:
                if project.journal and project.journal.is_file():
                    positions[project.project_id] = project.journal.stat().st_size
            self.state["journal_positions"] = positions
            self.save()
            self.client.send_message(chat_id, "✅ byte-bot paired. Try /status or /help.")
        except Exception:
            return

    def _resolve_remote_project_id(self, selector: str | None) -> str | None:
        if selector is None:
            return None
        project = select_project(self.config, selector)
        if project is None or project.project_id not in self._remote_project_ids():
            return None
        return project.project_id

    def _render_cached_semantic(
        self,
        verb: CachedQueryVerb,
        selector: str | None,
    ) -> str:
        project_id: str | None = None
        if selector is not None:
            project_id = self._resolve_remote_project_id(selector)
            if project_id is None:
                return clip_utf16(
                    f"Unknown project: {selector}\nUse /projects to list configured projects."
                )
        allowed = self._remote_project_ids()
        configured_ids = tuple(
            project.project_id
            for project in self.config.projects
            if project.project_id in allowed
        )
        return route_cached_query(
            self._snapshot,
            verb=verb,
            configured_project_ids=configured_ids,
            project_id=project_id,
            now=self._utcnow(),
        ).text

    def _render_remote_projects(self) -> str:
        allowed = self._remote_project_ids()
        return render_projects(
            replace(
                self.config,
                projects=tuple(
                    project
                    for project in self.config.projects
                    if project.project_id in allowed
                ),
            )
        )

    def _render_navigation_action(self, action: str) -> str | None:
        if action in {"status", "refresh"}:
            return self._render_cached_semantic(CachedQueryVerb.STATUS, None)
        if action == "agents":
            return self._render_cached_semantic(CachedQueryVerb.AGENTS, None)
        if action == "blockers":
            return self._render_cached_semantic(CachedQueryVerb.BLOCKERS, None)
        if action == "checks":
            return self._render_cached_semantic(CachedQueryVerb.CHECKS, None)
        if action == "events":
            return self._render_cached_semantic(CachedQueryVerb.EVENTS, None)
        if action == "projects":
            return self._render_remote_projects()
        return None

    def _send_navigation_response(self, chat_id: int, text: str) -> None:
        assert self.client is not None
        sender = getattr(self.client, "send_navigation_message", None)
        if callable(sender):
            sender(chat_id, clip_utf16(text))
            return
        self.client.send_message(chat_id, clip_utf16(text))

    def _current_legacy_consent(self) -> LegacyConsent | None:
        consent = self.legacy_consent
        if consent is None:
            return None
        if not consent.authorized_for(
            destination_id=TELEGRAM_DESTINATION_ID,
            pairing_generation=self.pairing_generation,
        ):
            return None
        if consent.revision != self.disclosure_revision:
            return None
        return consent

    def _render_legacy_cached(
        self,
        view: str,
        selector: str | None,
    ) -> str:
        if selector is None:
            return (
                "Legacy compatibility queries require an explicit configured project."
            )
        project = select_project(self.config, selector)
        if project is None or project.project_id not in self._remote_project_ids():
            return clip_utf16(
                f"Unknown project: {selector}\nUse /projects to list configured projects."
            )

        if view == "journal":
            source_id = _journal_source_id(project.project_id)
        else:
            source_id = legacy_source_id(project.project_id)

        consent = self._current_legacy_consent()
        if consent is None or not consent.allows(source_id, view):
            return (
                "Legacy external view is disabled. "
                "Enable the specific source locally with setup confirmation."
            )

        text = self.compatibility.get_local(
            source_id,
            view,
            now=self._now(),
        )
        if text is None:
            return "Legacy cached view unavailable or expired. No source fallback was attempted."
        return clip_utf16(f"{project.name} · legacy {view}\n{text}")

    def handle_callback_query(self, callback: dict[str, Any]) -> None:
        try:
            if self.client is None or not telegram_transport_enabled(self.config):
                return
            if not isinstance(callback, dict):
                return
            message = callback.get("message")
            sender = callback.get("from")
            if not isinstance(message, dict):
                return
            if not self._authorized_identity(message.get("chat"), sender):
                return
            query_id = callback.get("id")
            action = parse_navigation_callback(callback.get("data"))
            if action is None:
                self.client.answer_callback_query(
                    query_id,
                    text="Unsupported Byte navigation.",
                )
                return
            self.client.answer_callback_query(query_id)
            response = self._render_navigation_action(action)
            if response is None:
                return
            chat_id = self.paired_chat_id
            assert chat_id is not None
            self._send_navigation_response(chat_id, response)
        except Exception:
            return

    def handle_message(self, message: dict[str, Any]) -> None:
        try:
            if self.client is None or not telegram_transport_enabled(self.config):
                return
            if not isinstance(message, dict):
                return
            text = str(message.get("text", "")).strip()
            if not text.startswith("/"):
                return
            command_token, *rest = text.split(maxsplit=1)
            command = command_token.split("@", 1)[0].lower()
            if self.paired_chat_id is None:
                if command == "/pair":
                    self._handle_pair(message, text)
                return
            if command == "/pair":
                return
            if not self._authorized(message):
                return
            selector = rest[0].strip() if rest else None
            chat_id = self.paired_chat_id
            assert chat_id is not None
            if command in {"/start", "/help"}:
                response = (
                    "🐾 byte-bot\n"
                    "Your read-only window into agent work on this machine.\n\n"
                    "/status [project] — what is happening now\n"
                    "/agents [project] — active agent sessions\n"
                    "/blockers [project] — what needs you\n"
                    "/checks [project] — cached checks\n"
                    "/events [project] — recent safe events\n"
                    "/projects — configured projects\n"
                    "/help — this message\n\n"
                    "Telegram reads cached status only; it cannot run agents or shell commands."
                )
            elif command == "/status":
                response = self._render_cached_semantic(
                    CachedQueryVerb.STATUS, selector
                )
            elif command == "/projects":
                response = self._render_remote_projects()
            elif command == "/agents":
                response = self._render_cached_semantic(
                    CachedQueryVerb.AGENTS, selector
                )
            elif command == "/checks":
                response = self._render_cached_semantic(
                    CachedQueryVerb.CHECKS, selector
                )
            elif command == "/blockers":
                response = self._render_cached_semantic(
                    CachedQueryVerb.BLOCKERS, selector
                )
            elif command in {"/events", "/log"}:
                response = self._render_cached_semantic(
                    CachedQueryVerb.EVENTS, selector
                )
            elif command == "/legacy_status":
                response = self._render_legacy_cached("status", selector)
            elif command == "/legacy_agents":
                response = self._render_legacy_cached("agents", selector)
            elif command == "/legacy_log":
                response = self._render_legacy_cached("journal", selector)
            else:
                response = "Unknown command. Use /help."
            self._send_navigation_response(chat_id, response)
        except Exception:
            return

    def handle_updates(self, updates: list[dict[str, Any]]) -> None:
        changed = False
        current_offset = self.state.get("telegram_offset", 0)
        if isinstance(current_offset, bool) or not isinstance(current_offset, int):
            current_offset = 0
        if current_offset < 0:
            current_offset = 0

        for update in updates:
            try:
                if not isinstance(update, dict):
                    continue
                raw_update_id = update.get("update_id", -1)
                if (
                    isinstance(raw_update_id, bool)
                    or not isinstance(raw_update_id, int)
                    or raw_update_id < 0
                ):
                    continue
                update_id = raw_update_id
                if update_id < current_offset:
                    continue
                current_offset = update_id + 1
                self.state["telegram_offset"] = current_offset
                changed = True

                callback = update.get("callback_query")
                if isinstance(callback, dict):
                    self.handle_callback_query(callback)
                    continue
                message = update.get("message")
                if isinstance(message, dict):
                    self.handle_message(message)
            except Exception:
                continue
        if changed:
            self.save()

    def _project_label_for_notification(self, project_id: str | None) -> str | None:
        if project_id is None:
            return None
        for project in self.config.projects:
            if project.project_id == project_id:
                return project.name
        return None

    def _sync_notification_health(self, now: datetime) -> None:
        errors: list[CollectionError] = []
        details: list[str] = []
        if self._notification_state.loss_count:
            details.append(
                f"{self._notification_state.loss_count} notification item(s) lost"
            )
            errors.append(
                CollectionError(
                    code="notification_outbox_overflow",
                    message="notification outbox overflow; one or more items omitted",
                    source_id=NOTIFICATION_HEALTH_SOURCE_ID,
                )
            )
        if self._notification_state.failures:
            details.append(
                f"{len(self._notification_state.failures)} delivery failure summary item(s)"
            )
            errors.append(
                CollectionError(
                    code="notification_delivery_failed",
                    message="notification delivery failure recorded",
                    source_id=NOTIFICATION_HEALTH_SOURCE_ID,
                )
            )
        if errors:
            self._health[NOTIFICATION_HEALTH_SOURCE_ID] = SourceHealth(
                source_id=NOTIFICATION_HEALTH_SOURCE_ID,
                status=SourceStatus.DEGRADED,
                detail="; ".join(details),
                observed_at=now,
            )
            self._errors_by_source[NOTIFICATION_HEALTH_SOURCE_ID] = tuple(errors)
            return
        self._health.pop(NOTIFICATION_HEALTH_SOURCE_ID, None)
        self._errors_by_source.pop(NOTIFICATION_HEALTH_SOURCE_ID, None)

    def _persist_notification_state(self) -> None:
        self._sync_notification_health(self._utcnow())
        self.state["notifications"] = self._notification_state.to_dict()
        self.save()

    def _maintain_notification_state(self) -> None:
        maintained = prune_notification_state(
            self._notification_state,
            self._utcnow(),
        )
        if maintained != self._notification_state:
            self._notification_state = maintained
            self._persist_notification_state()

    def _commit_notification_ack(self, item: NotificationItem) -> None:
        self._notification_state = acknowledge_notification(
            self._notification_state,
            item,
            acknowledged_at=self._utcnow(),
        )
        self._persist_notification_state()

    def deliver_pending_notification(self) -> bool:
        """Process at most one durable outbox item.

        Reauthorization and any payload narrowing happen before the send. Success
        is acknowledged only after the Telegram send returns. An uncertain result is
        persisted as uncertain and remains retryable with the same event id.
        """
        if self.client is None:
            return False
        now = self._utcnow()
        maintained = prune_notification_state(self._notification_state, now)
        if maintained != self._notification_state:
            self._notification_state = maintained
            self._persist_notification_state()
        item = next_due_notification(self._notification_state, now)
        if item is None:
            return False

        authorization = self._notification_authorization()
        reauthorized = reauthorize_notification(item, authorization)
        if reauthorized.action is ReauthorizationAction.SUPPRESS:
            self._notification_state = suppress_notification(
                self._notification_state,
                item.id,
            )
            self._persist_notification_state()
            return True

        projected = reauthorized.item
        assert projected is not None
        if projected != item:
            self._notification_state = replace_notification(
                self._notification_state,
                projected,
            )
            self._persist_notification_state()
            item = projected

        chat_id = self.paired_chat_id
        if chat_id is None:
            self._notification_state = suppress_notification(
                self._notification_state,
                item.id,
            )
            self._persist_notification_state()
            return True

        message = render_notification(
            item,
            self._project_label_for_notification(item.project_id),
        )
        try:
            self._send_navigation_response(chat_id, clip(message))
        except TelegramPermanentError as exc:
            attempted_at = self._utcnow()
            self._notification_state = fail_notification(
                self._notification_state,
                item,
                failed_at=attempted_at,
                reason=NotificationFailureReason.PERMANENT,
                pause_seconds=PERMANENT_TRANSPORT_PAUSE_SECONDS,
            )
            self._persist_notification_state()
            self._transport_retry_at = (
                self._mono() + PERMANENT_TRANSPORT_PAUSE_SECONDS
            )
            print(f"byte-bot: {exc}", flush=True)
            return True
        except TelegramRateLimitedError as exc:
            attempted_at = self._utcnow()
            self._notification_state = schedule_notification_retry(
                self._notification_state,
                item,
                attempted_at=attempted_at,
                uncertain=False,
                rate_limited=True,
                retry_after=exc.retry_after,
            )
            self._persist_notification_state()
            delay = seconds_until_notification(
                self._notification_state,
                attempted_at,
            )
            self._transport_retry_at = self._mono() + (
                TRANSPORT_BACKOFF_SECONDS if delay is None else max(0.01, delay)
            )
            print(f"byte-bot: {exc}", flush=True)
            return True
        except TelegramError as exc:
            attempted_at = self._utcnow()
            self._notification_state = schedule_notification_retry(
                self._notification_state,
                item,
                attempted_at=attempted_at,
                uncertain=isinstance(exc, TelegramUncertainError),
            )
            self._persist_notification_state()
            delay = seconds_until_notification(
                self._notification_state,
                attempted_at,
            )
            self._transport_retry_at = self._mono() + (
                TRANSPORT_BACKOFF_SECONDS if delay is None else max(0.01, delay)
            )
            print(f"byte-bot: {exc}", flush=True)
            return True

        self._commit_notification_ack(item)
        return True

    def poll_project_notifications(self) -> None:
        """Compatibility wrapper; semantic outbox owns notifications from B17."""
        self.deliver_pending_notification()

    def run_once(self) -> None:
        """Run one scheduler/network turn without letting transport starve collection."""
        if self.collect_due():
            return

        self._maintain_notification_state()
        delay = self.seconds_until_observation()
        if self.client is None:
            self._sleep(min(1.0, delay) if delay is not None else 1.0)
            return

        now = self._mono()
        if now < self._transport_retry_at:
            wait = self._transport_retry_at - now
            if delay is not None:
                wait = min(wait, delay)
            self._sleep(max(0.01, min(1.0, wait)))
            return

        if delay is not None and delay < 1.0:
            self._sleep(max(0.01, delay))
            return

        if self.deliver_pending_notification():
            return

        notification_delay = seconds_until_notification(
            self._notification_state,
            self._utcnow(),
        )
        if notification_delay is not None and notification_delay < 1.0:
            self._sleep(max(0.01, notification_delay))
            return

        deadlines = [
            value
            for value in (delay, notification_delay)
            if value is not None
        ]
        budget = 6.0 if not deadlines else min(6.0, *deadlines)
        request_timeout = max(1, int(math.ceil(budget)))
        poll_timeout = max(
            0,
            min(self.config.poll_timeout_seconds, 5, request_timeout - 1),
        )
        offset = int(self.state.get("telegram_offset", 0))
        try:
            updates = self.client.get_updates(
                offset,
                poll_timeout,
                request_timeout=request_timeout,
            )
            self.handle_updates(updates)
        except TelegramError as exc:
            self._transport_retry_at = self._mono() + TRANSPORT_BACKOFF_SECONDS
            print(f"byte-bot: {exc}", flush=True)

    def run_forever(self) -> None:
        while True:
            try:
                self.run_once()
            except KeyboardInterrupt:
                return
