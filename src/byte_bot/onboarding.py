"""Pure helpers for guided local-only setup.

This module builds and previews schema-2 configuration in memory. It does not
execute sources, touch Telegram, acquire locks, or write files.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import stat
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from byte_bot.adapters.opencode_http import normalize_loopback_origin
from byte_bot.config import (
    DEFAULT_COLLECTION_SECONDS,
    DEFAULT_LEGACY_INTERVAL_SECONDS,
    DEFAULT_MACHINE_NAME,
    parse_config,
)

CANCEL_WORDS = frozenset({"q", "quit", "cancel"})
DEFAULT_STALE_MULTIPLIER = 3
DEFAULT_OPENCODE_ORIGIN = "http://127.0.0.1:49375"
OPENCODE_SOURCE_ID = "opencode-local"


@dataclass(frozen=True)
class LocalProjectChoice:
    project_id: str
    name: str
    root: Path
    status_command: tuple[str, ...] = ()
    journal: Path | None = None


def empty_schema2_config() -> dict[str, Any]:
    return {
        "schema": 2,
        "machine_name": DEFAULT_MACHINE_NAME,
        "collection_seconds": DEFAULT_COLLECTION_SECONDS,
        "projects": [],
        "sources": [],
        "transports": [],
    }


def is_cancel(value: str) -> bool:
    return value.strip().casefold() in CANCEL_WORDS


def project_name(value: str) -> str:
    text = value.strip()
    if not text:
        raise ValueError("project name must not be empty")
    if any(ord(char) < 32 or ord(char) == 127 for char in text):
        raise ValueError("project name must not contain control characters")
    return text


def suggested_project_id(name: str) -> str:
    text = re.sub(r"[^a-z0-9]+", "-", name.casefold()).strip("-")
    return text or "project"


def project_id(value: str) -> str:
    text = value.strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", text):
        raise ValueError(
            "project id must be 1-128 letters/numbers/dot/dash/underscore"
        )
    return text


def opencode_origin(value: str) -> str:
    return normalize_loopback_origin(value.strip())


def inspect_workspace_root(value: str) -> Path:
    raw = Path(value).expanduser()
    path = Path(os.path.abspath(raw))
    try:
        metadata = path.lstat()
    except FileNotFoundError as exc:
        raise ValueError(f"workspace folder does not exist: {path}") from exc
    except PermissionError as exc:
        raise ValueError(f"workspace folder cannot be inspected: {path}") from exc
    if stat.S_ISLNK(metadata.st_mode):
        raise ValueError("workspace folder must not be a symlink")
    if not stat.S_ISDIR(metadata.st_mode):
        raise ValueError(f"workspace path is not a folder: {path}")
    return path


def inspect_journal_file(value: str) -> Path:
    raw = Path(value).expanduser()
    path = Path(os.path.abspath(raw))
    try:
        metadata = path.lstat()
    except FileNotFoundError as exc:
        raise ValueError(f"journal file does not exist: {path}") from exc
    except PermissionError as exc:
        raise ValueError(f"journal file cannot be inspected: {path}") from exc
    if stat.S_ISLNK(metadata.st_mode):
        raise ValueError("journal file must not be a symlink")
    if not stat.S_ISREG(metadata.st_mode):
        raise ValueError(f"journal path is not a regular file: {path}")
    return path


def parse_exact_argv(value: str) -> tuple[str, ...]:
    try:
        parts = tuple(shlex.split(value, posix=True))
    except ValueError as exc:
        raise ValueError(f"command could not be parsed: {exc}") from exc
    if not parts:
        raise ValueError("command must not be empty")
    for part in parts:
        if not part or "\x00" in part:
            raise ValueError("command arguments must be non-empty and NUL-free")
    return parts


def _casefold_ids(items: list[dict[str, Any]], key: str) -> set[str]:
    values: set[str] = set()
    for item in items:
        value = item.get(key)
        if isinstance(value, str):
            values.add(value.casefold())
    return values


def add_local_project(
    raw_config: dict[str, Any],
    choice: LocalProjectChoice,
) -> dict[str, Any]:
    """Return a validated config with one local project appended."""

    target = deepcopy(raw_config)
    if target.get("schema") != 2:
        raise ValueError("guided local setup requires config schema 2")

    projects = target.get("projects")
    sources = target.get("sources")
    transports = target.get("transports")
    if not isinstance(projects, list) or not isinstance(sources, list):
        raise ValueError("schema-2 projects/sources must be arrays")
    if not isinstance(transports, list):
        raise ValueError("schema-2 transports must be an array")

    if choice.project_id.casefold() in _casefold_ids(projects, "id"):
        raise ValueError(f"project id already exists: {choice.project_id}")
    existing_names = _casefold_ids(projects, "name")
    if choice.name.casefold() in existing_names:
        raise ValueError(f"project name already exists: {choice.name}")

    projects.append(
        {
            "id": choice.project_id,
            "name": choice.name,
            "roots": [str(choice.root)],
        }
    )
    if choice.status_command or choice.journal is not None:
        source_id = f"legacy:{choice.project_id.casefold()}"
        if source_id.casefold() in _casefold_ids(sources, "id"):
            raise ValueError(f"source id already exists: {source_id}")
        source: dict[str, Any] = {
            "id": source_id,
            "adapter": "legacy-command",
            "project_id": choice.project_id,
            "interval_seconds": DEFAULT_LEGACY_INTERVAL_SECONDS,
            "stale_after_seconds": (
                DEFAULT_LEGACY_INTERVAL_SECONDS * DEFAULT_STALE_MULTIPLIER
            ),
        }
        if choice.status_command:
            source["status_command"] = list(choice.status_command)
        if choice.journal is not None:
            source["journal"] = str(choice.journal)
        sources.append(source)

    parse_config(target)
    return target


def add_opencode_source(
    raw_config: dict[str, Any],
    base_url: str | None = None,
) -> dict[str, Any]:
    """Add one machine-level OpenCode observer without contacting the service."""

    target = deepcopy(raw_config)
    if target.get("schema") != 2:
        raise ValueError("guided local setup requires config schema 2")
    sources = target.get("sources")
    if not isinstance(sources, list):
        raise ValueError("schema-2 sources must be an array")
    origin = (
        normalize_loopback_origin(base_url.strip())
        if base_url is not None
        else None
    )
    existing_opencode = [
        source
        for source in sources
        if isinstance(source, dict) and source.get("adapter") == "opencode-http"
    ]
    if existing_opencode:
        if len(existing_opencode) == 1:
            existing_url = existing_opencode[0].get("base_url")
            if origin is None and existing_url is None:
                return target
            if origin is not None and isinstance(existing_url, str):
                try:
                    if normalize_loopback_origin(existing_url) == origin:
                        return target
                except ValueError:
                    pass
        raise ValueError("an OpenCode source is already configured")

    if OPENCODE_SOURCE_ID.casefold() in _casefold_ids(sources, "id"):
        raise ValueError(f"source id already exists: {OPENCODE_SOURCE_ID}")
    source: dict[str, Any] = {
        "id": OPENCODE_SOURCE_ID,
        "adapter": "opencode-http",
        "interval_seconds": DEFAULT_COLLECTION_SECONDS,
        "stale_after_seconds": (
            DEFAULT_COLLECTION_SECONDS * DEFAULT_STALE_MULTIPLIER
        ),
    }
    if origin is not None:
        source["base_url"] = origin
    sources.append(source)
    parse_config(target)
    return target


def preview_local_config(raw_config: dict[str, Any]) -> tuple[str, ...]:
    """Render exact local watch scope without executing any selected source."""

    config = parse_config(raw_config)
    lines: list[str] = ["Local monitoring plan:"]
    machine_sources = [
        source for source in config.sources if source.project_id is None
    ]
    if not config.projects:
        if any(source.adapter == "opencode-http" for source in machine_sources):
            lines.append(
                "  No named projects yet. Unmatched OpenCode sessions appear locally "
                "under Other / unassigned."
            )
        else:
            lines.append("  No projects yet.")
    for source in machine_sources:
        if source.adapter == "opencode-http":
            lines.append("  Machine source: OpenCode (read-only loopback metadata)")
            if source.base_url is None:
                lines.append("    endpoint: automatic managed-service discovery")
            else:
                lines.append(f"    endpoint: {source.base_url}")
            lines.append(f"    check every: {source.interval_seconds:g}s")
    source_map = {
        source.project_id: source
        for source in config.sources
        if source.project_id is not None
    }
    for project in config.projects:
        lines.append(f"  Project: {project.name} [{project.project_id}]")
        for root in project.roots:
            lines.append(f"    folder: {root}")
        source = source_map.get(project.project_id)
        if source is None:
            lines.append("    source: none yet")
            continue
        if source.status_command:
            lines.append(
                "    exact command argv: "
                + json.dumps(list(source.status_command), ensure_ascii=False)
            )
        if source.journal is not None:
            lines.append(f"    journal file: {source.journal}")
        lines.append(f"    check every: {source.interval_seconds:g}s")
    if config.transports:
        lines.append("  Existing messaging settings will be kept unchanged.")
    else:
        lines.append("  Messaging: none (local-only).")
    lines.append(
        "Selected commands are not run during setup; journal contents are not read; "
        "OpenCode is not contacted."
    )
    return tuple(lines)
