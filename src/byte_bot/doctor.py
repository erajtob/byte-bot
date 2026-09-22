"""Read-only, sanitized byte-bot diagnostics."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from byte_bot.app import load_cached_snapshot
from byte_bot.config import (
    Config,
    configured_token_path,
    load_config,
    resolve_platform_paths,
    secret_storage_supported,
    telegram_transport_enabled,
)
from byte_bot.model import SourceStatus
from byte_bot.notifications import NotificationState
from byte_bot.storage import (
    LockProbe,
    StateCorruptError,
    StateTooLargeError,
    UnsafePathError,
    load_json,
    probe_state_lock,
    read_private_token,
)
from byte_bot.telegram import TelegramClient, TelegramError


class DiagnosticStatus(StrEnum):
    OK = "OK"
    INFO = "INFO"
    DEGRADED = "DEGRADED"
    ERROR = "ERROR"


@dataclass(frozen=True)
class DiagnosticCheck:
    code: str
    status: DiagnosticStatus
    summary: str
    facts: tuple[tuple[str, object], ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "code": self.code,
            "status": self.status.value,
            "summary": self.summary,
            "facts": {key: value for key, value in self.facts},
        }


@dataclass(frozen=True)
class DoctorReport:
    checks: tuple[DiagnosticCheck, ...]

    @property
    def overall(self) -> DiagnosticStatus:
        statuses = {check.status for check in self.checks}
        if DiagnosticStatus.ERROR in statuses:
            return DiagnosticStatus.ERROR
        if DiagnosticStatus.DEGRADED in statuses:
            return DiagnosticStatus.DEGRADED
        return DiagnosticStatus.OK

    @property
    def has_error(self) -> bool:
        return self.overall is DiagnosticStatus.ERROR

    def to_dict(self) -> dict[str, object]:
        return {
            "schema": 1,
            "overall": self.overall.value,
            "checks": [check.to_dict() for check in self.checks],
        }


def _check(
    code: str,
    status: DiagnosticStatus,
    summary: str,
    **facts: object,
) -> DiagnosticCheck:
    return DiagnosticCheck(
        code=code,
        status=status,
        summary=summary,
        facts=tuple(sorted(facts.items())),
    )


def _config_failure(exc: Exception) -> DiagnosticCheck:
    text = str(exc).casefold()
    if "unsupported config schema" in text:
        return _check(
            "CONFIG_UNSUPPORTED_VERSION",
            DiagnosticStatus.ERROR,
            "Config version is not supported by this byte-bot build.",
            action="Upgrade byte-bot or restore a supported config backup.",
        )
    if isinstance(exc, (PermissionError, UnsafePathError)):
        return _check(
            "CONFIG_UNREADABLE",
            DiagnosticStatus.ERROR,
            "Config cannot be read safely.",
            action="Check owner/permissions or restore the private config path.",
        )
    return _check(
        "CONFIG_INVALID",
        DiagnosticStatus.ERROR,
        "Config is invalid or corrupt.",
        action="Review the config locally; doctor will not rewrite it.",
    )


def _state_failure(exc: Exception) -> DiagnosticCheck:
    if isinstance(exc, StateTooLargeError):
        return _check(
            "STATE_TOO_LARGE",
            DiagnosticStatus.ERROR,
            "Private state exceeds the supported size limit.",
            action="Preserve it and repair locally; doctor will not truncate it.",
        )
    if isinstance(exc, (PermissionError, UnsafePathError)):
        return _check(
            "STATE_UNREADABLE",
            DiagnosticStatus.ERROR,
            "Private state cannot be read safely.",
            action="Check owner/permissions; doctor will not change them.",
        )
    return _check(
        "STATE_INVALID",
        DiagnosticStatus.ERROR,
        "Private state is invalid or corrupt.",
        action="Preserve it and use an explicit local repair flow.",
    )


def _lock_check(state_file: Path) -> DiagnosticCheck:
    try:
        probe = probe_state_lock(state_file)
    except (PermissionError, UnsafePathError):
        return _check(
            "RUNNER_LOCK_UNREADABLE",
            DiagnosticStatus.ERROR,
            "Runner ownership cannot be checked safely.",
            action="Inspect the private state directory locally.",
        )
    if probe is LockProbe.HELD:
        return _check(
            "RUNNER_ACTIVE",
            DiagnosticStatus.OK,
            "A byte-bot writer currently owns the state lock.",
        )
    if probe is LockProbe.UNSUPPORTED:
        return _check(
            "RUNNER_LOCK_UNSUPPORTED",
            DiagnosticStatus.DEGRADED,
            "This platform cannot verify runner ownership safely.",
        )
    return _check(
        "RUNNER_STOPPED",
        DiagnosticStatus.INFO,
        "No active byte-bot writer owns the state lock.",
    )


def _notification_checks(
    raw_state: dict[str, Any],
    *,
    now: datetime,
) -> tuple[DiagnosticCheck, ...]:
    try:
        notifications = NotificationState.from_dict(raw_state.get("notifications"))
    except ValueError:
        return (
            _check(
                "NOTIFICATIONS_INVALID",
                DiagnosticStatus.ERROR,
                "Notification state is invalid.",
                action="Preserve state and use an explicit local repair flow.",
            ),
        )

    checks: list[DiagnosticCheck] = []
    if notifications.loss_count or notifications.failures:
        checks.append(
            _check(
                "NOTIFICATIONS_DEGRADED",
                DiagnosticStatus.DEGRADED,
                "Some notification delivery history needs attention.",
                lost=notifications.loss_count,
                failures=len(notifications.failures),
                pending=len(notifications.items),
                action="Keep local monitoring running; inspect Telegram/network health.",
            )
        )
    elif notifications.items:
        checks.append(
            _check(
                "NOTIFICATIONS_PENDING",
                DiagnosticStatus.INFO,
                "Notifications are waiting for delivery.",
                pending=len(notifications.items),
            )
        )
    else:
        checks.append(
            _check(
                "NOTIFICATIONS_OK",
                DiagnosticStatus.OK,
                "No notification delivery failures are retained.",
                pending=0,
            )
        )

    if notifications.next_send_at is not None and notifications.next_send_at > now:
        seconds = max(
            0,
            int((notifications.next_send_at - now).total_seconds()),
        )
        checks.append(
            _check(
                "NOTIFICATION_BACKOFF",
                DiagnosticStatus.DEGRADED,
                "Telegram delivery is currently delayed by the persisted send gate.",
                retry_in_seconds=seconds,
                action="Wait for the retry window or check Telegram with doctor --network.",
            )
        )
    return tuple(checks)


def _snapshot_checks(
    state_file: Path,
    config: Config,
    *,
    now: datetime,
) -> tuple[DiagnosticCheck, ...]:
    try:
        snapshot = load_cached_snapshot(state_file)
    except (ValueError, PermissionError, UnsafePathError, StateCorruptError):
        return (
            _check(
                "SNAPSHOT_INVALID",
                DiagnosticStatus.ERROR,
                "Cached snapshot is invalid or unreadable.",
                action="Keep the file for diagnosis and restart collection after repair.",
            ),
        )
    if snapshot is None:
        return (
            _check(
                "SNAPSHOT_NOT_AVAILABLE",
                DiagnosticStatus.INFO,
                "No cached observation snapshot exists yet.",
                action="Run byte-bot run to collect the first snapshot.",
            ),
        )

    checks: list[DiagnosticCheck] = []
    age = (now - snapshot.generated_at).total_seconds()
    stale_after = max(30.0, float(config.collection_seconds) * 3.0)
    if age < -5:
        checks.append(
            _check(
                "SNAPSHOT_CLOCK_SKEW",
                DiagnosticStatus.DEGRADED,
                "Cached snapshot timestamp is ahead of the local clock.",
            )
        )
    elif age > stale_after:
        checks.append(
            _check(
                "SNAPSHOT_STALE",
                DiagnosticStatus.DEGRADED,
                "Cached snapshot is older than the expected local collection window.",
                age_seconds=int(age),
                action="Check whether the runner is active and sources remain readable.",
            )
        )
    else:
        checks.append(
            _check(
                "SNAPSHOT_FRESH",
                DiagnosticStatus.OK,
                "Cached snapshot is recent.",
                age_seconds=max(0, int(age)),
            )
        )

    health_counts = {status.value: 0 for status in SourceStatus}
    for health in snapshot.source_health:
        health_counts[health.status.value] += 1
    source_status = (
        DiagnosticStatus.DEGRADED
        if health_counts[SourceStatus.ERROR.value]
        or health_counts[SourceStatus.DEGRADED.value]
        else DiagnosticStatus.OK
    )
    checks.append(
        _check(
            "SOURCE_HEALTH",
            source_status,
            "Source health is summarized from the cached typed snapshot.",
            ok=health_counts[SourceStatus.OK.value],
            degraded=health_counts[SourceStatus.DEGRADED.value],
            error=health_counts[SourceStatus.ERROR.value],
            unknown=health_counts[SourceStatus.UNKNOWN.value],
        )
    )

    if snapshot.errors:
        checks.append(
            _check(
                "COLLECTION_ERRORS",
                DiagnosticStatus.DEGRADED,
                "Collection reported typed errors.",
                count=len(snapshot.errors),
                action="Use local status/source diagnostics for details.",
            )
        )
    if snapshot.warnings:
        checks.append(
            _check(
                "COLLECTION_WARNINGS",
                DiagnosticStatus.DEGRADED,
                "Collection reported typed warnings.",
                count=len(snapshot.warnings),
                action="Use local status/source diagnostics for details.",
            )
        )
    if snapshot.omitted_sessions or snapshot.omitted_events:
        checks.append(
            _check(
                "SNAPSHOT_LIMITED",
                DiagnosticStatus.DEGRADED,
                "Cached output reached a configured entity limit.",
                omitted_sessions=snapshot.omitted_sessions,
                omitted_events=snapshot.omitted_events,
            )
        )
    return tuple(checks)


def build_doctor_report(
    config_file: Path,
    state_file: Path,
    *,
    network: bool = False,
    now: datetime | None = None,
) -> DoctorReport:
    """Build a sanitized diagnostic report without writing any local file."""

    now = datetime.now(UTC) if now is None else now
    checks: list[DiagnosticCheck] = []

    if not config_file.exists():
        checks.append(
            _check(
                "CONFIG_NOT_CONFIGURED",
                DiagnosticStatus.ERROR,
                "byte-bot has no config yet.",
                action="Run byte-bot setup.",
            )
        )
        checks.append(_lock_check(state_file))
        return DoctorReport(tuple(checks))

    try:
        config = load_config(config_file)
    except Exception as exc:
        checks.append(_config_failure(exc))
        checks.append(_lock_check(state_file))
        return DoctorReport(tuple(checks))

    checks.append(
        _check(
            "CONFIG_OK",
            DiagnosticStatus.OK,
            "Config is valid.",
            schema=config.schema,
            projects=len(config.projects),
            sources=len(config.sources),
            transports=len(config.transports),
        )
    )

    resolved_paths = resolve_platform_paths()
    if (
        config_file == resolved_paths.config_file
        and state_file == resolved_paths.state_file
    ):
        if resolved_paths.migration_available:
            checks.append(
                _check(
                    "PLATFORM_PATH_MIGRATION_AVAILABLE",
                    DiagnosticStatus.INFO,
                    "A legacy macOS XDG install is active and can be migrated explicitly.",
                    action="Run byte-bot setup --migrate-platform-paths to preview it.",
                )
            )
        elif resolved_paths.migration_conflict:
            checks.append(
                _check(
                    "PLATFORM_PATH_CONFLICT",
                    DiagnosticStatus.DEGRADED,
                    "Both legacy XDG and native macOS configs exist.",
                    action=(
                        "Choose the intended config explicitly with BYTE_BOT_CONFIG "
                        "before changing either location."
                    ),
                )
            )

    checks.append(_lock_check(state_file))

    raw_state: dict[str, Any] = {}
    if state_file.exists():
        try:
            raw_state = load_json(state_file)
        except Exception as exc:
            checks.append(_state_failure(exc))
        else:
            schema = raw_state.get("schema", 1)
            if schema != 1:
                checks.append(
                    _check(
                        "STATE_UNSUPPORTED_VERSION",
                        DiagnosticStatus.ERROR,
                        "Private state version is not supported.",
                        action="Upgrade byte-bot or restore a supported state backup.",
                    )
                )
            else:
                checks.append(
                    _check(
                        "STATE_OK",
                        DiagnosticStatus.OK,
                        "Private state is readable.",
                    )
                )
                checks.extend(_notification_checks(raw_state, now=now))
    else:
        checks.append(
            _check(
                "STATE_NOT_STARTED",
                DiagnosticStatus.INFO,
                "No private runtime state exists yet.",
                action="Run byte-bot run when you are ready to collect status.",
            )
        )

    checks.extend(_snapshot_checks(state_file, config, now=now))

    telegram_enabled = telegram_transport_enabled(config)
    if not secret_storage_supported():
        checks.append(
            _check(
                "WINDOWS_SECRET_STORAGE_UNSUPPORTED",
                DiagnosticStatus.DEGRADED,
                "Owner-only secret ACL support is not implemented on Windows.",
                action=(
                    "Use byte-bot in local-only mode; Telegram stays disabled "
                    "until Windows secret ACL support is available."
                ),
            )
        )
        checks.append(
            _check(
                (
                    "TELEGRAM_UNSUPPORTED"
                    if telegram_enabled
                    else "TELEGRAM_DISABLED"
                ),
                (
                    DiagnosticStatus.DEGRADED
                    if telegram_enabled
                    else DiagnosticStatus.OK
                ),
                (
                    "Telegram is configured but unavailable on this platform."
                    if telegram_enabled
                    else "Telegram is disabled; local-only mode is healthy."
                ),
            )
        )
        if network:
            checks.append(
                _check(
                    "NETWORK_SKIPPED",
                    DiagnosticStatus.INFO,
                    "Network check skipped because Telegram secret storage is unavailable.",
                )
            )
        return DoctorReport(tuple(checks))

    token_file = configured_token_path(config, config_file)
    if config.schema == 1 and not token_file.exists():
        telegram_enabled = False

    if not telegram_enabled:
        checks.append(
            _check(
                "TELEGRAM_DISABLED",
                DiagnosticStatus.OK,
                "Telegram is disabled; local-only mode is healthy.",
            )
        )
        if network:
            checks.append(
                _check(
                    "NETWORK_SKIPPED",
                    DiagnosticStatus.INFO,
                    "Network check skipped because Telegram is disabled.",
                )
            )
        return DoctorReport(tuple(checks))

    paired = (
        _strict_int(raw_state.get("chat_id")) is not None
        and _strict_int(raw_state.get("user_id")) is not None
    )
    if paired:
        checks.append(
            _check(
                "PAIRING_OK",
                DiagnosticStatus.OK,
                "A private Telegram pairing is present.",
            )
        )
    else:
        checks.append(
            _check(
                "PAIRING_MISSING",
                DiagnosticStatus.DEGRADED,
                "Telegram is enabled but no complete private pairing is present.",
                action="Run byte-bot setup --telegram.",
            )
        )

    token: str | None = None
    try:
        token = read_private_token(token_file)
    except FileNotFoundError:
        checks.append(
            _check(
                "TELEGRAM_TOKEN_MISSING",
                DiagnosticStatus.ERROR,
                "Telegram is enabled but its private token file is missing.",
                action="Run byte-bot setup --telegram.",
            )
        )
    except Exception:
        checks.append(
            _check(
                "TELEGRAM_TOKEN_UNREADABLE",
                DiagnosticStatus.ERROR,
                "Telegram token cannot be read safely.",
                action="Re-run Telegram setup; doctor will not repair permissions.",
            )
        )
    else:
        checks.append(
            _check(
                "TELEGRAM_TOKEN_OK",
                DiagnosticStatus.OK,
                "Telegram token file is present and readable.",
            )
        )

    if network and token is not None:
        try:
            TelegramClient(token).get_me()
        except TelegramError as exc:
            checks.append(
                _check(
                    "TELEGRAM_NETWORK_ERROR",
                    DiagnosticStatus.ERROR,
                    "Telegram network validation failed.",
                    kind=exc.kind,
                    action="Check connectivity/token and re-run doctor --network.",
                )
            )
        except Exception:
            checks.append(
                _check(
                    "TELEGRAM_NETWORK_ERROR",
                    DiagnosticStatus.ERROR,
                    "Telegram network validation failed.",
                    kind="local",
                    action="Check connectivity/token and re-run doctor --network.",
                )
            )
        else:
            checks.append(
                _check(
                    "TELEGRAM_NETWORK_OK",
                    DiagnosticStatus.OK,
                    "Telegram accepted the bot identity check.",
                )
            )
    elif not network:
        checks.append(
            _check(
                "NETWORK_NOT_REQUESTED",
                DiagnosticStatus.INFO,
                "No network request was made.",
                action="Use doctor --network only when you want a Telegram check.",
            )
        )

    return DoctorReport(tuple(checks))


def _strict_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value
