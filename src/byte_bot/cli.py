from __future__ import annotations

import argparse
import contextlib
import getpass
import hashlib
import json
import os
import re
import sys
import time
from datetime import UTC, datetime
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as package_version
from pathlib import Path

from byte_bot.adapters.legacy import (
    DEFAULT_LEGACY_INTERVAL_SECONDS,
    DESTINATION_ID,
    legacy_source_id,
)
from byte_bot.adapters.opencode_service import (
    OpenCodeServiceDiscoveryError,
    discover_managed_services,
)
from byte_bot.app import (
    PAIR_EXPIRY_SECONDS,
    PAIR_MAX_ATTEMPTS,
    ByteApp,
    load_cached_snapshot,
    load_compatibility_cache,
    render_cached_status,
    render_status,
    select_project,
)
from byte_bot.config import (
    Config,
    bootstrap_config,
    config_path,
    configured_token_path,
    load_config,
    migrate_legacy_opencode_auth,
    migrate_matching_opencode_base_url,
    parse_config,
    require_secret_storage_supported,
    state_path,
    telegram_transport,
    telegram_transport_enabled,
    token_path,
)
from byte_bot.demo import dashboard_demo_scenario, demo_scenario_ids, select_demo_scenarios
from byte_bot.disclosure import (
    LegacyConsent,
    consent_path_for_state,
    empty_legacy_consent,
)
from byte_bot.discovery import default_scope, discover
from byte_bot.doctor import build_doctor_report
from byte_bot.migration import (
    DEFAULT_INCLUDE,
    apply_config_v1_migration,
    plan_config_v1_migration,
)
from byte_bot.mobile import CachedQueryVerb, route_cached_query
from byte_bot.model import Snapshot, Usage, snapshot_to_dict
from byte_bot.onboarding import (
    LocalProjectChoice,
    add_local_project,
    add_opencode_source,
    empty_schema2_config,
    inspect_journal_file,
    inspect_workspace_root,
    is_cancel,
    parse_exact_argv,
    preview_local_config,
    project_id,
    project_name,
    suggested_project_id,
)
from byte_bot.platform_migration import (
    apply_platform_path_migration,
    plan_platform_path_migration,
)
from byte_bot.projects import clean_text
from byte_bot.service_manager import (
    daemon_reload,
    disable_service,
    enable_service,
    ensure_user_manager,
    install_unit_file,
    journal_command,
    linger_note,
    read_service_state,
    remove_unit_file,
    start_service,
    stop_service,
    systemd_user_unit_path,
)
from byte_bot.storage import (
    StateLockedError,
    UnsafePathError,
    acquire_state_lock,
    load_json,
    read_private_token,
    validate_private_file,
    write_private_json,
    write_private_text,
)
from byte_bot.systemd_unit import (
    generate_systemd_user_unit,
    resolve_console_executable,
    validate_systemd_user_unit,
)
from byte_bot.telegram import TelegramClient, TelegramError
from byte_bot.telegram_setup import (
    PairingCandidate,
    PairingUpdateKind,
    disclosure_preview,
    generate_pair_code,
    inspect_pairing_update,
    next_update_offset,
    normalize_pair_code,
)
from byte_bot.telegram_setup import (
    preview_lines as telegram_preview_lines,
)


def _acquire_writer_lock(state_file: Path) -> tuple[object | None, int | None]:
    try:
        lock = acquire_state_lock(state_file)
    except StateLockedError as exc:
        print(f"setup/run refused: {exc}", file=sys.stderr)
        return None, 1
    except (UnsafePathError, PermissionError) as exc:
        print(f"setup/run refused: {exc}", file=sys.stderr)
        return None, 3
    except RuntimeError as exc:
        print(f"setup/run refused: {exc}", file=sys.stderr)
        return None, 3
    return lock, None


def _setup(
    repair: bool,
    *,
    migrate_config: bool = False,
    migrate_platform_paths: bool = False,
    allow_legacy_opaque: str | None = None,
    allow_legacy_raw: str | None = None,
) -> int:
    platform_plan = None
    if migrate_platform_paths:
        try:
            platform_plan = plan_platform_path_migration()
        except Exception as exc:
            print(f"Platform path migration preview failed: {exc}", file=sys.stderr)
            return 2

    state_file = state_path()
    lock, refused = _acquire_writer_lock(state_file)
    if refused is not None:
        return refused
    assert lock is not None
    with lock:  # type: ignore[operator]
        disclosure_change = (
            allow_legacy_opaque is not None or allow_legacy_raw is not None
        )
        if migrate_config or migrate_platform_paths:
            if repair or disclosure_change or (migrate_config and migrate_platform_paths):
                print(
                    "Do not combine config/platform migration with re-pair, "
                    "disclosure changes, or each other.",
                    file=sys.stderr,
                )
                return 2
            if migrate_platform_paths:
                assert platform_plan is not None
                return _setup_migrate_platform_paths_locked(platform_plan)
            return _setup_migrate_config_locked()
        if disclosure_change:
            if repair:
                print(
                    "Do not combine --re-pair with legacy disclosure changes.",
                    file=sys.stderr,
                )
                return 2
            return _setup_legacy_consent_locked(
                allow_legacy_opaque=allow_legacy_opaque,
                allow_legacy_raw=allow_legacy_raw,
            )
        return _setup_locked(repair)



class _LocalSetupCancelled(Exception):
    pass


def _local_setup_input(prompt: str) -> str:
    try:
        value = input(prompt)
    except (EOFError, KeyboardInterrupt) as exc:
        raise _LocalSetupCancelled from exc
    if is_cancel(value):
        raise _LocalSetupCancelled
    return value


def _opencode_setup_available() -> bool:
    """Return whether bounded local metadata indicates OpenCode is available."""

    try:
        if discover_managed_services():
            return True
    except (OpenCodeServiceDiscoveryError, OSError):
        pass

    try:
        result = discover(default_scope())
    except OSError:
        return False
    return any(
        candidate.key == "tool:opencode" and candidate.state.value == "found"
        for candidate in result.candidates
    )


def _print_setup_discovery_hints() -> None:
    result = discover(default_scope())
    found = [
        candidate
        for candidate in result.candidates
        if candidate.state.value in {"found", "no_access"}
    ]
    if not found:
        print("Discovery: no tool hints found. You can still add a workspace manually.")
        return
    print("Discovery hints (found does not mean monitored):")
    for candidate in found:
        state = candidate.state.value.replace("_", " ")
        print(f"  {clean_text(candidate.label)}: {state}")
    if result.timed_out or result.truncated:
        print("  Discovery was partial; manual workspace entry is still available.")


def _load_local_setup_base(
    cfg: Path,
) -> tuple[dict[str, object], bytes | None]:
    if not cfg.exists():
        return empty_schema2_config(), None
    current = load_config(cfg)
    if current.schema != 2:
        raise ValueError(
            "existing config is schema 1; run byte-bot setup --migrate-config first"
        )
    original = cfg.read_bytes()
    raw = json.loads(original.decode("utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("config must be a JSON object")
    parse_config(raw)
    return raw, original


def _choose_local_source() -> str:
    while True:
        print("What should byte-bot watch for this workspace?")
        print("  1. Project only (no source yet)")
        print("  2. Exact read-only status command")
        print("  3. Existing journal file")
        print("  4. Exact command + existing journal file")
        print("  5. OpenCode (automatic local discovery, read-only)")
        choice = _local_setup_input("Choose 1-5 [1]: ").strip() or "1"
        if choice in {"1", "2", "3", "4", "5"}:
            return choice
        print("Choose 1, 2, 3, 4, or 5.")


def _prompt_exact_command() -> tuple[str, ...]:
    while True:
        value = _local_setup_input(
            "Exact status command (stored as argv; no shell, not run during setup): "
        )
        try:
            return parse_exact_argv(value)
        except ValueError as exc:
            print(f"Command not accepted: {exc}")


def _prompt_journal() -> Path:
    while True:
        value = _local_setup_input("Existing journal file path: ")
        try:
            return inspect_journal_file(value)
        except ValueError as exc:
            print(f"Journal not accepted: {exc}")



def _write_local_config(target: dict[str, object], original_bytes: bytes | None) -> None:
    """Write one validated local config transaction without running a source."""

    cfg = config_path()
    parse_config(target)
    state_file = state_path()
    lock = acquire_state_lock(state_file)
    with lock:
        if original_bytes is None:
            if cfg.exists():
                raise RuntimeError("config changed while this action was open")
        elif not cfg.exists() or cfg.read_bytes() != original_bytes:
            raise RuntimeError("config changed while this action was open")
        write_private_json(cfg, target)
        load_config(cfg)


def _service_active() -> bool:
    if not sys.platform.startswith("linux"):
        return False
    try:
        return read_service_state().active_state == "active"
    except Exception:
        return False


def _ensure_background_service() -> bool:
    """Install/start Byte's own user service where that platform is supported."""

    if not sys.platform.startswith("linux"):
        return False
    preview = _current_systemd_preview()
    validation = validate_systemd_user_unit(preview.unit)
    if validation.available and not validation.ok:
        raise RuntimeError(validation.detail)
    ensure_user_manager()
    install_unit_file(systemd_user_unit_path(), preview.unit)
    daemon_reload()
    enable_service()
    start_service()
    return True


def _wait_for_snapshot(*, timeout_seconds: float = 3.0) -> None:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        try:
            if load_cached_snapshot(state_path()) is not None:
                return
        except Exception:
            pass
        time.sleep(0.1)


def _minimal_local_setup() -> int:
    """One-confirmation setup for the normal managed-agent path."""

    if not sys.stdin.isatty():
        print("Set up Byte from an interactive terminal.", file=sys.stderr)
        return 2

    if not _opencode_setup_available():
        print("No supported local coding agent found.")
        print("Start OpenCode, then run byte-bot again.")
        return 2

    print("Found OpenCode.")
    print()
    print("Byte will monitor it locally, read-only.")
    print("Prompts, reasoning and tool output are not collected.")
    try:
        answer = _local_setup_input("Continue? [Y/n]: ").strip().casefold()
    except _LocalSetupCancelled:
        return 0
    if answer in {"n", "no"}:
        return 0

    cfg = config_path()
    try:
        target, original_bytes = _load_local_setup_base(cfg)
        target = add_opencode_source(target)
        _write_local_config(target, original_bytes)
    except Exception as exc:
        print(f"Setup failed: {exc}", file=sys.stderr)
        return 1

    try:
        running = _ensure_background_service()
    except Exception as exc:
        print(f"Byte was configured but could not start in the background: {exc}", file=sys.stderr)
        return 1

    print()
    print("✓ OpenCode connected")
    if running:
        print("✓ Byte is running")
        _wait_for_snapshot()
    return _run_tui(
        demo=False,
        reduced_motion=False,
        show_mascot=True,
        theme=None,
    )


def _unique_project_choice(target: dict[str, object], root: Path) -> LocalProjectChoice:
    projects = target.get("projects")
    if not isinstance(projects, list):
        raise ValueError("projects must be an array")

    resolved = str(root)
    for item in projects:
        if not isinstance(item, dict):
            continue
        roots = item.get("roots")
        if isinstance(roots, list) and resolved in roots:
            name = item.get("name")
            raise ValueError(
                f"Already added: {clean_text(name) if isinstance(name, str) else resolved}"
            )

    base_name = project_name(root.name or "Project")
    existing_names = {
        str(item.get("name", "")).casefold()
        for item in projects
        if isinstance(item, dict)
    }
    existing_ids = {
        str(item.get("id", "")).casefold()
        for item in projects
        if isinstance(item, dict)
    }

    number = 1
    while True:
        name = base_name if number == 1 else f"{base_name} {number}"
        stable_id = suggested_project_id(name)
        if name.casefold() not in existing_names and stable_id.casefold() not in existing_ids:
            return LocalProjectChoice(
                project_id=stable_id,
                name=name,
                root=root,
            )
        number += 1


def _add_project_path(path: str | Path) -> str:
    """Add one project root and refresh Byte's own background collector."""

    root = inspect_workspace_root(str(path))
    cfg = config_path()
    if not cfg.exists():
        raise ValueError("Set up Byte first.")

    was_active = _service_active()
    if was_active:
        stop_service()
    try:
        target, original_bytes = _load_local_setup_base(cfg)
        choice = _unique_project_choice(target, root)
        target = add_local_project(target, choice)
        _write_local_config(target, original_bytes)
    finally:
        if was_active:
            start_service()

    return f"Added {clean_text(choice.name)} · {root}"


def _telegram_tui_configured() -> bool:
    """Report only whether Telegram's private local setup is complete."""

    try:
        cfg_path = config_path()
        config = load_config(cfg_path)
        if not telegram_transport_enabled(config):
            return False
        if not validate_private_file(configured_token_path(config, cfg_path)):
            return False
        state = load_json(state_path(), {})
    except Exception:
        return False

    def valid_id(value: object) -> bool:
        return isinstance(value, int) and not isinstance(value, bool)

    return all(
        valid_id(state.get(key))
        for key in ("chat_id", "user_id", "bot_id")
    )


def _setup_telegram_from_tui() -> bool:
    """Run the existing secure Telegram setup while preserving Byte's service."""

    was_active = _service_active()
    result = 2
    if was_active:
        stop_service()
    try:
        result = _setup_telegram_guided(False)
    finally:
        if was_active or result == 0:
            _ensure_background_service()
    return result == 0 and _telegram_tui_configured()


def _project_add(path: str) -> int:
    try:
        message = _add_project_path(path)
    except Exception as exc:
        print(f"Project not added: {exc}", file=sys.stderr)
        return 1
    print(message)
    return 0


def _setup_local_only() -> int:
    if not sys.stdin.isatty():
        print(
            "Local setup needs an interactive terminal. "
            "Run byte-bot setup in a terminal, or edit a schema-2 config explicitly.",
            file=sys.stderr,
        )
        return 2

    cfg = config_path()
    try:
        target, original_bytes = _load_local_setup_base(cfg)
    except Exception as exc:
        print(f"Local setup cannot start: {exc}", file=sys.stderr)
        return 2

    print("byte-bot local setup")
    print("byte-bot watches only sources you choose. It cannot control your agents.")
    print("Nothing will be sent anywhere; Telegram setup is separate.")
    if original_bytes is not None:
        current = parse_config(target)
        print(f"Existing setup: {len(current.projects)} project(s) will be kept.")
    _print_setup_discovery_hints()

    changed = False
    try:
        has_opencode_source = any(
            isinstance(source, dict) and source.get("adapter") == "opencode-http"
            for source in target.get("sources", [])
        )
        if not has_opencode_source and _opencode_setup_available():
            print()
            print("OpenCode managed service detected on this machine.")
            monitor = _local_setup_input(
                "Monitor OpenCode automatically (read-only)? [Y/n]: "
            ).strip().casefold()
            if monitor not in {"n", "no"}:
                target = add_opencode_source(target)
                changed = True
                print("Added to proposed setup: OpenCode (automatic local discovery)")

        while True:
            raw_root = _local_setup_input(
                "Workspace folder (optional; blank to finish, q to cancel everything): "
            ).strip()
            if not raw_root:
                if not changed and original_bytes is None:
                    print(
                        "Nothing selected yet. Byte would have nothing to monitor. "
                        "Add a workspace, or q to cancel setup."
                    )
                    continue
                break
            try:
                root = inspect_workspace_root(raw_root)
            except ValueError as exc:
                print(f"Workspace not accepted: {exc}")
                continue

            default_name = root.name or "Project"
            raw_name = _local_setup_input(
                f"Project name [{default_name}]: "
            ).strip()
            try:
                name = project_name(raw_name or default_name)
            except ValueError as exc:
                print(f"Project name not accepted: {exc}")
                continue

            default_id = suggested_project_id(name)
            raw_id = _local_setup_input(
                f"Project id [{default_id}]: "
            ).strip()
            try:
                stable_id = project_id(raw_id or default_id)
            except ValueError as exc:
                print(f"Project id not accepted: {exc}")
                continue

            source_choice = _choose_local_source()
            command: tuple[str, ...] = ()
            journal: Path | None = None
            add_opencode = False
            if source_choice in {"2", "4"}:
                command = _prompt_exact_command()
            if source_choice in {"3", "4"}:
                journal = _prompt_journal()
            if source_choice == "5":
                add_opencode = True

            choice = LocalProjectChoice(
                project_id=stable_id,
                name=name,
                root=root,
                status_command=command,
                journal=journal,
            )
            try:
                proposed = add_local_project(target, choice)
                if add_opencode:
                    proposed = add_opencode_source(proposed)
                target = proposed
            except ValueError as exc:
                print(f"Project not added: {exc}")
                continue
            changed = True
            print(f"Added to proposed setup: {clean_text(name)} [{stable_id}]")

            again = _local_setup_input("Add another workspace? [y/N]: ").strip()
            if again.casefold() not in {"y", "yes"}:
                break
    except _LocalSetupCancelled:
        print("Setup cancelled. Nothing was changed.")
        return 2

    if not changed and original_bytes is not None:
        print("Existing local setup kept unchanged.")
        print("Optional background service: byte-bot service install")
        return 0

    try:
        parse_config(target)
    except ValueError as exc:
        print(f"Proposed setup is invalid: {exc}", file=sys.stderr)
        return 2

    print()
    for line in preview_local_config(target):
        print(clean_text(line))
    print()
    try:
        confirmation = _local_setup_input(
            "Type SAVE LOCAL to save this plan, or q to cancel: "
        )
    except _LocalSetupCancelled:
        print("Setup cancelled. Nothing was changed.")
        return 2
    if confirmation.strip() != "SAVE LOCAL":
        print("Setup cancelled. Nothing was changed.")
        return 2

    state_file = state_path()
    lock, refused = _acquire_writer_lock(state_file)
    if refused is not None:
        return refused
    assert lock is not None
    with lock:  # type: ignore[operator]
        try:
            if original_bytes is None:
                if cfg.exists():
                    print(
                        "Config changed while setup was open; nothing was saved.",
                        file=sys.stderr,
                    )
                    return 1
            elif not cfg.exists() or cfg.read_bytes() != original_bytes:
                print(
                    "Config changed while setup was open; nothing was saved.",
                    file=sys.stderr,
                )
                return 1
            write_private_json(cfg, target)
            load_config(cfg)
        except Exception as exc:
            print(f"Local setup failed: {exc}", file=sys.stderr)
            return 1

    print(f"Local setup saved: {cfg}")
    print("Next: run byte-bot run, then use byte-bot status or byte-bot tui.")
    print("Optional background service: byte-bot service install")
    print("Telegram remains optional and is not configured by this flow.")
    return 0


def _setup_migrate_platform_paths_locked(plan=None) -> int:
    if plan is None:
        try:
            plan = plan_platform_path_migration()
        except Exception as exc:
            print(f"Platform path migration preview failed: {exc}", file=sys.stderr)
            return 2

    print("\n".join(plan.preview_lines()))
    try:
        confirmation = input("Type MIGRATE PATHS to confirm: ").strip()
    except (EOFError, KeyboardInterrupt):
        print("Platform path migration cancelled.")
        return 2
    if confirmation != "MIGRATE PATHS":
        print("Platform path migration cancelled.")
        return 2

    try:
        result = apply_platform_path_migration(plan, confirmed=True)
    except Exception as exc:
        print(
            f"Platform path migration failed; rollback attempted: {exc}",
            file=sys.stderr,
        )
        return 1

    print("byte-bot paths migrated to the macOS native location.")
    for label, backup in result.backups:
        print(f"{label} rollback backup: {backup}")
    print("Unknown files and runner.lock were left in the legacy XDG directories.")
    return 0


def _setup_migrate_config_locked() -> int:
    cfg = config_path()
    if not cfg.exists():
        print("No existing config to migrate.", file=sys.stderr)
        return 2
    try:
        plan = plan_config_v1_migration(cfg, state_file=state_path())
    except Exception as exc:
        print(f"Config migration preview failed: {exc}", file=sys.stderr)
        return 2
    print("\n".join(plan.preview_lines()))
    if plan.already_migrated:
        return 0

    phrase = (
        "MIGRATE SENSITIVE"
        if plan.requires_sensitive_confirmation
        else "MIGRATE"
    )
    if input(f"Type {phrase} to confirm: ").strip() != phrase:
        print("Config migration cancelled.")
        return 2
    try:
        result = apply_config_v1_migration(
            plan,
            confirmed=True,
            sensitive_confirmed=plan.requires_sensitive_confirmation,
        )
    except Exception as exc:
        print(f"Config migration failed; rollback attempted: {exc}", file=sys.stderr)
        return 1

    print("Config migrated to schema 2.")
    for label, backup in (
        ("config backup", result.config_backup),
        ("state backup", result.state_backup),
        ("consent backup", result.consent_backup),
    ):
        if backup is not None:
            print(f"{label}: {backup}")
    print("Rollback: stop byte-bot and restore the matching private backups.")
    return 0


def _schema2_legacy_source(config: Config, selector: str):
    project = select_project(config, selector)
    if project is None:
        raise ValueError(f"Unknown project: {selector}")
    matches = [
        source
        for source in config.sources
        if source.adapter == "legacy-command"
        and source.project_id is not None
        and source.project_id.casefold() == project.project_id.casefold()
    ]
    if len(matches) != 1:
        raise ValueError(
            "Selected project must have exactly one configured legacy-command source."
        )
    return project, matches[0]


def _setup_schema2_legacy_consent_locked(
    config: Config,
    state: dict[str, object],
    *,
    allow_legacy_opaque: str | None,
    allow_legacy_raw: str | None,
) -> int:
    transport = next(
        (
            item
            for item in config.transports
            if item.type == "telegram" and item.enabled
        ),
        None,
    )
    if transport is None:
        print(
            "Schema-2 Telegram transport is not enabled.",
            file=sys.stderr,
        )
        return 2

    requested: dict[str, tuple[bool | None, bool | None]] = {}
    try:
        if allow_legacy_opaque is not None:
            _, source = _schema2_legacy_source(config, allow_legacy_opaque)
            if not source.status_command and not source.agents_command:
                raise ValueError(
                    "Selected project has no legacy opaque command view."
                )
            requested[source.source_id] = (True, None)
        if allow_legacy_raw is not None:
            _, source = _schema2_legacy_source(config, allow_legacy_raw)
            if source.journal is None:
                raise ValueError("Selected project has no journal source.")
            previous = requested.get(source.source_id, (None, None))
            requested[source.source_id] = (previous[0], True)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    if not requested:
        print("No legacy disclosure change requested.", file=sys.stderr)
        return 2

    state_revision = state.get("disclosure_revision")
    if (
        isinstance(state_revision, bool)
        or not isinstance(state_revision, int)
        or state_revision < 0
    ):
        state_revision = 0
    if transport.disclosure_revision != state_revision:
        print(
            "Schema-2 disclosure revision does not match private state; "
            "refusing change.",
            file=sys.stderr,
        )
        return 2

    preview = [
        "Schema-2 Telegram disclosure change:",
        f"destination: {DESTINATION_ID}",
        f"current revision: {state_revision}",
    ]
    for source_id, (opaque, raw) in sorted(requested.items()):
        flags: list[str] = []
        if opaque:
            flags.append("opaque status/agents")
        if raw:
            flags.append("raw journal cache")
        preview.append(f"source: {source_id} -> {', '.join(flags)}")
    preview.append(
        "Only precollected compatibility cache may be sent; no source read runs on request."
    )
    print("\n".join(preview))
    if input("Type YES to confirm: ").strip() != "YES":
        print("Legacy disclosure unchanged.")
        return 2

    cfg = config_path()
    raw_config = json.loads(cfg.read_text(encoding="utf-8"))
    if not isinstance(raw_config, dict) or raw_config.get("schema") != 2:
        print("Schema-2 config changed during disclosure preview.", file=sys.stderr)
        return 2
    transports = raw_config.get("transports")
    if not isinstance(transports, list):
        print("Schema-2 transports are invalid.", file=sys.stderr)
        return 2

    target_transport = None
    for item in transports:
        if (
            isinstance(item, dict)
            and item.get("id") == transport.transport_id
            and item.get("type") == "telegram"
        ):
            target_transport = item
            break
    if target_transport is None:
        print("Schema-2 Telegram transport disappeared.", file=sys.stderr)
        return 2

    disclosure = target_transport.get("legacy_disclosure", {})
    if not isinstance(disclosure, dict):
        print("Schema-2 legacy disclosure is invalid.", file=sys.stderr)
        return 2
    disclosure = dict(disclosure)
    for source_id, (opaque, raw) in sorted(requested.items()):
        current = disclosure.get(source_id, {})
        if not isinstance(current, dict):
            current = {}
        entry = {
            "opaque_views": bool(current.get("opaque_views", False)),
            "raw_log": bool(current.get("raw_log", False)),
        }
        if opaque is not None:
            entry["opaque_views"] = opaque
        if raw is not None:
            entry["raw_log"] = raw
        disclosure[source_id] = entry

    next_revision = state_revision + 1
    target_transport["legacy_disclosure"] = disclosure
    target_transport["disclosure_revision"] = next_revision
    original_config = cfg.read_text(encoding="utf-8")
    state_file = state_path()
    original_state = dict(state)
    updated_state = dict(state)
    updated_state["disclosure_revision"] = next_revision

    try:
        write_private_json(cfg, raw_config)
        load_config(cfg)
        write_private_json(state_file, updated_state)
    except Exception as exc:
        write_private_text(cfg, original_config)
        write_private_json(state_file, original_state)
        print(
            f"Schema-2 disclosure update failed; rollback attempted: {exc}",
            file=sys.stderr,
        )
        return 1

    print("Schema-2 legacy Telegram disclosure updated.")
    return 0


def _setup_legacy_consent_locked(
    *,
    allow_legacy_opaque: str | None,
    allow_legacy_raw: str | None,
) -> int:
    cfg = bootstrap_config(config_path())
    config = load_config(cfg)
    state_file = state_path()
    state = load_json(
        state_file,
        {"schema": 1, "telegram_offset": 0, "journal_positions": {}},
    )
    pairing_generation = state.get("pairing_generation")
    if (
        isinstance(pairing_generation, bool)
        or not isinstance(pairing_generation, int)
        or pairing_generation <= 0
        or state.get("chat_id") is None
        or state.get("user_id") is None
    ):
        print(
            "Legacy disclosure requires an active private Telegram pairing.",
            file=sys.stderr,
        )
        return 2

    if config.schema == 2:
        return _setup_schema2_legacy_consent_locked(
            config,
            state,
            allow_legacy_opaque=allow_legacy_opaque,
            allow_legacy_raw=allow_legacy_raw,
        )

    requested: dict[str, tuple[bool | None, bool | None]] = {}
    if allow_legacy_opaque is not None:
        project = select_project(config, allow_legacy_opaque)
        if project is None:
            print(
                f"Unknown project: {allow_legacy_opaque}",
                file=sys.stderr,
            )
            return 2
        if not project.status_command and not project.agents_command:
            print(
                "Selected project has no legacy opaque command view.",
                file=sys.stderr,
            )
            return 2
        source_id = legacy_source_id(project.project_id)
        requested[source_id] = (True, None)

    if allow_legacy_raw is not None:
        project = select_project(config, allow_legacy_raw)
        if project is None:
            print(
                f"Unknown project: {allow_legacy_raw}",
                file=sys.stderr,
            )
            return 2
        if project.journal is None:
            print(
                "Selected project has no journal source.",
                file=sys.stderr,
            )
            return 2
        source_id = f"journal-{project.project_id.casefold()}"
        previous = requested.get(source_id, (None, None))
        requested[source_id] = (previous[0], True)

    if not requested:
        print("No legacy disclosure change requested.", file=sys.stderr)
        return 2

    path = consent_path_for_state(state_file)
    existing: LegacyConsent | None = None
    if path.exists():
        try:
            existing = LegacyConsent.from_dict(load_json(path))
        except Exception:
            print(
                "Legacy consent sidecar is invalid; refusing overwrite.",
                file=sys.stderr,
            )
            return 2

    state_revision = state.get("disclosure_revision")
    if (
        isinstance(state_revision, bool)
        or not isinstance(state_revision, int)
        or state_revision < 0
    ):
        state_revision = 0

    if (
        existing is None
        or existing.destination_id != DESTINATION_ID
        or existing.pairing_generation != pairing_generation
    ):
        consent = empty_legacy_consent(
            pairing_generation,
            revision=state_revision,
        )
    else:
        consent = existing

    preview_lines = [
        "Legacy Telegram disclosure change:",
        f"destination: {DESTINATION_ID}",
        f"pairing generation: {pairing_generation}",
    ]
    for source_id, (opaque, raw) in sorted(requested.items()):
        flags: list[str] = []
        if opaque:
            flags.append("opaque status/agents")
        if raw:
            flags.append("raw journal cache")
        preview_lines.append(f"source: {source_id} -> {', '.join(flags)}")
    preview_lines.append(
        "Only precollected compatibility cache may be sent; no source read runs on request."
    )
    print("\n".join(preview_lines))
    if input("Type YES to confirm: ").strip() != "YES":
        print("Legacy disclosure unchanged.")
        return 2

    next_revision = max(state_revision, consent.revision) + 1
    updated = consent
    for source_id, (opaque, raw) in sorted(requested.items()):
        updated = updated.with_source(
            source_id,
            opaque_views=opaque,
            raw_log=raw,
            revision=next_revision,
        )
    updated = LegacyConsent(
        destination_id=DESTINATION_ID,
        pairing_generation=pairing_generation,
        revision=next_revision,
        sources=updated.sources,
    )

    write_private_json(path, updated.to_dict())
    state["disclosure_revision"] = next_revision
    write_private_json(state_file, state)
    print("Legacy Telegram disclosure updated.")
    return 0


def _enable_schema2_telegram_transport(
    cfg_path: Path,
    config: Config,
    *,
    disclosure_revision: int,
) -> Config:
    if config.schema != 2:
        return config
    existing = telegram_transport(config)

    raw = json.loads(cfg_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or raw.get("schema") != 2:
        raise ValueError("schema-2 config changed during setup")
    transports = raw.get("transports")
    if not isinstance(transports, list):
        raise ValueError("schema-2 transports must be an array")

    if existing is None:
        transports.append(
            {
                "id": DESTINATION_ID,
                "type": "telegram",
                "enabled": True,
                "token_file": "telegram.token",
                "projects": [project.project_id for project in config.projects],
                "include": list(DEFAULT_INCLUDE),
                "legacy_disclosure": {},
                "disclosure_revision": disclosure_revision,
                "poll_timeout_seconds": config.poll_timeout_seconds,
            }
        )
    else:
        target = next(
            (
                item
                for item in transports
                if isinstance(item, dict)
                and item.get("id") == existing.transport_id
                and item.get("type") == "telegram"
            ),
            None,
        )
        if target is None:
            raise ValueError("configured Telegram transport disappeared")
        target["enabled"] = True
        target["disclosure_revision"] = disclosure_revision

    write_private_json(cfg_path, raw)
    return load_config(cfg_path)



_GUIDED_PAIR_POLL_SECONDS = 5
_GUIDED_PAIR_REQUEST_SECONDS = 10
_GUIDED_ACTIVATE_PHRASE = "ACTIVATE TELEGRAM"
_GUIDED_TEST_MESSAGE = (
    "🧪 byte-bot setup test — if you can read this, "
    "the private Telegram connection works."
)


def _state_id(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _state_nonnegative_int(value: object, default: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return default
    return value


def _telegram_setup_error(prefix: str, exc: Exception) -> None:
    if isinstance(exc, TelegramError):
        if exc.status == 409:
            print(
                f"{prefix}: another Telegram poller or webhook is already using this bot. "
                "Stop the other bot instance or remove its webhook, then retry setup --telegram.",
                file=sys.stderr,
            )
            return
        if exc.kind in {"transient", "rate_limited"}:
            print(
                f"{prefix}: Telegram is temporarily unavailable. "
                "Check the network and try setup --telegram again.",
                file=sys.stderr,
            )
            return
        if exc.kind == "uncertain":
            print(
                f"{prefix}: Telegram delivery could not be confirmed. "
                "Nothing was activated; try setup --telegram again.",
                file=sys.stderr,
            )
            return
        print(
            f"{prefix}: Telegram rejected the request. "
            "Check the bot/token and try setup --telegram again.",
            file=sys.stderr,
        )
        return
    print(f"{prefix}: Telegram setup failed.", file=sys.stderr)


def _existing_pairing_candidate(
    state: dict[str, object],
) -> PairingCandidate | None:
    chat_id = _state_id(state.get("chat_id"))
    user_id = _state_id(state.get("user_id"))
    if chat_id is None or user_id is None:
        return None
    username = state.get("telegram_username")
    username = (
        None
        if not isinstance(username, str) or not username.strip()
        else username.strip()
    )
    offset = _state_nonnegative_int(state.get("telegram_offset"), 0)
    return PairingCandidate(
        chat_id=chat_id,
        user_id=user_id,
        username=username,
        update_id=max(0, offset - 1),
    )


def _wait_for_pairing_candidate(
    client: TelegramClient,
    *,
    bot_username: str,
) -> tuple[PairingCandidate | None, int, int]:
    """Wait for one matching private /pair message without activating it."""

    try:
        baseline = client.get_updates(
            -1,
            0,
            request_timeout=5,
        )
    except TelegramError as exc:
        _telegram_setup_error("Pairing could not start", exc)
        return None, 0, 1

    offset = next_update_offset(0, baseline)
    pair_code = generate_pair_code()
    pair_hash = hashlib.sha256(
        normalize_pair_code(pair_code).encode("utf-8")
    ).hexdigest()
    print(f"Pairing code: {pair_code}")
    print(f"Send this private message to @{bot_username}: /pair {pair_code}")
    print(
        f"Waiting up to {PAIR_EXPIRY_SECONDS // 60} minutes. "
        "Ctrl-C cancels without changing the existing pairing."
    )

    deadline = time.monotonic() + PAIR_EXPIRY_SECONDS
    rejected = 0
    try:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                print(
                    "Pairing timed out. Nothing was activated. "
                    "Run setup --telegram again for a new code.",
                    file=sys.stderr,
                )
                return None, offset, 2
            poll_seconds = max(
                1,
                min(_GUIDED_PAIR_POLL_SECONDS, int(remaining)),
            )
            try:
                updates = client.get_updates(
                    offset,
                    poll_seconds,
                    request_timeout=_GUIDED_PAIR_REQUEST_SECONDS,
                )
            except TelegramError as exc:
                _telegram_setup_error("Pairing stopped", exc)
                return None, offset, 1
            offset = next_update_offset(offset, updates)
            for update in updates:
                result = inspect_pairing_update(
                    update,
                    code_sha256=pair_hash,
                )
                if result.kind is PairingUpdateKind.REJECT:
                    rejected += 1
                    print(
                        f"Ignored an incorrect pairing attempt "
                        f"({rejected}/{PAIR_MAX_ATTEMPTS})."
                    )
                    if rejected >= PAIR_MAX_ATTEMPTS:
                        print(
                            "Too many incorrect pairing attempts. "
                            "Nothing was activated; run setup --telegram again.",
                            file=sys.stderr,
                        )
                        return None, offset, 2
                elif (
                    result.kind is PairingUpdateKind.MATCH
                    and result.candidate is not None
                ):
                    return result.candidate, offset, 0
    except KeyboardInterrupt:
        print("\nTelegram setup cancelled. Nothing was activated.")
        return None, offset, 130


def _print_guided_telegram_preview(
    config: Config,
    candidate: PairingCandidate,
) -> None:
    account = (
        f"@{clean_text(candidate.username)}"
        if candidate.username
        else "private Telegram account (no username)"
    )
    print(f"Matched private account: {account}")
    for line in telegram_preview_lines(disclosure_preview(config)):
        print(clean_text(line))
    print(
        "Telegram remains read-only: messages cannot become shell commands "
        "or change project configuration."
    )


def _restore_optional_private_text(path: Path, previous: bytes | None) -> None:
    if previous is None:
        with contextlib.suppress(FileNotFoundError):
            path.unlink()
        return
    write_private_text(path, previous.decode("utf-8"))


def _commit_guided_telegram_activation(
    *,
    cfg_path: Path,
    config: Config,
    state_file: Path,
    original_state: dict[str, object],
    token_file: Path,
    token: str,
    bot_id: int,
    candidate: PairingCandidate,
    update_offset: int,
    repair: bool,
) -> int:
    """Persist a confirmed/tested pairing with rollback on local write failure."""

    cfg_before = cfg_path.read_bytes()
    state_before = state_file.read_bytes() if state_file.exists() else None
    token_before = token_file.read_bytes() if token_file.exists() else None

    state = dict(original_state)
    old_candidate = _existing_pairing_candidate(state)
    generation = _state_nonnegative_int(state.get("pairing_generation"), 0)
    generation = (
        max(1, generation + 1)
        if repair or old_candidate is None
        else max(1, generation)
    )
    disclosure_revision = _state_nonnegative_int(
        state.get("disclosure_revision"),
        0,
    )
    previous_offset = _state_nonnegative_int(state.get("telegram_offset"), 0)

    state["chat_id"] = candidate.chat_id
    state["user_id"] = candidate.user_id
    state["telegram_username"] = candidate.username
    state["bot_id"] = bot_id
    state["pairing_generation"] = generation
    state["disclosure_revision"] = disclosure_revision
    state["telegram_offset"] = max(previous_offset, update_offset)
    state.setdefault("journal_positions", {})
    state.pop("pair_code_sha256", None)
    state.pop("pair_created_at", None)
    state.pop("pair_expires_at", None)
    state.pop("pair_attempts", None)

    try:
        write_private_text(token_file, token + "\n")
        write_private_json(state_file, state)
        _enable_schema2_telegram_transport(
            cfg_path,
            config,
            disclosure_revision=disclosure_revision,
        )
    except Exception:
        _restore_optional_private_text(cfg_path, cfg_before)
        _restore_optional_private_text(state_file, state_before)
        _restore_optional_private_text(token_file, token_before)
        print(
            "The Telegram test worked, but local activation could not be saved. "
            "The previous local setup was restored; run setup --telegram again.",
            file=sys.stderr,
        )
        return 1
    return 0


def _setup_telegram_guided(repair: bool) -> int:
    """Guided Telegram setup: pair -> preview -> confirm -> test -> activate."""

    try:
        require_secret_storage_supported()
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    if not sys.stdin.isatty():
        print(
            "Telegram setup needs an interactive terminal. "
            "Run byte-bot setup --telegram in a terminal.",
            file=sys.stderr,
        )
        return 2

    cfg_path = config_path()
    if not cfg_path.exists():
        print(
            "Set up local monitoring first with byte-bot setup, "
            "then add Telegram with byte-bot setup --telegram.",
            file=sys.stderr,
        )
        return 2
    try:
        config = load_config(cfg_path)
    except Exception as exc:
        print(f"Telegram setup cannot read config: {exc}", file=sys.stderr)
        return 2
    if config.schema != 2:
        print(
            "Migrate the config first with byte-bot setup --migrate-config.",
            file=sys.stderr,
        )
        return 2

    print("byte-bot Telegram setup")
    print("1. In Telegram, open @BotFather and create/select your bot.")
    print("2. Copy its bot token. The token entry below is hidden.")
    print("3. byte-bot will validate the bot, then wait for one private pairing message.")
    try:
        token = getpass.getpass("Telegram bot token (hidden): ").strip()
    except (EOFError, KeyboardInterrupt):
        print("\nTelegram setup cancelled. Nothing was activated.")
        return 130
    if not token:
        print("Token must not be empty.", file=sys.stderr)
        return 2
    try:
        client = TelegramClient(token)
        me = client.get_me()
    except (TelegramError, ValueError) as exc:
        _telegram_setup_error("Token validation failed", exc)
        return 2

    bot_id = _state_id(me.get("id") if isinstance(me, dict) else None)
    username = me.get("username") if isinstance(me, dict) else None
    if (
        bot_id is None
        or not isinstance(username, str)
        or not username.strip()
    ):
        print(
            "Token validation failed: Telegram returned an incomplete bot identity.",
            file=sys.stderr,
        )
        return 2
    bot_username = username.strip()
    print(f"Validated bot: @{clean_text(bot_username)}")

    state_file = state_path()
    lock, refused = _acquire_writer_lock(state_file)
    if refused is not None:
        return refused
    assert lock is not None
    with lock:  # type: ignore[operator]
        try:
            config = load_config(cfg_path)
        except Exception as exc:
            print(f"Telegram setup cannot read config: {exc}", file=sys.stderr)
            return 2
        if config.schema != 2:
            print(
                "Config changed while setup was starting; nothing was activated.",
                file=sys.stderr,
            )
            return 1

        state = load_json(
            state_file,
            {"schema": 1, "telegram_offset": 0, "journal_positions": {}},
        )
        stored_bot_id = _state_id(state.get("bot_id"))
        existing = _existing_pairing_candidate(state)
        if existing is not None and not repair:
            if stored_bot_id is None:
                print(
                    "The existing pairing has no verified bot identity. "
                    "Use byte-bot setup --telegram --re-pair to verify it again.",
                    file=sys.stderr,
                )
                return 2
            if stored_bot_id != bot_id:
                print(
                    "This token belongs to a different bot than the current pairing. "
                    "Use byte-bot setup --telegram --re-pair to replace it.",
                    file=sys.stderr,
                )
                return 2

        update_offset = _state_nonnegative_int(state.get("telegram_offset"), 0)
        candidate = None if repair else existing
        if candidate is None:
            candidate, update_offset, code = _wait_for_pairing_candidate(
                client,
                bot_username=bot_username,
            )
            if candidate is None:
                return code
        else:
            print("Existing private pairing found; no new pairing code is needed.")

        _print_guided_telegram_preview(config, candidate)
        try:
            confirmation = input(
                f"Type {_GUIDED_ACTIVATE_PHRASE} to test and activate this account: "
            ).strip()
        except (EOFError, KeyboardInterrupt):
            print("\nTelegram setup cancelled. Existing setup was not changed.")
            return 130
        if confirmation != _GUIDED_ACTIVATE_PHRASE:
            print("Telegram setup cancelled. Existing setup was not changed.")
            return 2

        try:
            client.send_message(candidate.chat_id, _GUIDED_TEST_MESSAGE)
        except TelegramError as exc:
            _telegram_setup_error("Test notification failed", exc)
            print(
                "Nothing new was activated. Check connectivity with "
                "byte-bot doctor --network and retry setup --telegram.",
                file=sys.stderr,
            )
            return 1
        print("Telegram accepted the test message (this is not a read receipt).")

        token_file = configured_token_path(config, cfg_path)
        result = _commit_guided_telegram_activation(
            cfg_path=cfg_path,
            config=config,
            state_file=state_file,
            original_state=state,
            token_file=token_file,
            token=token,
            bot_id=bot_id,
            candidate=candidate,
            update_offset=update_offset,
            repair=repair,
        )
        if result:
            return result
        try:
            client.set_commands()
        except TelegramError as exc:
            _telegram_setup_error("Telegram command menu refresh failed", exc)
            print(
                "Telegram is active; /help still works even if the command menu could not refresh.",
                file=sys.stderr,
            )
        else:
            print("Telegram command menu refreshed.")

    print("Telegram activated for the confirmed private account.")
    print("Run byte-bot doctor --network any time to check the connection.")
    print("Use byte-bot setup --telegram --re-pair if the bot/account changes.")
    return 0


def _setup_locked(repair: bool) -> int:
    cfg_path = bootstrap_config()
    token = getpass.getpass("Telegram bot token: ").strip()
    if not token:
        print("Token must not be empty.", file=sys.stderr)
        return 2
    client = TelegramClient(token)
    try:
        me = client.get_me()
    except TelegramError as exc:
        print(f"Token validation failed: {exc}", file=sys.stderr)
        return 2
    bot_id = me.get("id") if isinstance(me, dict) else None
    if isinstance(bot_id, bool) or not isinstance(bot_id, int):
        print("Token validation failed: invalid bot identity.", file=sys.stderr)
        return 2
    username = me.get("username", "unknown") if isinstance(me, dict) else "unknown"
    state = load_json(state_path(), {"schema": 1, "telegram_offset": 0, "journal_positions": {}})
    stored_bot_id = state.get("bot_id")
    if isinstance(stored_bot_id, bool) or not isinstance(stored_bot_id, int):
        stored_bot_id = None
    has_pairing = state.get("chat_id") is not None
    pairing_generation = state.get("pairing_generation")
    if (
        isinstance(pairing_generation, bool)
        or not isinstance(pairing_generation, int)
        or pairing_generation < 0
    ):
        pairing_generation = 1 if has_pairing else 0
    state["pairing_generation"] = pairing_generation
    disclosure_revision = state.get("disclosure_revision")
    if (
        isinstance(disclosure_revision, bool)
        or not isinstance(disclosure_revision, int)
        or disclosure_revision < 0
    ):
        disclosure_revision = 0
    state["disclosure_revision"] = disclosure_revision

    if (
        has_pairing
        and not repair
        and stored_bot_id is not None
        and stored_bot_id != bot_id
    ):
        print(
            "Bot identity changed. Run setup --re-pair to bind the new bot.",
            file=sys.stderr,
        )
        return 2

    try:
        config = load_config(cfg_path)
    except Exception as exc:
        print(f"Telegram transport setup failed: {exc}", file=sys.stderr)
        return 2
    target_token_file = (
        token_path()
        if config.schema == 1
        else configured_token_path(config, cfg_path)
    )

    if has_pairing and not repair:
        write_private_text(target_token_file, token + "\n")
        state["bot_id"] = bot_id
        state.pop("pair_code_sha256", None)
        state.pop("pair_created_at", None)
        state.pop("pair_expires_at", None)
        state.pop("pair_attempts", None)
        state.setdefault("telegram_offset", 0)
        state.setdefault("journal_positions", {})
        write_private_json(state_path(), state)
        try:
            _enable_schema2_telegram_transport(
                cfg_path,
                config,
                disclosure_revision=disclosure_revision,
            )
        except Exception as exc:
            print(
                "Pairing/token saved but Telegram transport remains disabled: "
                f"{exc}",
                file=sys.stderr,
            )
            return 2
        print(f"Validated @{username}. Existing pairing retained.")
        print(f"Config: {cfg_path}")
        return 0
    if repair:
        state["pairing_generation"] = pairing_generation + 1
        state.pop("chat_id", None)
        state.pop("user_id", None)
        state.pop("telegram_username", None)
    pair_code = generate_pair_code()
    now = time.time()
    state["pair_code_sha256"] = hashlib.sha256(
        normalize_pair_code(pair_code).encode("utf-8")
    ).hexdigest()
    state["pair_created_at"] = now
    state["pair_expires_at"] = now + PAIR_EXPIRY_SECONDS
    state["pair_attempts"] = 0
    state["bot_id"] = bot_id
    state.setdefault("telegram_offset", 0)
    state.setdefault("journal_positions", {})
    write_private_text(target_token_file, token + "\n")
    write_private_json(state_path(), state)
    try:
        _enable_schema2_telegram_transport(
            cfg_path,
            config,
            disclosure_revision=disclosure_revision,
        )
    except Exception as exc:
        print(
            "Pairing/token saved but Telegram transport remains disabled: "
            f"{exc}",
            file=sys.stderr,
        )
        return 2
    print(f"Validated @{username}.")
    print(f"Pairing code: {pair_code}")
    print(f"Send this private message to @{username}: /pair {pair_code}")
    print(f"Config: {cfg_path}")
    return 0


def _doctor(network: bool, *, json_output: bool = False) -> int:
    report = build_doctor_report(
        config_path(),
        state_path(),
        network=network,
    )
    if json_output:
        print(
            json.dumps(
                report.to_dict(),
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
        )
    else:
        for check in report.checks:
            print(f"{check.status.value} {check.code}: {check.summary}")
            if check.facts:
                facts = ", ".join(
                    f"{key}={value}"
                    for key, value in check.facts
                )
                print(f"  {facts}")
        print(f"overall: {report.overall.value}")
    return 1 if report.has_error else 0


def _run() -> int:
    state_file = state_path()
    lock, refused = _acquire_writer_lock(state_file)
    if refused is not None:
        return refused
    assert lock is not None
    with lock:  # type: ignore[operator]
        path = bootstrap_config()
        config = load_config(path)
        client = None
        if telegram_transport_enabled(config):
            token_file = (
                token_path()
                if config.schema == 1
                else configured_token_path(config, path)
            )
            if token_file.exists():
                client = TelegramClient(read_private_token(token_file))
        app = ByteApp(config, client, state_file)
        mode = "Telegram + local" if client is not None else "local-only"
        print(
            f"byte-bot running with {len(config.projects)} project(s) ({mode}).",
            flush=True,
        )
        app.run_forever()
        return 0


def _load_local_snapshot() -> tuple[Config, Snapshot | None]:
    config = load_config(bootstrap_config())
    return config, load_cached_snapshot(state_path())


def _resolve_snapshot_project_id(
    config: Config,
    snapshot: Snapshot,
    selector: str | None,
) -> str | None:
    if selector is None:
        return None
    configured = select_project(config, selector)
    if configured is not None:
        return configured.project_id
    wanted = selector.casefold()
    matches = [
        project.id
        for project in snapshot.projects
        if wanted in {project.id.casefold(), project.label.casefold()}
    ]
    if len(matches) == 1:
        return matches[0]
    raise ValueError(f"Unknown project: {selector}")


def _snapshot_json_view(
    snapshot: Snapshot,
    *,
    kind: str,
    project_id: str | None,
) -> dict[str, object]:
    raw = snapshot_to_dict(snapshot)
    projects = raw["projects"]
    sessions = raw["sessions"]
    blockers = raw["blockers"]
    checks = raw["checks"]
    assert isinstance(projects, list)
    assert isinstance(sessions, list)
    assert isinstance(blockers, list)
    assert isinstance(checks, list)

    if project_id is not None:
        projects = [item for item in projects if item.get("id") == project_id]
        sessions = [item for item in sessions if item.get("project_id") == project_id]
        blockers = [item for item in blockers if item.get("project_id") == project_id]
        checks = [item for item in checks if item.get("project_id") == project_id]

    return {
        "schema_version": raw["schema_version"],
        "generated_at": raw["generated_at"],
        "query": {"kind": kind, "project_id": project_id},
        "machine": raw["machine"],
        "projects": projects,
        "sessions": sessions if kind in {"status", "agents"} else [],
        "blockers": blockers if kind == "status" else [],
        "checks": checks if kind == "status" else [],
        "source_health": raw["source_health"] if kind == "status" else [],
        "errors": raw["errors"],
        "warnings": raw["warnings"],
        "omitted_sessions": raw["omitted_sessions"],
        "omitted_events": raw["omitted_events"],
    }


def _emit_json_view(kind: str, project: str | None = None) -> int:
    config, snapshot = _load_local_snapshot()
    if snapshot is None:
        print("cached snapshot unavailable; run byte-bot run to collect it", file=sys.stderr)
        return 1
    try:
        project_id = _resolve_snapshot_project_id(config, snapshot, project)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    payload = _snapshot_json_view(snapshot, kind=kind, project_id=project_id)
    print(json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
    return 1 if snapshot.errors else 0


def _format_usage_number(value: int | float) -> str:
    if isinstance(value, int):
        return f"{value:,}"
    return f"{value:,.2f}".rstrip("0").rstrip(".")


def _usage_lines(usage: Usage) -> list[str]:
    semantics = " ".join(
        part for part in (usage.scope, usage.mode) if part is not None
    )
    lines = [f"Usage: {semantics or 'scope unavailable'}"]

    tokens: list[str] = []
    if usage.input_tokens is not None:
        tokens.append(f"{_format_usage_number(usage.input_tokens)} input")
    if usage.output_tokens is not None:
        tokens.append(f"{_format_usage_number(usage.output_tokens)} output")
    lines.append("Tokens: " + (" / ".join(tokens) if tokens else "unavailable"))

    if usage.cache_read_tokens is not None or usage.cache_write_tokens is not None:
        cache: list[str] = []
        if usage.cache_read_tokens is not None:
            cache.append(f"{_format_usage_number(usage.cache_read_tokens)} read")
        if usage.cache_write_tokens is not None:
            cache.append(f"{_format_usage_number(usage.cache_write_tokens)} write")
        inclusion = (
            "included in input"
            if usage.cache_in_input is True
            else "separate from input"
            if usage.cache_in_input is False
            else "input overlap unknown"
        )
        lines.append(f"Cache: {' / '.join(cache)} · {inclusion}")

    if usage.reasoning_tokens is not None:
        inclusion = (
            "included in output"
            if usage.reasoning_in_output is True
            else "separate from output"
            if usage.reasoning_in_output is False
            else "output overlap unknown"
        )
        lines.append(
            f"Reasoning: {_format_usage_number(usage.reasoning_tokens)} · {inclusion}"
        )

    if usage.total_tokens is not None:
        lines.append(
            f"Total: {_format_usage_number(usage.total_tokens)} · source-reported"
        )

    if usage.context_percent is None:
        lines.append("Context: unavailable")
    else:
        assert usage.context_used_tokens is not None
        assert usage.context_limit_tokens is not None
        context = (
            f"{_format_usage_number(usage.context_used_tokens)} / "
            f"{_format_usage_number(usage.context_limit_tokens)} "
            f"({usage.context_percent:.1f}%)"
        )
        if usage.context_used_tokens > usage.context_limit_tokens:
            context += " · source reports over limit"
        lines.append("Context: " + context)

    if usage.cost_amount is None:
        lines.append("Cost: unavailable")
    else:
        lines.append(
            "Cost: "
            f"{usage.cost_currency} {_format_usage_number(usage.cost_amount)} · "
            f"{usage.cost_kind} · {usage.scope}"
        )
    return lines


def _render_local_usage(snapshot: Snapshot, project_id: str | None) -> str:
    sessions = [
        item
        for item in snapshot.sessions
        if item.usage is not None
        and (project_id is None or item.project_id == project_id)
    ]
    sessions.sort(key=lambda item: (item.project_id or "", item.observed_at, item.id))
    if not sessions:
        return ""
    project_labels = {item.id: item.label for item in snapshot.projects}
    sections: list[str] = ["Local usage evidence"]
    for index, session in enumerate(sessions, start=1):
        label = project_labels.get(session.project_id or "", session.project_id or "unassociated")
        model = session.usage.model or session.model
        heading = f"{label} · worker {index}"
        if model:
            heading += f" · {model}"
        sections.append("\n".join([heading, *_usage_lines(session.usage)]))
    return "\n\n".join(sections)


def _render_typed_snapshot(kind: str, project: str | None = None) -> str | None:
    config, snapshot = _load_local_snapshot()
    if snapshot is None:
        return None
    project_id = _resolve_snapshot_project_id(config, snapshot, project)
    verb = CachedQueryVerb.STATUS if kind == "status" else CachedQueryVerb.AGENTS
    configured_ids = tuple(item.id for item in snapshot.projects)
    rendered = route_cached_query(
        snapshot,
        verb=verb,
        configured_project_ids=configured_ids,
        project_id=project_id,
        now=datetime.now(UTC),
    ).text
    usage = _render_local_usage(snapshot, project_id)
    return rendered if not usage else f"{rendered}\n\n{usage}"


def _render_local_status(project: str | None = None) -> str:
    typed = _render_typed_snapshot("status", project)
    if typed is not None:
        return typed
    config = load_config(bootstrap_config())
    state_file = state_path()
    try:
        lock = acquire_state_lock(state_file)
    except StateLockedError:
        cache = load_compatibility_cache(state_file)
        return render_cached_status(config, cache, project, now=time.time())
    with lock:
        return render_status(config, project, clip_output=False)


def _render_local_agents(project: str | None = None) -> str:
    typed = _render_typed_snapshot("agents", project)
    if typed is None:
        return "Cached semantic snapshot unavailable. Run byte-bot run to collect it."
    return typed


def _render_local_projects(*, json_output: bool) -> int:
    config, snapshot = _load_local_snapshot()
    if json_output:
        if snapshot is None:
            print("cached snapshot unavailable; run byte-bot run to collect it", file=sys.stderr)
            return 1
        payload = _snapshot_json_view(snapshot, kind="projects", project_id=None)
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
        return 1 if snapshot.errors else 0

    if snapshot is not None:
        raw = snapshot_to_dict(snapshot)
        projects = raw["projects"]
        assert isinstance(projects, list)
        if not projects:
            print("No configured projects.")
            return 0
        for item in projects:
            print(f"{item['id']}\t{item['label']}")
        return 0

    projects = config.projects
    if not projects:
        print("No configured projects.")
        return 0
    for item in projects:
        print(f"{item.project_id}\t{item.name}")
    return 0


def _demo(*, json_output: bool, scenario: str | None) -> int:
    scenarios = select_demo_scenarios(scenario)
    if json_output:
        payload = {
            "synthetic": True,
            "scenarios": [
                {
                    "id": item.scenario_id,
                    "label": item.label,
                    "viewed_at": item.viewed_at.isoformat().replace("+00:00", "Z"),
                    "snapshot": snapshot_to_dict(item.snapshot),
                }
                for item in scenarios
            ],
        }
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
        return 0

    print("byte-bot synthetic demo")
    print("Synthetic data only · no real projects, agents, config, network, or Telegram are read.")
    for item in scenarios:
        configured = tuple(project.id for project in item.snapshot.projects)
        rendered = route_cached_query(
            item.snapshot,
            verb=CachedQueryVerb.STATUS,
            configured_project_ids=configured,
            now=item.viewed_at,
        ).text
        print(f"\n--- {item.label} [{item.scenario_id}] ---")
        print(rendered)
    return 0


def _run_tui(*, demo: bool, reduced_motion: bool, show_mascot: bool, theme: str | None) -> int:
    """Launch the presentation-only TUI from demo or cached typed state."""

    snapshot_loader = None
    cache_error = False
    if demo:
        scenario = dashboard_demo_scenario()
        snapshot = scenario.snapshot
        now = scenario.viewed_at
    else:
        state_file = state_path()

        def snapshot_loader():
            return load_cached_snapshot(state_file)

        try:
            snapshot = snapshot_loader()
        except Exception:
            snapshot = None
            cache_error = True
        now = None

    # Textual stays on the presentation edge; ordinary CLI startup does not import it.
    from byte_bot.tui import run_tui

    show_add_project_button = False
    telegram_configured: bool | None = None
    if not demo:
        try:
            show_add_project_button = len(load_config(config_path()).projects) == 0
        except Exception:
            show_add_project_button = False
        telegram_configured = _telegram_tui_configured()

    resolved_theme = theme or ("mono" if "NO_COLOR" in os.environ else "dark")
    return run_tui(
        snapshot,
        now=now,
        snapshot_loader=snapshot_loader,
        cache_error=cache_error,
        reduced_motion=reduced_motion,
        show_mascot=show_mascot,
        theme=resolved_theme,
        project_adder=None if demo else _add_project_path,
        show_add_project_button=show_add_project_button,
        telegram_configured=telegram_configured,
        telegram_status_loader=None if demo else _telegram_tui_configured,
        telegram_setup=None if demo else _setup_telegram_from_tui,
    )


def _ansi(code: str, text: str) -> str:
    return f"\x1b[{code}m{text}\x1b[0m"


def _style_terminal_status(text: str) -> str:
    text = clean_text(text)
    state_styles = {
        "RUNNING": "32;1",
        "READY": "32;1",
        "RECENT": "36;1",
        "DONE": "32;1",
        "IDLE": "33;1",
        "STALE": "33;1",
        "QUEUED": "35;1",
        "BLOCKED": "31;1",
        "FAILED": "31;1",
        "ERROR": "31;1",
        "SUPERSEDED": "2",
    }

    def paint_states(line: str) -> str:
        for state, code in state_styles.items():
            line = re.sub(
                rf"\b{state}\b", lambda match, code=code: _ansi(code, match.group(0)), line
            )
        return line

    styled: list[str] = []
    for line in text.splitlines():
        if line.startswith("╭─"):
            line = _ansi("36;1", line)
        elif line.startswith("╰") or line.startswith("Visible activity only"):
            line = _ansi("2", line)
        elif re.match(r"^\d{2}:\d{2}:\d{2}\s", line):
            stamp, rest = line[:8], line[8:]
            line = _ansi("2", stamp) + rest
        elif re.match(r"^[•△]\s+(?:M|A|D|R|\?\?)\s", line):
            code = "36" if "??" in line[:8] else "33"
            line = _ansi(code, line)

        line = paint_states(line)
        line = line.replace("next →", _ansi("36;1", "next →"))
        line = re.sub(r"\bByte\b", lambda match: _ansi("35;1", match.group(0)), line)
        styled.append(line)
    return "\n".join(styled)


def _live(project: str | None, interval: float) -> int:
    interval = max(0.25, min(60.0, interval))
    interactive = sys.stdout.isatty() and os.environ.get("TERM", "") != "dumb"
    use_color = interactive and "NO_COLOR" not in os.environ
    first = True
    text: str | None = None
    next_collection = 0.0
    if interactive:
        sys.stdout.write("\x1b[?1049h\x1b[?25l")
        sys.stdout.flush()
    try:
        while True:
            now = time.monotonic()
            if text is None or now >= next_collection:
                text = _render_local_status(project)
                next_collection = now + DEFAULT_LEGACY_INTERVAL_SECONDS
            frame = _style_terminal_status(text) if use_color else clean_text(text)
            if interactive:
                sys.stdout.write("\x1b[H\x1b[2J")
            elif not first:
                sys.stdout.write("\n--- refresh ---\n")
            sys.stdout.write(frame.rstrip() + "\n")
            footer = f"byte-bot live • refresh {interval:g}s • Ctrl-C exit"
            sys.stdout.write("\n" + (_ansi("36;1", footer) if use_color else footer) + "\n")
            sys.stdout.flush()
            first = False
            time.sleep(interval)
    except KeyboardInterrupt:
        return 0
    finally:
        if interactive:
            sys.stdout.write("\x1b[?25h\x1b[?1049l")
            sys.stdout.flush()


def _discover_local(roots: list[str], *, include_processes: bool) -> int:
    root_paths = tuple(
        Path(os.path.abspath(Path(value).expanduser()))
        for value in roots
    )
    try:
        result = discover(
            default_scope(
                root_paths,
                include_processes=include_processes,
            )
        )
    except ValueError as exc:
        print(f"discover: {exc}", file=sys.stderr)
        return 2

    print("byte-bot discovery — read-only hints")
    if not result.candidates:
        print("No candidates found.")
    for candidate in result.candidates:
        state = candidate.state.value.replace("_", " ")
        monitoring = (
            "already monitored"
            if candidate.monitored
            else "not automatically monitored"
        )
        print(f"{clean_text(candidate.label)}: {state} · {monitoring}")
        for item in candidate.evidence:
            print(f"  evidence: {clean_text(item)}")
        if candidate.likely_project is not None:
            print(f"  likely project: {clean_text(candidate.likely_project)}")
        if candidate.capabilities:
            print("  hints: " + ", ".join(candidate.capabilities))
        for item in candidate.would_read:
            print(f"  setup would read: {clean_text(item)}")
    if result.process_note is not None:
        print(f"Processes: {result.process_note}")
    if result.timed_out:
        print("Discovery stopped at its time budget; results are partial.")
    if result.truncated:
        print("Discovery reached its candidate limit; results are partial.")
    print("Nothing was enrolled or changed.")
    return 0


def _current_systemd_preview():
    if not sys.platform.startswith("linux"):
        raise RuntimeError("Linux/WSL user services are the only supported service target")
    cfg_path = config_path()
    config = load_config(cfg_path)
    executable = resolve_console_executable(sys.argv[0])
    token_file = (
        configured_token_path(config, cfg_path)
        if telegram_transport_enabled(config)
        else None
    )
    return generate_systemd_user_unit(
        executable=executable,
        config_file=cfg_path,
        state_file=state_path(),
        config=config,
        token_file=token_file,
    )


def _service_unit(*, validate: bool) -> int:
    """Preview a hardened Linux user unit without installing or starting it."""
    try:
        preview = _current_systemd_preview()
    except Exception as exc:
        print(f"service-unit refused: {exc}", file=sys.stderr)
        return 2

    print(preview.unit, end="")
    for warning in preview.warnings:
        print(f"service-unit warning: {warning}", file=sys.stderr)

    if not validate:
        return 0

    result = validate_systemd_user_unit(preview.unit)
    if not result.available:
        print(f"service-unit validation skipped: {result.detail}", file=sys.stderr)
        return 0
    if result.ok:
        print(f"service-unit validation: {result.detail}", file=sys.stderr)
        return 0
    print(f"service-unit validation failed: {result.detail}", file=sys.stderr)
    return 1


def _print_service_state(state, unit_file: Path) -> None:
    print(f"service file: {unit_file}")
    print(
        "manager: "
        f"load={clean_text(state.load_state)} "
        f"active={clean_text(state.active_state)} "
        f"sub={clean_text(state.sub_state)} "
        f"enabled={clean_text(state.unit_file_state)}"
    )
    print(f"journal: {journal_command()}")
    print(linger_note())


def _service_install() -> int:
    try:
        preview = _current_systemd_preview()
        unit_file = systemd_user_unit_path()
    except Exception as exc:
        print(f"service install refused: {exc}", file=sys.stderr)
        return 2

    print(preview.unit, end="")
    for warning in preview.warnings:
        print(f"service warning: {warning}", file=sys.stderr)

    validation = validate_systemd_user_unit(preview.unit)
    if validation.available and not validation.ok:
        print(f"service install refused: {validation.detail}", file=sys.stderr)
        return 1
    if not validation.available:
        print(f"service validation skipped: {validation.detail}", file=sys.stderr)

    try:
        ensure_user_manager()
    except Exception as exc:
        print(f"service install refused: user manager unavailable: {exc}", file=sys.stderr)
        return 1

    print(f"Install target: {unit_file}")
    if unit_file.exists():
        print("An existing byte-bot user unit will be replaced if it differs.")
    if not sys.stdin.isatty():
        print(
            "service install needs an interactive terminal for local confirmation.",
            file=sys.stderr,
        )
        return 2
    try:
        confirmation = _local_setup_input(
            "Type INSTALL SERVICE to write and enable this user service: "
        ).strip()
    except _LocalSetupCancelled:
        print("Service installation cancelled. Nothing was changed.")
        return 2
    if confirmation != "INSTALL SERVICE":
        print("Service installation cancelled. Nothing was changed.")
        return 2

    try:
        changed = install_unit_file(unit_file, preview.unit)
        daemon_reload()
        enable_service()
        state = read_service_state()
    except Exception as exc:
        print(f"service install failed: {exc}", file=sys.stderr)
        return 1

    print("Service unit installed." if changed else "Service unit already matched.")
    _print_service_state(state, unit_file)
    print("Next: byte-bot service start")
    return 0


def _service_status() -> int:
    if not sys.platform.startswith("linux"):
        print("service is currently supported only on Linux/WSL.", file=sys.stderr)
        return 2
    try:
        unit_file = systemd_user_unit_path()
        state = read_service_state()
    except Exception as exc:
        print(f"service status failed: {exc}", file=sys.stderr)
        return 1
    print("unit file: installed" if unit_file.exists() else "unit file: not installed")
    _print_service_state(state, unit_file)
    return 0


def _service_start() -> int:
    if not sys.platform.startswith("linux"):
        print("service is currently supported only on Linux/WSL.", file=sys.stderr)
        return 2
    try:
        unit_file = systemd_user_unit_path()
        start_service()
        state = read_service_state()
    except Exception as exc:
        print(f"service start failed: {exc}", file=sys.stderr)
        return 1
    print("byte-bot user service start requested.")
    _print_service_state(state, unit_file)
    return 0


def _service_stop() -> int:
    if not sys.platform.startswith("linux"):
        print("service is currently supported only on Linux/WSL.", file=sys.stderr)
        return 2
    try:
        unit_file = systemd_user_unit_path()
        stop_service()
        state = read_service_state()
    except Exception as exc:
        print(f"service stop failed: {exc}", file=sys.stderr)
        return 1
    print("byte-bot user service stop requested.")
    _print_service_state(state, unit_file)
    return 0


def _service_remove() -> int:
    if not sys.platform.startswith("linux"):
        print("service is currently supported only on Linux/WSL.", file=sys.stderr)
        return 2
    try:
        unit_file = systemd_user_unit_path()
    except Exception as exc:
        print(f"service remove refused: {exc}", file=sys.stderr)
        return 2

    if not os.path.lexists(unit_file):
        try:
            daemon_reload()
            state = read_service_state()
        except Exception as exc:
            print(f"service remove failed: {exc}", file=sys.stderr)
            return 1
        print("byte-bot user service was already removed.")
        _print_service_state(state, unit_file)
        return 0

    if not sys.stdin.isatty():
        print(
            "service remove needs an interactive terminal for local confirmation.",
            file=sys.stderr,
        )
        return 2
    try:
        confirmation = _local_setup_input(
            "Type REMOVE SERVICE to stop, disable and remove only byte-bot's unit: "
        ).strip()
    except _LocalSetupCancelled:
        print("Service removal cancelled. Nothing was changed.")
        return 2
    if confirmation != "REMOVE SERVICE":
        print("Service removal cancelled. Nothing was changed.")
        return 2

    try:
        stop_service()
        disable_service()
        remove_unit_file(unit_file)
        daemon_reload()
        state = read_service_state()
    except Exception as exc:
        print(f"service remove failed: {exc}", file=sys.stderr)
        return 1

    print("byte-bot user service removed. Config, state and projects were preserved.")
    _print_service_state(state, unit_file)
    return 0


def _service_lifecycle(action: str) -> int:
    if action == "install":
        return _service_install()
    if action == "start":
        return _service_start()
    if action == "stop":
        return _service_stop()
    if action == "status":
        return _service_status()
    if action == "remove":
        return _service_remove()
    return 2


def _what_byte_can_see() -> None:
    print()
    print("What Byte can see")
    print("  • cached status from sources you explicitly configure")
    print("  • supported agent-session metadata such as state, model and bounded usage")
    print("  • coarse live activity such as thinking, reading files or running a command")
    print("  • verified blockers such as waiting for permission or input")
    print("  • workspace/project grouping when a supported source proves it")
    print()
    print("What Byte does not collect or control")
    print("  • private model reasoning, prompts or transcript bodies")
    print("  • arbitrary shell, filesystem, GitHub, Docker or agent control")
    print("  • Telegram access unless you choose to set it up later")
    print()


def _first_launch() -> int:
    """Minimal first-run entry point."""

    if not sys.stdin.isatty():
        print(
            "byte-bot first launch needs an interactive terminal. "
            "Try byte-bot demo or byte-bot --help.",
            file=sys.stderr,
        )
        return 2

    print("byte-bot")
    print("  /\\\\_/\\\\")
    print(" ( o.o )")
    print("  > ^ <")
    print()
    print("Byte watches your local coding agents.")

    while True:
        print()
        print("[Enter] Set up")
        print("d       Demo")
        print("q       Quit")
        try:
            choice = _local_setup_input("> ").strip().casefold()
        except _LocalSetupCancelled:
            return 0

        if choice in {"", "s", "setup"}:
            return _minimal_local_setup()
        if choice in {"d", "demo"}:
            result = _run_tui(
                demo=True,
                reduced_motion=False,
                show_mascot=True,
                theme=None,
            )
            if result != 0:
                return result
            continue
        if choice in {"q", "quit"}:
            return 0
        print("Choose Enter, d, or q.")


def _installed_version() -> str:
    try:
        return package_version("byte-bot")
    except PackageNotFoundError:
        return "0+unknown"


def _self_update() -> int:
    from byte_bot.updater import UpdateError, find_launcher, update_byte

    before = _installed_version()
    try:
        launcher = find_launcher(sys.argv[0])
        result = update_byte(
            launcher=launcher,
            prefix=Path(sys.prefix),
            before_version=before,
        )
    except (RuntimeError, UpdateError) as exc:
        print(f"Update stopped: {exc}", file=sys.stderr)
        return 1

    if result.changed:
        print(f"Byte updated: {result.before} → {result.after}")
    else:
        print(f"Byte is already up to date ({result.after}).")
    if result.service_restarted:
        print("Byte's user service was restarted.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="byte-bot",
        description="Read-only local agent status and optional Telegram companion.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"byte-bot {_installed_version()}",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    setup = sub.add_parser(
        "setup",
        help="set up local monitoring or optional Telegram",
    )
    setup.add_argument(
        "--telegram",
        action="store_true",
        help="configure or validate the optional Telegram connection",
    )
    setup.add_argument(
        "--re-pair",
        action="store_true",
        help="discard existing chat binding and generate a new pairing code",
    )
    setup.add_argument(
        "--migrate-config",
        action="store_true",
        help="preview and explicitly migrate config schema 1 to schema 2",
    )
    setup.add_argument(
        "--migrate-platform-paths",
        action="store_true",
        help="preview and explicitly move a legacy macOS XDG install to native paths",
    )
    setup.add_argument(
        "--allow-legacy-opaque",
        metavar="PROJECT",
        help="locally confirm cached opaque status/agents disclosure for one project",
    )
    setup.add_argument(
        "--allow-legacy-raw",
        metavar="PROJECT",
        help="locally confirm cached raw journal disclosure for one project",
    )
    discover_parser = sub.add_parser(
        "discover",
        help="show bounded local monitoring candidates without enrolling them",
    )
    discover_parser.add_argument(
        "roots",
        nargs="*",
        metavar="ROOT",
        help="explicit workspace roots to inspect by metadata only",
    )
    discover_parser.add_argument(
        "--processes",
        action="store_true",
        help="request process hints; unsupported builds inspect no process table",
    )
    service_unit = sub.add_parser(
        "service-unit",
        help="preview a hardened Linux user service unit without installing it",
    )
    service_unit.add_argument(
        "--validate",
        action="store_true",
        help="also parse the preview with systemd-analyze when available",
    )
    service = sub.add_parser(
        "service",
        help="manage byte-bot's fixed Linux user service locally",
    )
    service_actions = service.add_subparsers(dest="service_command", required=True)
    for action in ("install", "start", "stop", "status", "remove"):
        service_actions.add_parser(action)
    sub.add_parser("run", help="run the Telegram long-polling bot")
    sub.add_parser("update", help="update Byte to the latest published version")
    doctor = sub.add_parser("doctor", help="read-only local diagnostics")
    doctor.add_argument(
        "--network",
        action="store_true",
        help="also make one Telegram identity check when Telegram is enabled",
    )
    doctor.add_argument(
        "--json",
        action="store_true",
        help="emit one sanitized diagnostic JSON object",
    )
    status = sub.add_parser("status", help="render local project status without Telegram")
    status.add_argument("project", nargs="?")
    status.add_argument("--json", action="store_true", help="emit one typed JSON object")
    status.add_argument("--watch", action="store_true", help="refresh continuously")
    status.add_argument("--interval", type=float, default=2.0, help="refresh interval in seconds")
    agents = sub.add_parser("agents", help="list cached typed agent sessions")
    agents.add_argument("project", nargs="?")
    agents.add_argument("--json", action="store_true", help="emit one typed JSON object")
    projects = sub.add_parser("projects", help="list configured projects")
    projects.add_argument("--json", action="store_true", help="emit one typed JSON object")
    project = sub.add_parser("project", help="manage local project grouping")
    project_actions = project.add_subparsers(dest="project_command", required=True)
    project_add = project_actions.add_parser("add", help="add a project folder")
    project_add.add_argument(
        "path",
        nargs="?",
        default=".",
        help="project folder; defaults to the current directory",
    )
    demo = sub.add_parser(
        "demo",
        help="show deterministic synthetic status without reading real projects",
    )
    demo.add_argument(
        "--scenario",
        choices=demo_scenario_ids(),
        help="show one synthetic scenario instead of the complete storyboard",
    )
    demo.add_argument("--json", action="store_true", help="emit deterministic demo JSON")
    tui = sub.add_parser("tui", help="open the local terminal dashboard")
    tui.add_argument(
        "--demo",
        action="store_true",
        help="show synthetic demo data without reading real byte-bot state",
    )
    tui.add_argument(
        "--reduced-motion",
        action="store_true",
        help="disable Byte's idle animation",
    )
    tui.add_argument(
        "--no-mascot",
        action="store_true",
        help="hide Byte without removing any status information",
    )
    tui.add_argument(
        "--theme",
        choices=("dark", "light", "mono"),
        help="dashboard theme; defaults to dark, or mono when NO_COLOR is set",
    )
    live = sub.add_parser("live", help="continuously refresh local project status")
    live.add_argument("project", nargs="?")
    live.add_argument("--interval", type=float, default=2.0, help="refresh interval in seconds")
    return parser


def main(argv: list[str] | None = None) -> int:
    try:
        migrate_legacy_opencode_auth()
    except (OSError, RuntimeError, ValueError) as exc:
        print(
            f"Byte could not migrate obsolete OpenCode credential state: {exc}",
            file=sys.stderr,
        )
        return 1

    try:
        migrate_matching_opencode_base_url()
    except (OSError, RuntimeError, ValueError) as exc:
        print(
            f"Byte could not migrate matching OpenCode managed-service config: {exc}",
            file=sys.stderr,
        )
        return 1

    arguments = sys.argv[1:] if argv is None else argv
    if not arguments:
        if config_path().exists():
            try:
                _ensure_background_service()
                _wait_for_snapshot()
            except Exception:
                pass
            return _run_tui(
                demo=False,
                reduced_motion=False,
                show_mascot=True,
                theme=None,
            )
        return _first_launch()
    args = build_parser().parse_args(arguments)
    if args.command == "setup":
        disclosure_change = (
            args.allow_legacy_opaque is not None
            or args.allow_legacy_raw is not None
        )
        if args.migrate_config or args.migrate_platform_paths or disclosure_change:
            if args.telegram or args.re_pair:
                print(
                    "Do not combine Telegram pairing with migration/disclosure changes.",
                    file=sys.stderr,
                )
                return 2
            return _setup(
                False,
                migrate_config=args.migrate_config,
                migrate_platform_paths=args.migrate_platform_paths,
                allow_legacy_opaque=args.allow_legacy_opaque,
                allow_legacy_raw=args.allow_legacy_raw,
            )
        if args.telegram or args.re_pair:
            return _setup_telegram_guided(args.re_pair)
        return _minimal_local_setup()
    if args.command == "discover":
        return _discover_local(
            args.roots,
            include_processes=args.processes,
        )
    if args.command == "service-unit":
        return _service_unit(validate=args.validate)
    if args.command == "service":
        return _service_lifecycle(args.service_command)
    if args.command == "run":
        return _run()
    if args.command == "update":
        return _self_update()
    if args.command == "doctor":
        return _doctor(args.network, json_output=args.json)
    if args.command == "status":
        if args.json and args.watch:
            print("--json cannot be combined with --watch", file=sys.stderr)
            return 2
        if args.json:
            return _emit_json_view("status", args.project)
        if args.watch:
            return _live(args.project, args.interval)
        try:
            print(_render_local_status(args.project))
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        except Exception as exc:
            print(f"status failed: {exc}", file=sys.stderr)
            return 1
        return 0
    if args.command == "agents":
        if args.json:
            return _emit_json_view("agents", args.project)
        try:
            print(_render_local_agents(args.project))
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        except Exception as exc:
            print(f"agents failed: {exc}", file=sys.stderr)
            return 1
        return 0
    if args.command == "projects":
        return _render_local_projects(json_output=args.json)
    if args.command == "project":
        if args.project_command == "add":
            return _project_add(args.path)
        return 2
    if args.command == "demo":
        return _demo(json_output=args.json, scenario=args.scenario)
    if args.command == "tui":
        return _run_tui(
            demo=args.demo,
            reduced_motion=args.reduced_motion,
            show_mascot=not args.no_mascot,
            theme=args.theme,
        )
    if args.command == "live":
        try:
            return _live(args.project, args.interval)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
