"""Explicit config-v1 to schema-2 migration transaction.

Migration is local configuration authority. It never executes configured argv,
reads project sources, or copies token contents into ordinary configuration.
"""

from __future__ import annotations

import contextlib
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from byte_bot.adapters.legacy import DESTINATION_ID, legacy_source_id
from byte_bot.config import (
    DEFAULT_COLLECTION_SECONDS,
    DEFAULT_LEGACY_INTERVAL_SECONDS,
    DEFAULT_MACHINE_NAME,
    ProjectConfig,
    config_path,
    load_config,
    state_path,
)
from byte_bot.disclosure import LegacyConsent, consent_path_for_state
from byte_bot.storage import (
    CONFIG_MAX_BYTES,
    load_json,
    write_private_json,
    write_private_text,
)

DEFAULT_INCLUDE = ("project_label", "worker_label", "state", "checks")


@dataclass(frozen=True)
class ConfigMigrationPlan:
    config_file: Path
    state_file: Path
    consent_file: Path
    target_config: dict[str, Any] | None
    target_state: dict[str, Any] | None
    remove_consent: bool
    sensitive_reasons: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()
    already_migrated: bool = False

    @property
    def requires_sensitive_confirmation(self) -> bool:
        return bool(self.sensitive_reasons)

    def preview_lines(self) -> tuple[str, ...]:
        if self.already_migrated:
            return ("Config is already schema 2; no migration is required.",)
        assert self.target_config is not None
        projects = self.target_config.get("projects", [])
        sources = self.target_config.get("sources", [])
        transports = self.target_config.get("transports", [])
        lines = [
            "byte-bot config migration preview:",
            f"config: {self.config_file}",
            f"projects: {len(projects)}",
            f"sources: {len(sources)}",
            f"transports: {len(transports)}",
        ]
        lines.extend(f"note: {note}" for note in self.notes)
        lines.extend(
            f"SENSITIVE: {reason}" for reason in self.sensitive_reasons
        )
        lines.append(
            "No configured command or project source will be executed by migration."
        )
        return tuple(lines)


@dataclass(frozen=True)
class MigrationResult:
    changed: bool
    config_backup: Path | None = None
    state_backup: Path | None = None
    consent_backup: Path | None = None


def _read_raw_config(path: Path) -> dict[str, Any]:
    if path.is_symlink():
        raise ValueError(f"refusing symlink config path: {path}")
    if path.stat().st_size > CONFIG_MAX_BYTES:
        raise ValueError(f"config exceeds {CONFIG_MAX_BYTES} byte limit")
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("config must be an object")
    return raw


def _legacy_project_source(
    project: ProjectConfig,
    *,
    default_timeout: int,
) -> dict[str, Any] | None:
    if not (
        project.status_command
        or project.agents_command
        or project.journal is not None
    ):
        return None
    source: dict[str, Any] = {
        "id": legacy_source_id(project.project_id),
        "adapter": "legacy-command",
        "project_id": project.project_id,
        "interval_seconds": DEFAULT_LEGACY_INTERVAL_SECONDS,
        "stale_after_seconds": DEFAULT_LEGACY_INTERVAL_SECONDS * 3,
        "command_timeout_seconds": (
            project.command_timeout_seconds or default_timeout
        ),
    }
    if project.status_command:
        source["status_command"] = list(project.status_command)
    if project.agents_command:
        source["agents_command"] = list(project.agents_command)
    if project.journal is not None:
        source["journal"] = str(project.journal.resolve(strict=False))
    if project.notify_contains:
        source["notify_contains"] = list(project.notify_contains)
    if project.blocker_contains:
        source["blocker_contains"] = list(project.blocker_contains)
    if project.telegram_status_command:
        source["telegram_status_command"] = list(project.telegram_status_command)
    if project.telegram_agents_command:
        source["telegram_agents_command"] = list(project.telegram_agents_command)
    if project.telegram_notification_command:
        source["telegram_notification_command"] = list(
            project.telegram_notification_command
        )
    return source


def _load_consent(path: Path) -> LegacyConsent | None:
    if not path.exists():
        return None
    return LegacyConsent.from_dict(load_json(path))


def _map_consent(
    consent: LegacyConsent | None,
    *,
    projects: tuple[ProjectConfig, ...],
    configured_source_ids: set[str],
) -> tuple[dict[str, dict[str, bool]], bool]:
    if consent is None:
        return {}, False
    mapped: dict[str, dict[str, bool]] = {}
    raw_log_enabled = False
    by_journal_id = {
        f"journal-{project.project_id.casefold()}": legacy_source_id(project.project_id)
        for project in projects
    }
    for source_id, policy in consent.sources:
        target_id = source_id
        if source_id not in configured_source_ids:
            target_id = by_journal_id.get(source_id, "")
        if not target_id or target_id not in configured_source_ids:
            raise ValueError(
                f"legacy consent references source that cannot be migrated: {source_id}"
            )
        current = mapped.setdefault(
            target_id,
            {"opaque_views": False, "raw_log": False},
        )
        current["opaque_views"] = current["opaque_views"] or policy.opaque_views
        current["raw_log"] = current["raw_log"] or policy.raw_log
        raw_log_enabled = raw_log_enabled or policy.raw_log
    return mapped, raw_log_enabled


def plan_config_v1_migration(
    config_file: Path | None = None,
    *,
    state_file: Path | None = None,
    consent_file: Path | None = None,
) -> ConfigMigrationPlan:
    config_file = config_path() if config_file is None else Path(config_file)
    state_file = state_path() if state_file is None else Path(state_file)
    consent_file = (
        consent_path_for_state(state_file)
        if consent_file is None
        else Path(consent_file)
    )

    raw = _read_raw_config(config_file)
    schema = raw.get("schema", 1)
    if schema == 2:
        load_config(config_file)
        return ConfigMigrationPlan(
            config_file=config_file,
            state_file=state_file,
            consent_file=consent_file,
            target_config=None,
            target_state=None,
            remove_consent=False,
            already_migrated=True,
        )
    if schema != 1:
        raise ValueError("migration requires readable config schema 1")

    legacy = load_config(config_file)
    state = load_json(
        state_file,
        {"schema": 1, "telegram_offset": 0, "journal_positions": {}},
    )
    consent = _load_consent(consent_file)
    if consent is not None:
        state_generation = state.get("pairing_generation")
        state_revision = state.get("disclosure_revision")
        if (
            state_generation != consent.pairing_generation
            or state_revision != consent.revision
        ):
            raise ValueError(
                "legacy consent does not match current pairing generation/"
                "disclosure revision; resolve stale consent explicitly"
            )

    project_entries = [
        {"id": project.project_id, "name": project.name, "roots": list(project.roots)}
        for project in legacy.projects
    ]
    source_entries = [
        source
        for project in legacy.projects
        if (
            source := _legacy_project_source(
                project,
                default_timeout=legacy.command_timeout_seconds,
            )
        )
        is not None
    ]
    configured_source_ids = {
        str(source["id"]) for source in source_entries
    }
    disclosure, raw_log_enabled = _map_consent(
        consent,
        projects=legacy.projects,
        configured_source_ids=configured_source_ids,
    )

    pairing_complete = (
        isinstance(state.get("chat_id"), int)
        and not isinstance(state.get("chat_id"), bool)
        and isinstance(state.get("user_id"), int)
        and not isinstance(state.get("user_id"), bool)
        and isinstance(state.get("bot_id"), int)
        and not isinstance(state.get("bot_id"), bool)
    )
    transport_enabled = pairing_complete
    transport: dict[str, Any] = {
        "id": DESTINATION_ID,
        "type": "telegram",
        "enabled": transport_enabled,
        "token_file": "telegram.token",
        "projects": [project.project_id for project in legacy.projects],
        "include": list(DEFAULT_INCLUDE),
        "legacy_disclosure": disclosure,
        "disclosure_revision": (
            consent.revision
            if consent is not None
            else int(state.get("disclosure_revision", 0) or 0)
        ),
        "poll_timeout_seconds": legacy.poll_timeout_seconds,
    }

    target = {
        "schema": 2,
        "machine_name": DEFAULT_MACHINE_NAME,
        "collection_seconds": DEFAULT_COLLECTION_SECONDS,
        "projects": project_entries,
        "sources": source_entries,
        "transports": [transport],
    }

    sensitive: list[str] = []
    notes: list[str] = []
    if pairing_complete:
        sensitive.append(
            "existing Telegram pairing will be retained; confirm the bot identity "
            "has not changed"
        )
    elif state.get("chat_id") is not None or state.get("user_id") is not None:
        notes.append(
            "incomplete legacy pairing will not enable the schema-2 Telegram transport"
        )
    if raw_log_enabled:
        sensitive.append(
            "legacy raw-log disclosure is enabled and will remain enabled for its "
            "migrated source"
        )

    target_state: dict[str, Any] | None = None
    positions = state.get("journal_positions", {})
    if positions:
        if not isinstance(positions, dict):
            raise ValueError("state journal_positions must be an object")
        target_state = dict(state)
        target_state["journal_positions"] = {}
        sensitive.append(
            "identity-less legacy journal cursor positions will be rebaselined; "
            "historical notifications will not be replayed"
        )
    if consent is not None:
        notes.append(
            f"legacy disclosure revision {consent.revision} remains in private state "
            "and consent.json will be removed only after commit"
        )

    # Validate the target through the strict loader before any mutation.
    _validate_target_dict(config_file, target)

    return ConfigMigrationPlan(
        config_file=config_file,
        state_file=state_file,
        consent_file=consent_file,
        target_config=target,
        target_state=target_state,
        remove_consent=consent is not None,
        sensitive_reasons=tuple(sensitive),
        notes=tuple(notes),
    )


def _validate_target_dict(config_file: Path, target: dict[str, Any]) -> None:
    candidate = config_file.with_name(f".{config_file.name}.schema2.validate")
    try:
        write_private_json(candidate, target)
        load_config(candidate)
    finally:
        with contextlib.suppress(FileNotFoundError):
            candidate.unlink()


def _backup_path(path: Path) -> Path:
    base = path.with_name(f"{path.name}.v1.bak")
    if not base.exists():
        return base
    for index in range(1, 1000):
        candidate = path.with_name(f"{path.name}.v1.bak.{index}")
        if not candidate.exists():
            return candidate
    raise RuntimeError("too many migration backups")


def _backup_private(path: Path) -> Path:
    backup = _backup_path(path)
    write_private_text(backup, path.read_text(encoding="utf-8"))
    return backup


def _restore_from_backup(backup: Path | None, target: Path) -> None:
    if backup is None:
        return
    write_private_text(target, backup.read_text(encoding="utf-8"))


def apply_config_v1_migration(
    plan: ConfigMigrationPlan,
    *,
    confirmed: bool,
    sensitive_confirmed: bool = False,
) -> MigrationResult:
    if plan.already_migrated:
        return MigrationResult(changed=False)
    if not confirmed:
        raise ValueError("migration requires explicit confirmation")
    if plan.requires_sensitive_confirmation and not sensitive_confirmed:
        raise ValueError("migration requires explicit sensitive-change confirmation")
    assert plan.target_config is not None

    # Re-check source config is still v1 immediately before mutation.
    current = _read_raw_config(plan.config_file)
    if current.get("schema", 1) != 1:
        raise ValueError("config changed since migration preview")

    config_backup: Path | None = None
    state_backup: Path | None = None
    consent_backup: Path | None = None
    try:
        config_backup = _backup_private(plan.config_file)
        if plan.target_state is not None:
            state_backup = _backup_private(plan.state_file)
        if plan.remove_consent and plan.consent_file.exists():
            consent_backup = _backup_private(plan.consent_file)

        write_private_json(plan.config_file, plan.target_config)
        if plan.target_state is not None:
            write_private_json(plan.state_file, plan.target_state)

        # Read-back validation before retiring consent.
        loaded = load_config(plan.config_file)
        if loaded.schema != 2:
            raise RuntimeError("schema-2 read-back validation failed")
        if plan.target_state is not None:
            load_json(plan.state_file)

        if plan.remove_consent and plan.consent_file.exists():
            os.unlink(plan.consent_file)

        return MigrationResult(
            changed=True,
            config_backup=config_backup,
            state_backup=state_backup,
            consent_backup=consent_backup,
        )
    except BaseException:
        # Restore all changed authoritative files; consent is normally still present,
        # but restoring its backup also covers a failure after unlink.
        _restore_from_backup(config_backup, plan.config_file)
        _restore_from_backup(state_backup, plan.state_file)
        if consent_backup is not None:
            _restore_from_backup(consent_backup, plan.consent_file)
        raise
