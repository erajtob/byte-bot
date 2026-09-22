"""Explicit macOS migration from legacy XDG paths to native app paths."""

from __future__ import annotations

import contextlib
import os
from dataclasses import dataclass
from pathlib import Path

from byte_bot.config import (
    PlatformPaths,
    load_config,
    parse_config,
    resolve_platform_paths,
)
from byte_bot.storage import (
    CONFIG_MAX_BYTES,
    load_json,
    read_private_token,
    write_private_json,
    write_private_text,
)

_STATE_FILES = ("state.json", "snapshot.json", "compatibility.json", "consent.json")


@dataclass(frozen=True)
class PlatformMigrationItem:
    label: str
    source: Path
    target: Path
    kind: str


@dataclass(frozen=True)
class PlatformMigrationPlan:
    paths: PlatformPaths
    items: tuple[PlatformMigrationItem, ...]

    def preview_lines(self) -> tuple[str, ...]:
        lines = [
            "byte-bot macOS path migration preview:",
            "Only byte-bot-owned files listed below will move.",
        ]
        lines.extend(
            f"{item.label}: {item.source} -> {item.target}"
            for item in self.items
        )
        lines.extend(
            (
                "No project source, agent, command, network request or unknown file "
                "will be touched.",
                "Old files become private .xdg.bak rollback files only after the "
                "native copies validate.",
            )
        )
        return tuple(lines)


@dataclass(frozen=True)
class PlatformMigrationResult:
    backups: tuple[tuple[str, Path], ...]


def plan_platform_path_migration(
    paths: PlatformPaths | None = None,
) -> PlatformMigrationPlan:
    paths = resolve_platform_paths() if paths is None else paths
    if paths.family != "macos":
        raise ValueError("platform path migration is currently supported only on macOS")
    if paths.migration_conflict:
        raise ValueError(
            "both legacy XDG and native macOS config exist; choose paths explicitly "
            "before migrating"
        )
    if not paths.migration_available:
        raise ValueError(
            "no unambiguous legacy XDG config is available for macOS path migration"
        )

    items: list[PlatformMigrationItem] = [
        PlatformMigrationItem(
            "config",
            paths.legacy_config_file,
            paths.native_config_file,
            "config",
        )
    ]
    if os.path.lexists(paths.legacy_token_file):
        items.append(
            PlatformMigrationItem(
                "Telegram token",
                paths.legacy_token_file,
                paths.native_token_file,
                "token",
            )
        )

    old_state_dir = paths.legacy_state_file.parent
    new_state_dir = paths.native_state_file.parent
    for name in _STATE_FILES:
        source = old_state_dir / name
        if os.path.lexists(source):
            items.append(
                PlatformMigrationItem(
                    name,
                    source,
                    new_state_dir / name,
                    "json",
                )
            )

    for item in items:
        if item.target.exists() or os.path.lexists(item.target):
            raise ValueError(
                f"native migration target already exists for {item.label}"
            )
    return PlatformMigrationPlan(paths=paths, items=tuple(items))


def _backup_path(source: Path) -> Path:
    base = source.with_name(f"{source.name}.xdg.bak")
    if not os.path.lexists(base):
        return base
    for index in range(1, 1000):
        candidate = source.with_name(f"{source.name}.xdg.bak.{index}")
        if not os.path.lexists(candidate):
            return candidate
    raise RuntimeError("too many platform migration backups")
def _read_item(item: PlatformMigrationItem) -> object:
    if item.kind == "config":
        raw = load_json(item.source, max_bytes=CONFIG_MAX_BYTES)
        parse_config(raw)
        return raw
    if item.kind == "token":
        return read_private_token(item.source)
    if item.kind == "json":
        return load_json(item.source)
    raise RuntimeError("unknown platform migration item kind")


def _write_item(item: PlatformMigrationItem, value: object) -> None:
    if item.kind in {"config", "json"}:
        if not isinstance(value, dict):
            raise RuntimeError("platform migration JSON source changed type")
        write_private_json(item.target, value)
        return
    if item.kind == "token":
        if not isinstance(value, str):
            raise RuntimeError("platform migration token source changed type")
        write_private_text(item.target, value + "\n")
        return
    raise RuntimeError("unknown platform migration item kind")


def _validate_target(item: PlatformMigrationItem) -> None:
    if item.kind == "config":
        load_config(item.target)
    elif item.kind == "token":
        read_private_token(item.target)
    elif item.kind == "json":
        load_json(item.target)
    else:  # pragma: no cover - internal exhaustiveness guard
        raise RuntimeError("unknown platform migration item kind")


def _remove_created_targets(items: list[PlatformMigrationItem]) -> None:
    parents: set[Path] = set()
    for item in reversed(items):
        parents.add(item.target.parent)
        with contextlib.suppress(FileNotFoundError):
            item.target.unlink()
    for parent in sorted(parents, key=lambda value: len(value.parts), reverse=True):
        with contextlib.suppress(OSError):
            parent.rmdir()
        with contextlib.suppress(OSError):
            parent.parent.rmdir()


def apply_platform_path_migration(
    plan: PlatformMigrationPlan,
    *,
    confirmed: bool,
) -> PlatformMigrationResult:
    if not confirmed:
        raise ValueError("platform path migration requires explicit confirmation")

    # Re-resolve/plan just before mutation when using the current platform.
    current = plan_platform_path_migration(plan.paths)
    if current != plan:
        raise RuntimeError("platform path migration inputs changed; re-run preview")

    values = [(item, _read_item(item)) for item in plan.items]
    created: list[PlatformMigrationItem] = []
    renamed: list[tuple[PlatformMigrationItem, Path]] = []
    try:
        for item, value in values:
            _write_item(item, value)
            created.append(item)
            _validate_target(item)

        # Keep the legacy config authoritative until every other old file is
        # safely backed up. Config is renamed last so path selection flips once.
        ordered = sorted(
            plan.items,
            key=lambda item: (item.kind == "config", item.label),
        )
        for item in ordered:
            backup = _backup_path(item.source)
            os.replace(item.source, backup)
            renamed.append((item, backup))

        if resolve_platform_paths().config_file != plan.paths.native_config_file:
            # Tests can supply a synthetic path plan; only enforce the live flip
            # when the plan represents the current resolver.
            live_paths = resolve_platform_paths()
            if live_paths.legacy_config_file == plan.paths.legacy_config_file:
                raise RuntimeError("platform path migration did not activate native config")
    except BaseException:
        for item, backup in reversed(renamed):
            with contextlib.suppress(OSError):
                os.replace(backup, item.source)
        _remove_created_targets(created)
        raise

    return PlatformMigrationResult(
        backups=tuple((item.label, backup) for item, backup in renamed)
    )
