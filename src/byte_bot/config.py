from __future__ import annotations

import json
import math
import os
import stat
import sys
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from byte_bot.adapters.codex_exec_jsonl import (
    SUPPORTED_VERSION as CODEX_SUPPORTED_VERSION,
)
from byte_bot.adapters.opencode_http import normalize_loopback_origin
from byte_bot.adapters.opencode_service import (
    OpenCodeServiceDiscoveryError,
    discover_managed_services,
)
from byte_bot.storage import (
    CONFIG_MAX_BYTES,
    remove_private_file,
    validate_private_file,
    write_private_json,
)

SCHEMA_V1 = 1
SCHEMA_V2 = 2
MAX_CONFIG_ITEMS = 100
DEFAULT_MACHINE_NAME = "This machine"
DEFAULT_COLLECTION_SECONDS = 5.0
DEFAULT_POLL_TIMEOUT_SECONDS = 20
DEFAULT_COMMAND_TIMEOUT_SECONDS = 6
DEFAULT_LEGACY_INTERVAL_SECONDS = 30.0

SOURCE_ADAPTERS = frozenset(
    {"structured-file", "legacy-command", "opencode-http", "codex-exec-jsonl"}
)
TRANSPORT_TYPES = frozenset({"telegram"})
STRUCTURED_FORMATS = frozenset({"snapshot-v1", "events-v1"})
TRANSPORT_INCLUDE_FIELDS = frozenset(
    {"project_label", "worker_label", "state", "checks", "blockers", "events"}
)


@dataclass(frozen=True)
class PlatformPaths:
    family: str
    config_file: Path
    state_file: Path
    token_file: Path
    native_config_file: Path
    native_state_file: Path
    native_token_file: Path
    legacy_config_file: Path
    legacy_state_file: Path
    legacy_token_file: Path
    uses_legacy_xdg: bool
    migration_available: bool
    migration_conflict: bool
    secret_storage_supported: bool
    selection_reason: str


def _platform_family(platform: str) -> str:
    if platform == "darwin":
        return "macos"
    if platform.startswith(("win", "cygwin", "msys")):
        return "windows"
    return "linux"


def resolve_platform_paths(
    *,
    platform: str | None = None,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> PlatformPaths:
    """Resolve active/native/legacy paths without creating or modifying files."""
    platform = sys.platform if platform is None else platform
    env = os.environ if env is None else env
    home = Path.home() if home is None else Path(home)
    family = _platform_family(platform)

    legacy_config_root = Path(env.get("XDG_CONFIG_HOME", home / ".config"))
    legacy_state_root = Path(env.get("XDG_STATE_HOME", home / ".local/state"))
    legacy_config_file = legacy_config_root / "byte-bot" / "config.json"
    legacy_state_file = legacy_state_root / "byte-bot" / "state.json"
    legacy_token_file = legacy_config_root / "byte-bot" / "telegram.token"

    if family == "macos":
        base = home / "Library" / "Application Support" / "byte-bot"
        native_config_file = base / "config" / "config.json"
        native_state_file = base / "state" / "state.json"
        native_token_file = base / "config" / "telegram.token"
    elif family == "windows":
        local_app_data = Path(
            env.get("LOCALAPPDATA", home / "AppData" / "Local")
        )
        base = local_app_data / "byte-bot"
        native_config_file = base / "config" / "config.json"
        native_state_file = base / "state" / "state.json"
        native_token_file = base / "config" / "telegram.token"
    else:
        native_config_file = legacy_config_file
        native_state_file = legacy_state_file
        native_token_file = legacy_token_file

    explicit_config = env.get("BYTE_BOT_CONFIG")
    explicit_state = env.get("BYTE_BOT_STATE")
    explicit_token = env.get("BYTE_BOT_TOKEN_FILE")
    xdg_explicit = bool(env.get("XDG_CONFIG_HOME") or env.get("XDG_STATE_HOME"))

    legacy_existing = family != "linux" and os.path.lexists(legacy_config_file)
    uses_legacy_xdg = family == "linux" or xdg_explicit or legacy_existing
    default_config = legacy_config_file if uses_legacy_xdg else native_config_file
    default_state = legacy_state_file if uses_legacy_xdg else native_state_file
    default_token = legacy_token_file if uses_legacy_xdg else native_token_file

    config_file = Path(explicit_config) if explicit_config else default_config
    state_file = Path(explicit_state) if explicit_state else default_state
    token_file = Path(explicit_token) if explicit_token else default_token

    has_explicit_authority = bool(
        explicit_config or explicit_state or explicit_token or xdg_explicit
    )
    migration_conflict = (
        family == "macos"
        and legacy_existing
        and os.path.lexists(native_config_file)
        and not has_explicit_authority
    )
    migration_available = (
        family == "macos"
        and legacy_existing
        and not native_config_file.exists()
        and not has_explicit_authority
    )

    if explicit_config or explicit_state or explicit_token:
        reason = "explicit BYTE_BOT path override"
    elif xdg_explicit:
        reason = "explicit XDG path override"
    elif legacy_existing:
        reason = "existing legacy XDG config"
    else:
        reason = "platform default"

    return PlatformPaths(
        family=family,
        config_file=config_file,
        state_file=state_file,
        token_file=token_file,
        native_config_file=native_config_file,
        native_state_file=native_state_file,
        native_token_file=native_token_file,
        legacy_config_file=legacy_config_file,
        legacy_state_file=legacy_state_file,
        legacy_token_file=legacy_token_file,
        uses_legacy_xdg=uses_legacy_xdg,
        migration_available=migration_available,
        migration_conflict=migration_conflict,
        secret_storage_supported=family != "windows",
        selection_reason=reason,
    )


def config_home() -> Path:
    return resolve_platform_paths().config_file.parent


def state_home() -> Path:
    return resolve_platform_paths().state_file.parent


@dataclass(frozen=True)
class ProjectConfig:
    project_id: str
    name: str
    roots: tuple[str, ...] = ()
    status_command: tuple[str, ...] = ()
    agents_command: tuple[str, ...] = ()
    telegram_status_command: tuple[str, ...] = ()
    telegram_agents_command: tuple[str, ...] = ()
    telegram_notification_command: tuple[str, ...] = ()
    journal: Path | None = None
    notify_contains: tuple[str, ...] = ()
    blocker_contains: tuple[str, ...] = ("blocked", "failed", "failure", "owner.decision")
    command_timeout_seconds: int | None = None
    interval_seconds: float = DEFAULT_LEGACY_INTERVAL_SECONDS


@dataclass(frozen=True)
class LegacyDisclosureConfig:
    opaque_views: bool = False
    raw_log: bool = False


@dataclass(frozen=True)
class SourceConfig:
    source_id: str
    adapter: str
    project_id: str | None = None
    interval_seconds: float = DEFAULT_LEGACY_INTERVAL_SECONDS
    stale_after_seconds: float = DEFAULT_LEGACY_INTERVAL_SECONDS * 3
    path: Path | None = None
    format: str | None = None
    status_command: tuple[str, ...] = ()
    agents_command: tuple[str, ...] = ()
    journal: Path | None = None
    notify_contains: tuple[str, ...] = ()
    blocker_contains: tuple[str, ...] = ("blocked", "failed", "failure", "owner.decision")
    command_timeout_seconds: int = DEFAULT_COMMAND_TIMEOUT_SECONDS
    telegram_status_command: tuple[str, ...] = ()
    telegram_agents_command: tuple[str, ...] = ()
    telegram_notification_command: tuple[str, ...] = ()
    base_url: str | None = None
    request_timeout_seconds: float = 3.0
    source_version: str | None = None


@dataclass(frozen=True)
class TransportConfig:
    transport_id: str
    type: str
    enabled: bool = False
    token_file: str = "telegram.token"
    projects: tuple[str, ...] = ()
    include: tuple[str, ...] = ()
    legacy_disclosure: tuple[tuple[str, LegacyDisclosureConfig], ...] = ()
    disclosure_revision: int = 0
    poll_timeout_seconds: int = DEFAULT_POLL_TIMEOUT_SECONDS

    @property
    def legacy_disclosure_map(self) -> dict[str, LegacyDisclosureConfig]:
        return dict(self.legacy_disclosure)


@dataclass(frozen=True)
class Config:
    projects: tuple[ProjectConfig, ...]
    poll_timeout_seconds: int = DEFAULT_POLL_TIMEOUT_SECONDS
    command_timeout_seconds: int = DEFAULT_COMMAND_TIMEOUT_SECONDS
    schema: int = SCHEMA_V1
    machine_name: str = DEFAULT_MACHINE_NAME
    collection_seconds: float = DEFAULT_COLLECTION_SECONDS
    sources: tuple[SourceConfig, ...] = ()
    transports: tuple[TransportConfig, ...] = ()


def config_path() -> Path:
    return resolve_platform_paths().config_file


def secret_storage_supported() -> bool:
    return resolve_platform_paths().secret_storage_supported


def require_secret_storage_supported() -> None:
    if not secret_storage_supported():
        raise RuntimeError(
            "Telegram secret storage is disabled on Windows until owner-only ACL "
            "support is implemented; use byte-bot in local-only mode."
        )


def token_path() -> Path:
    require_secret_storage_supported()
    return resolve_platform_paths().token_file


def state_path() -> Path:
    return resolve_platform_paths().state_file


V1_TOP_LEVEL_KEYS = {
    "schema",
    "projects",
    "poll_timeout_seconds",
    "command_timeout_seconds",
}
V1_PROJECT_KEYS = {
    "id",
    "name",
    "status_command",
    "agents_command",
    "telegram_status_command",
    "telegram_agents_command",
    "telegram_notification_command",
    "journal",
    "notify_contains",
    "blocker_contains",
    "command_timeout_seconds",
}
V2_TOP_LEVEL_KEYS = {
    "schema",
    "machine_name",
    "collection_seconds",
    "projects",
    "sources",
    "transports",
}
V2_PROJECT_KEYS = {"id", "name", "roots"}
V2_SOURCE_BASE_KEYS = {
    "id",
    "adapter",
    "project_id",
    "interval_seconds",
    "stale_after_seconds",
}
V2_STRUCTURED_SOURCE_KEYS = V2_SOURCE_BASE_KEYS | {"path", "format"}
V2_OPENCODE_SOURCE_KEYS = V2_SOURCE_BASE_KEYS | {
    "base_url",
    "request_timeout_seconds",
}
V2_CODEX_SOURCE_KEYS = V2_SOURCE_BASE_KEYS | {"path", "version"}
V2_LEGACY_SOURCE_KEYS = V2_SOURCE_BASE_KEYS | {
    "status_command",
    "agents_command",
    "journal",
    "notify_contains",
    "blocker_contains",
    "command_timeout_seconds",
    "telegram_status_command",
    "telegram_agents_command",
    "telegram_notification_command",
}
V2_TRANSPORT_KEYS = {
    "id",
    "type",
    "enabled",
    "token_file",
    "projects",
    "include",
    "legacy_disclosure",
    "disclosure_revision",
    "poll_timeout_seconds",
}
V2_DISCLOSURE_KEYS = {"opaque_views", "raw_log"}


def _expect_object(value: Any, field: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{field} must be an object")
    return value


def _reject_unknown_keys(raw: dict[str, Any], allowed: set[str], field: str) -> None:
    unknown = sorted(set(raw) - allowed)
    if unknown:
        raise ValueError(f"{field} contains unknown key: {unknown[0]}")


def _required_text(value: Any, field: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field} must be a string")
    text = value.strip()
    if not text:
        raise ValueError(f"{field} must not be empty")
    if "\x00" in text:
        raise ValueError(f"{field} must not contain NUL")
    if any(ord(char) < 32 and char not in "\t\n\r" for char in text):
        raise ValueError(f"{field} contains control characters")
    return text


def _optional_text(value: Any, field: str) -> str | None:
    if value is None:
        return None
    return _required_text(value, field)


def _structured_source_id(value: Any, field: str) -> str:
    text = _required_text(value, field)
    if len(text) > 128 or any(
        ord(char) < 0x20 or 0x7F <= ord(char) <= 0x9F
        for char in text
    ):
        raise ValueError(f"{field} must be a control-free id <=128 characters")
    return text


def _optional_argv(raw: dict[str, Any], key: str, field: str) -> tuple[str, ...]:
    if key not in raw:
        return ()
    value = raw[key]
    if not isinstance(value, list) or not value:
        raise ValueError(f"{field}.{key} must be a nonempty array")
    return tuple(_required_text(part, f"{field}.{key}[]") for part in value)


def _string_list(
    raw: dict[str, Any],
    key: str,
    field: str,
    *,
    default: tuple[str, ...] = (),
    lower: bool = True,
) -> tuple[str, ...]:
    if key not in raw:
        return default
    value = raw[key]
    if not isinstance(value, list):
        raise ValueError(f"{field}.{key} must be an array")
    if len(value) > MAX_CONFIG_ITEMS:
        raise ValueError(f"{field}.{key} exceeds {MAX_CONFIG_ITEMS} entries")
    parsed = tuple(_required_text(item, f"{field}.{key}[]") for item in value)
    return tuple(item.lower() for item in parsed) if lower else parsed


def _bounded_int(value: Any, field: str, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{field} must be an integer")
    if not minimum <= value <= maximum:
        raise ValueError(f"{field} must be between {minimum} and {maximum}")
    return value


def _bounded_number(value: Any, field: str, minimum: float, maximum: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field} must be a number")
    parsed = float(value)
    if not math.isfinite(parsed) or not minimum <= parsed <= maximum:
        raise ValueError(f"{field} must be between {minimum:g} and {maximum:g}")
    return parsed


def _required_bool(value: Any, field: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{field} must be boolean")
    return value


def _absolute_path(value: Any, field: str) -> Path:
    text = _required_text(value, field)
    path = Path(text).expanduser()
    if not path.is_absolute():
        raise ValueError(f"{field} must be an absolute path")
    return path.resolve(strict=False)


def _absolute_root(value: Any, field: str) -> Path:
    path = _absolute_path(value, field)
    if path.exists() and not path.is_dir():
        raise ValueError(f"{field} must be a directory when it exists")
    return path


def _absolute_file(value: Any, field: str) -> Path:
    path = _absolute_path(value, field)
    if path.exists() and not path.is_file():
        raise ValueError(f"{field} must be a regular file when it exists")
    return path


def _relative_secret_path(value: Any, field: str, *, allow_absolute: bool) -> str:
    text = _required_text(value, field)
    path = Path(text)
    if path.is_absolute():
        if not allow_absolute:
            raise ValueError(f"{field} absolute path requires explicit local confirmation")
        return str(path)
    if any(part == ".." for part in path.parts):
        raise ValueError(f"{field} must stay inside the config directory")
    if not path.parts:
        raise ValueError(f"{field} must not be empty")
    return path.as_posix()


def _validate_unique_ids(items: tuple[Any, ...], *, attr: str, field: str) -> None:
    seen: set[str] = set()
    for item in items:
        value = getattr(item, attr)
        folded = value.casefold()
        if folded in seen:
            raise ValueError(f"{field} ids must be unique ignoring case")
        seen.add(folded)


def _validate_selectors(projects: tuple[ProjectConfig, ...]) -> None:
    owners: dict[str, int] = {}
    for index, project in enumerate(projects):
        for selector in {project.project_id.casefold(), project.name.casefold()}:
            previous = owners.get(selector)
            if previous is not None and previous != index:
                raise ValueError("project ids and names must be unambiguous ignoring case")
            owners[selector] = index


def _v1_project(raw_value: Any, index: int) -> ProjectConfig:
    field = f"projects[{index}]"
    raw = _expect_object(raw_value, field)
    _reject_unknown_keys(raw, V1_PROJECT_KEYS, field)
    if "id" not in raw:
        raise ValueError(f"{field}.id is required")

    project_id = _required_text(raw["id"], f"{field}.id")
    name = _required_text(raw.get("name", project_id), f"{field}.name")
    journal = None
    if "journal" in raw:
        journal_raw = _required_text(raw["journal"], f"{field}.journal")
        journal = Path(journal_raw).expanduser()

    timeout = None
    if "command_timeout_seconds" in raw:
        timeout = _bounded_int(
            raw["command_timeout_seconds"],
            f"{field}.command_timeout_seconds",
            1,
            30,
        )

    return ProjectConfig(
        project_id=project_id,
        name=name,
        status_command=_optional_argv(raw, "status_command", field),
        agents_command=_optional_argv(raw, "agents_command", field),
        telegram_status_command=_optional_argv(raw, "telegram_status_command", field),
        telegram_agents_command=_optional_argv(raw, "telegram_agents_command", field),
        telegram_notification_command=_optional_argv(
            raw, "telegram_notification_command", field
        ),
        journal=journal,
        notify_contains=_string_list(raw, "notify_contains", field),
        blocker_contains=_string_list(
            raw,
            "blocker_contains",
            field,
            default=("blocked", "failed", "failure", "owner.decision"),
        ),
        command_timeout_seconds=timeout,
    )


def _load_v1(raw: dict[str, Any]) -> Config:
    _reject_unknown_keys(raw, V1_TOP_LEVEL_KEYS, "config")
    projects_raw = raw.get("projects", [])
    if not isinstance(projects_raw, list):
        raise ValueError("projects must be a list")
    if len(projects_raw) > MAX_CONFIG_ITEMS:
        raise ValueError("projects exceeds 100 entries")
    projects = tuple(_v1_project(item, index) for index, item in enumerate(projects_raw))
    _validate_selectors(projects)

    poll_timeout = _bounded_int(
        raw.get("poll_timeout_seconds", DEFAULT_POLL_TIMEOUT_SECONDS),
        "poll_timeout_seconds",
        1,
        50,
    )
    command_timeout = _bounded_int(
        raw.get("command_timeout_seconds", DEFAULT_COMMAND_TIMEOUT_SECONDS),
        "command_timeout_seconds",
        1,
        30,
    )
    return Config(
        projects=projects,
        poll_timeout_seconds=poll_timeout,
        command_timeout_seconds=command_timeout,
        schema=SCHEMA_V1,
    )


def _v2_project(raw_value: Any, index: int) -> ProjectConfig:
    field = f"projects[{index}]"
    raw = _expect_object(raw_value, field)
    _reject_unknown_keys(raw, V2_PROJECT_KEYS, field)
    if "id" not in raw:
        raise ValueError(f"{field}.id is required")
    project_id = _required_text(raw["id"], f"{field}.id")
    name = _required_text(raw.get("name", project_id), f"{field}.name")
    roots_raw = raw.get("roots", [])
    if not isinstance(roots_raw, list):
        raise ValueError(f"{field}.roots must be an array")
    if len(roots_raw) > MAX_CONFIG_ITEMS:
        raise ValueError(f"{field}.roots exceeds {MAX_CONFIG_ITEMS} entries")
    roots = tuple(str(_absolute_root(root, f"{field}.roots[]")) for root in roots_raw)
    return ProjectConfig(project_id=project_id, name=name, roots=roots)


def _v2_source(
    raw_value: Any,
    index: int,
    *,
    default_collection: float,
) -> SourceConfig:
    field = f"sources[{index}]"
    raw = _expect_object(raw_value, field)
    adapter = _required_text(raw.get("adapter"), f"{field}.adapter")
    if adapter not in SOURCE_ADAPTERS:
        raise ValueError(f"{field}.adapter is unsupported: {adapter}")
    if adapter == "structured-file":
        allowed = V2_STRUCTURED_SOURCE_KEYS
    elif adapter == "opencode-http":
        allowed = V2_OPENCODE_SOURCE_KEYS
    elif adapter == "codex-exec-jsonl":
        allowed = V2_CODEX_SOURCE_KEYS
    else:
        allowed = V2_LEGACY_SOURCE_KEYS
    _reject_unknown_keys(raw, allowed, field)
    source_id = (
        _structured_source_id(raw.get("id"), f"{field}.id")
        if adapter in {"structured-file", "opencode-http", "codex-exec-jsonl"}
        else _required_text(raw.get("id"), f"{field}.id")
    )
    project_id = _optional_text(raw.get("project_id"), f"{field}.project_id")

    interval = _bounded_number(
        raw.get("interval_seconds", default_collection),
        f"{field}.interval_seconds",
        2,
        3600,
    )
    stale = _bounded_number(
        raw.get("stale_after_seconds", interval * 3),
        f"{field}.stale_after_seconds",
        interval,
        86_400,
    )

    if adapter == "structured-file":
        if "path" not in raw or "format" not in raw:
            raise ValueError(f"{field} structured-file requires path and format")
        source_format = _required_text(raw["format"], f"{field}.format")
        if source_format not in STRUCTURED_FORMATS:
            raise ValueError(f"{field}.format is unsupported: {source_format}")
        return SourceConfig(
            source_id=source_id,
            adapter=adapter,
            project_id=project_id,
            interval_seconds=interval,
            stale_after_seconds=stale,
            path=_absolute_file(raw["path"], f"{field}.path"),
            format=source_format,
        )

    if adapter == "codex-exec-jsonl":
        if project_id is None:
            raise ValueError(f"{field} codex-exec-jsonl requires project_id")
        if "path" not in raw or "version" not in raw:
            raise ValueError(
                f"{field} codex-exec-jsonl requires path and version"
            )
        source_version = _required_text(raw["version"], f"{field}.version")
        if source_version != CODEX_SUPPORTED_VERSION:
            raise ValueError(
                f"{field}.version is unsupported: {source_version}"
            )
        return SourceConfig(
            source_id=source_id,
            adapter=adapter,
            project_id=project_id,
            interval_seconds=interval,
            stale_after_seconds=stale,
            path=_absolute_file(raw["path"], f"{field}.path"),
            source_version=source_version,
        )

    if adapter == "opencode-http":
        base_url = (
            normalize_loopback_origin(
                _required_text(raw["base_url"], f"{field}.base_url")
            )
            if "base_url" in raw
            else None
        )
        request_timeout = _bounded_number(
            raw.get("request_timeout_seconds", 3.0),
            f"{field}.request_timeout_seconds",
            0.1,
            10.0,
        )
        return SourceConfig(
            source_id=source_id,
            adapter=adapter,
            project_id=project_id,
            interval_seconds=interval,
            stale_after_seconds=stale,
            base_url=base_url,
            request_timeout_seconds=request_timeout,
        )

    status_command = _optional_argv(raw, "status_command", field)
    agents_command = _optional_argv(raw, "agents_command", field)
    journal = (
        _absolute_file(raw["journal"], f"{field}.journal")
        if "journal" in raw
        else None
    )
    if not status_command and not agents_command and journal is None:
        raise ValueError(
            f"{field} legacy-command requires status_command, agents_command or journal"
        )
    timeout = _bounded_int(
        raw.get("command_timeout_seconds", DEFAULT_COMMAND_TIMEOUT_SECONDS),
        f"{field}.command_timeout_seconds",
        1,
        30,
    )
    return SourceConfig(
        source_id=source_id,
        adapter=adapter,
        project_id=project_id,
        interval_seconds=interval,
        stale_after_seconds=stale,
        status_command=status_command,
        agents_command=agents_command,
        journal=journal,
        notify_contains=_string_list(raw, "notify_contains", field),
        blocker_contains=_string_list(
            raw,
            "blocker_contains",
            field,
            default=("blocked", "failed", "failure", "owner.decision"),
        ),
        command_timeout_seconds=timeout,
        telegram_status_command=_optional_argv(raw, "telegram_status_command", field),
        telegram_agents_command=_optional_argv(raw, "telegram_agents_command", field),
        telegram_notification_command=_optional_argv(
            raw, "telegram_notification_command", field
        ),
    )


def _v2_transport(
    raw_value: Any,
    index: int,
    *,
    allow_absolute_token_file: bool,
) -> TransportConfig:
    field = f"transports[{index}]"
    raw = _expect_object(raw_value, field)
    _reject_unknown_keys(raw, V2_TRANSPORT_KEYS, field)
    transport_id = _required_text(raw.get("id"), f"{field}.id")
    transport_type = _required_text(raw.get("type"), f"{field}.type")
    if transport_type not in TRANSPORT_TYPES:
        raise ValueError(f"{field}.type is unsupported: {transport_type}")
    enabled = _required_bool(raw.get("enabled", False), f"{field}.enabled")
    token_file = _relative_secret_path(
        raw.get("token_file", "telegram.token"),
        f"{field}.token_file",
        allow_absolute=allow_absolute_token_file,
    )
    projects = _string_list(raw, "projects", field, lower=False)
    if len({value.casefold() for value in projects}) != len(projects):
        raise ValueError(f"{field}.projects contains duplicate project id")
    include = _string_list(raw, "include", field, lower=False)
    if len(set(include)) != len(include):
        raise ValueError(f"{field}.include contains duplicate field")
    unknown_include = sorted(set(include) - TRANSPORT_INCLUDE_FIELDS)
    if unknown_include:
        raise ValueError(
            f"{field}.include contains unsupported field: {unknown_include[0]}"
        )

    disclosure_raw = raw.get("legacy_disclosure", {})
    if not isinstance(disclosure_raw, dict):
        raise ValueError(f"{field}.legacy_disclosure must be an object")
    if len(disclosure_raw) > MAX_CONFIG_ITEMS:
        raise ValueError(f"{field}.legacy_disclosure exceeds 100 entries")
    disclosure: list[tuple[str, LegacyDisclosureConfig]] = []
    for source_id, policy_value in disclosure_raw.items():
        source_key = _required_text(source_id, f"{field}.legacy_disclosure source id")
        policy_field = f"{field}.legacy_disclosure[{source_key}]"
        policy = _expect_object(policy_value, policy_field)
        _reject_unknown_keys(policy, V2_DISCLOSURE_KEYS, policy_field)
        disclosure.append(
            (
                source_key,
                LegacyDisclosureConfig(
                    opaque_views=_required_bool(
                        policy.get("opaque_views", False),
                        f"{policy_field}.opaque_views",
                    ),
                    raw_log=_required_bool(
                        policy.get("raw_log", False),
                        f"{policy_field}.raw_log",
                    ),
                ),
            )
        )

    disclosure_revision = _bounded_int(
        raw.get("disclosure_revision", 0),
        f"{field}.disclosure_revision",
        0,
        2_147_483_647,
    )
    poll_timeout = _bounded_int(
        raw.get("poll_timeout_seconds", DEFAULT_POLL_TIMEOUT_SECONDS),
        f"{field}.poll_timeout_seconds",
        1,
        50,
    )
    return TransportConfig(
        transport_id=transport_id,
        type=transport_type,
        enabled=enabled,
        token_file=token_file,
        projects=projects,
        include=include,
        legacy_disclosure=tuple(sorted(disclosure)),
        disclosure_revision=disclosure_revision,
        poll_timeout_seconds=poll_timeout,
    )


def _project_legacy_sources(
    projects: tuple[ProjectConfig, ...],
    sources: tuple[SourceConfig, ...],
) -> tuple[ProjectConfig, ...]:
    by_id = {project.project_id.casefold(): index for index, project in enumerate(projects)}
    projected = list(projects)
    seen_projects: set[str] = set()
    for source in sources:
        if source.adapter != "legacy-command" or source.project_id is None:
            continue
        folded = source.project_id.casefold()
        index = by_id.get(folded)
        if index is None:
            raise ValueError(
                f"source {source.source_id} references unknown project {source.project_id}"
            )
        if folded in seen_projects:
            raise ValueError(
                "current runtime supports one legacy-command source per project: "
                f"{source.project_id}"
            )
        seen_projects.add(folded)
        base = projected[index]
        projected[index] = replace(
            base,
            status_command=source.status_command,
            agents_command=source.agents_command,
            telegram_status_command=source.telegram_status_command,
            telegram_agents_command=source.telegram_agents_command,
            telegram_notification_command=source.telegram_notification_command,
            journal=source.journal,
            notify_contains=source.notify_contains,
            blocker_contains=source.blocker_contains,
            command_timeout_seconds=source.command_timeout_seconds,
            interval_seconds=source.interval_seconds,
        )
    return tuple(projected)


def _load_v2(
    raw: dict[str, Any],
    *,
    allow_absolute_token_file: bool,
) -> Config:
    _reject_unknown_keys(raw, V2_TOP_LEVEL_KEYS, "config")
    machine_name = _required_text(
        raw.get("machine_name", DEFAULT_MACHINE_NAME),
        "machine_name",
    )
    collection = _bounded_number(
        raw.get("collection_seconds", DEFAULT_COLLECTION_SECONDS),
        "collection_seconds",
        2,
        300,
    )

    projects_raw = raw.get("projects", [])
    sources_raw = raw.get("sources", [])
    transports_raw = raw.get("transports", [])
    for value, field in (
        (projects_raw, "projects"),
        (sources_raw, "sources"),
        (transports_raw, "transports"),
    ):
        if not isinstance(value, list):
            raise ValueError(f"{field} must be an array")
        if len(value) > MAX_CONFIG_ITEMS:
            raise ValueError(f"{field} exceeds {MAX_CONFIG_ITEMS} entries")

    projects = tuple(_v2_project(item, i) for i, item in enumerate(projects_raw))
    _validate_selectors(projects)
    sources = tuple(
        _v2_source(item, i, default_collection=collection)
        for i, item in enumerate(sources_raw)
    )
    transports = tuple(
        _v2_transport(
            item,
            i,
            allow_absolute_token_file=allow_absolute_token_file,
        )
        for i, item in enumerate(transports_raw)
    )
    _validate_unique_ids(sources, attr="source_id", field="source")
    _validate_unique_ids(transports, attr="transport_id", field="transport")
    if sum(1 for transport in transports if transport.type == "telegram") > 1:
        raise ValueError("current runtime supports one Telegram transport")

    project_id_map = {
        project.project_id.casefold(): project.project_id for project in projects
    }
    source_id_map = {
        source.source_id.casefold(): source.source_id for source in sources
    }
    for source in sources:
        if (
            source.project_id is not None
            and source.project_id.casefold() not in project_id_map
        ):
            raise ValueError(
                f"source {source.source_id} references unknown project {source.project_id}"
            )
    for transport in transports:
        for project_id in transport.projects:
            if project_id.casefold() not in project_id_map:
                raise ValueError(
                    f"transport {transport.transport_id} references unknown project {project_id}"
                )
        for source_id in transport.legacy_disclosure_map:
            if source_id.casefold() not in source_id_map:
                raise ValueError(
                    f"transport {transport.transport_id} disclosure references "
                    f"unknown source {source_id}"
                )

    sources = tuple(
        replace(
            source,
            project_id=(
                None
                if source.project_id is None
                else project_id_map[source.project_id.casefold()]
            ),
        )
        for source in sources
    )
    transports = tuple(
        replace(
            transport,
            projects=tuple(
                project_id_map[project_id.casefold()]
                for project_id in transport.projects
            ),
            legacy_disclosure=tuple(
                sorted(
                    (
                        source_id_map[source_id.casefold()],
                        policy,
                    )
                    for source_id, policy in transport.legacy_disclosure
                )
            ),
        )
        for transport in transports
    )

    projected_projects = _project_legacy_sources(projects, sources)
    telegram = next(
        (transport for transport in transports if transport.type == "telegram"),
        None,
    )
    poll_timeout = (
        DEFAULT_POLL_TIMEOUT_SECONDS
        if telegram is None
        else telegram.poll_timeout_seconds
    )
    return Config(
        projects=projected_projects,
        poll_timeout_seconds=poll_timeout,
        command_timeout_seconds=DEFAULT_COMMAND_TIMEOUT_SECONDS,
        schema=SCHEMA_V2,
        machine_name=machine_name,
        collection_seconds=collection,
        sources=sources,
        transports=transports,
    )


def _read_config_object(path: Path) -> dict[str, Any]:
    before = path.lstat()
    if stat.S_ISLNK(before.st_mode):
        raise ValueError(f"refusing symlink config path: {path}")
    if not stat.S_ISREG(before.st_mode):
        raise ValueError("config must be a regular file")
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode):
            raise ValueError("config must be a regular file")
        if (opened.st_dev, opened.st_ino) != (before.st_dev, before.st_ino):
            raise ValueError("config changed while opening")
        if opened.st_size > CONFIG_MAX_BYTES:
            raise ValueError(f"config exceeds {CONFIG_MAX_BYTES} byte limit")
        chunks: list[bytes] = []
        remaining = CONFIG_MAX_BYTES + 1
        while remaining:
            try:
                chunk = os.read(fd, min(64 * 1024, remaining))
            except InterruptedError:
                continue
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
        if len(raw) > CONFIG_MAX_BYTES:
            raise ValueError(f"config exceeds {CONFIG_MAX_BYTES} byte limit")
    finally:
        os.close(fd)
    raw_value = json.loads(raw.decode("utf-8"))
    return _expect_object(raw_value, "config")


LEGACY_OPENCODE_PASSWORD_FILENAME = "opencode.password"


def _legacy_opencode_password_path(config_file: Path) -> Path:
    return Path(config_file).parent / LEGACY_OPENCODE_PASSWORD_FILENAME


def _same_lexical_path(left: Path, right: Path) -> bool:
    return Path(os.path.abspath(left)) == Path(os.path.abspath(right))


def _migrate_legacy_opencode_auth_raw(
    raw: dict[str, Any],
    *,
    config_file: Path,
    allow_absolute_token_file: bool = False,
) -> tuple[dict[str, Any], bool]:
    """Project Byte's obsolete OpenCode credential config into managed V2."""

    if raw.get("schema", SCHEMA_V1) != SCHEMA_V2:
        return raw, False
    sources = raw.get("sources")
    if not isinstance(sources, list):
        return raw, False

    expected = _legacy_opencode_password_path(config_file)
    projected_sources: list[Any] = []
    changed = False
    for index, item in enumerate(sources):
        if not isinstance(item, dict) or item.get("adapter") != "opencode-http":
            projected_sources.append(item)
            continue
        if "password_file" not in item:
            projected_sources.append(item)
            continue

        value = item.get("password_file")
        if not isinstance(value, str) or not value.strip():
            raise ValueError(
                f"sources[{index}].password_file is obsolete and cannot be migrated safely"
            )
        configured = Path(value).expanduser()
        if not configured.is_absolute() or not _same_lexical_path(configured, expected):
            raise ValueError(
                "OpenCode password_file is no longer supported. "
                "Byte will not delete or reuse an external credential file; "
                "remove that legacy setting and use managed OpenCode discovery."
            )

        migrated = dict(item)
        migrated.pop("password_file", None)
        migrated.pop("base_url", None)
        projected_sources.append(migrated)
        changed = True

    if not changed:
        return raw, False

    projected = dict(raw)
    projected["sources"] = projected_sources
    parse_config(
        projected,
        allow_absolute_token_file=allow_absolute_token_file,
    )
    return projected, True


def migrate_legacy_opencode_auth(
    path: Path | None = None,
    *,
    allow_absolute_token_file: bool = False,
) -> bool:
    """Remove Byte's obsolete OpenCode credential config/file once, safely."""

    config_file = config_path() if path is None else Path(path)
    if not config_file.exists():
        return False

    raw = _read_config_object(config_file)
    projected, changed = _migrate_legacy_opencode_auth_raw(
        raw,
        config_file=config_file,
        allow_absolute_token_file=allow_absolute_token_file,
    )
    legacy_secret = _legacy_opencode_password_path(config_file)

    secret_exists = validate_private_file(legacy_secret)
    if changed:
        write_private_json(config_file, projected)
    else:
        # Never delete even an orphaned legacy secret unless the current config
        # is itself valid under the new runtime contract.
        parse_config(
            raw,
            allow_absolute_token_file=allow_absolute_token_file,
        )
    removed = remove_private_file(legacy_secret) if secret_exists else False
    return changed or removed


def migrate_matching_opencode_base_url(
    path: Path | None = None,
    *,
    allow_absolute_token_file: bool = False,
) -> bool:
    """Move a matching explicit OpenCode V2 URL to managed local discovery.

    This is deliberately opportunistic. A fixed loopback URL is removed only
    when a safely validated same-user managed-service registration advertises
    the exact same normalized origin. Explicit V1/custom endpoints remain
    untouched when no matching managed registration is available.
    """

    config_file = config_path() if path is None else Path(path)
    if not config_file.exists():
        return False

    raw = _read_config_object(config_file)
    if raw.get("schema", SCHEMA_V1) != SCHEMA_V2:
        return False
    sources = raw.get("sources")
    if not isinstance(sources, list):
        return False

    candidates = [
        item
        for item in sources
        if isinstance(item, dict)
        and item.get("adapter") == "opencode-http"
        and "password_file" not in item
        and isinstance(item.get("base_url"), str)
    ]
    if not candidates:
        return False

    try:
        endpoints = discover_managed_services()
    except (OpenCodeServiceDiscoveryError, OSError, ValueError):
        return False
    if not endpoints:
        return False

    managed_origins: set[str] = set()
    for endpoint in endpoints:
        try:
            managed_origins.add(normalize_loopback_origin(endpoint.url))
        except ValueError:
            continue
    if not managed_origins:
        return False

    changed = False
    projected_sources: list[Any] = []
    for item in sources:
        if (
            isinstance(item, dict)
            and item.get("adapter") == "opencode-http"
            and "password_file" not in item
            and isinstance(item.get("base_url"), str)
        ):
            try:
                configured_origin = normalize_loopback_origin(item["base_url"])
            except ValueError:
                projected_sources.append(item)
                continue
            if configured_origin in managed_origins:
                migrated = dict(item)
                migrated.pop("base_url", None)
                projected_sources.append(migrated)
                changed = True
                continue
        projected_sources.append(item)

    if not changed:
        return False

    projected = dict(raw)
    projected["sources"] = projected_sources
    parse_config(
        projected,
        allow_absolute_token_file=allow_absolute_token_file,
    )
    write_private_json(config_file, projected)
    return True


def parse_config(
    raw: dict[str, Any],
    *,
    allow_absolute_token_file: bool = False,
) -> Config:
    """Validate an in-memory config object without reading or writing files."""

    schema = raw.get("schema", SCHEMA_V1)
    if isinstance(schema, bool) or not isinstance(schema, int):
        raise ValueError("schema must be an integer")
    if schema == SCHEMA_V1:
        return _load_v1(raw)
    if schema == SCHEMA_V2:
        return _load_v2(
            raw,
            allow_absolute_token_file=allow_absolute_token_file,
        )
    raise ValueError("unsupported config schema")


def load_config(
    path: Path | None = None,
    *,
    allow_absolute_token_file: bool = False,
) -> Config:
    path = config_path() if path is None else path
    migrate_legacy_opencode_auth(
        path,
        allow_absolute_token_file=allow_absolute_token_file,
    )
    return parse_config(
        _read_config_object(path),
        allow_absolute_token_file=allow_absolute_token_file,
    )


def telegram_transport(config: Config) -> TransportConfig | None:
    """Return the single configured Telegram transport, if present."""

    matches = tuple(item for item in config.transports if item.type == "telegram")
    if len(matches) > 1:
        raise ValueError("current runtime supports one Telegram transport")
    return None if not matches else matches[0]


def telegram_transport_enabled(config: Config) -> bool:
    if config.schema == SCHEMA_V1:
        return True
    transport = telegram_transport(config)
    return transport is not None and transport.enabled


def configured_token_path(
    config: Config,
    config_file: Path | None = None,
) -> Path:
    """Resolve token path while preserving explicit environment override precedence."""

    require_secret_storage_supported()
    explicit = os.environ.get("BYTE_BOT_TOKEN_FILE")
    if explicit:
        return Path(explicit)
    if config.schema != SCHEMA_V2:
        return token_path()
    base = (config_path() if config_file is None else Path(config_file)).parent
    transport = telegram_transport(config)
    if transport is None:
        return base / "telegram.token"
    configured = Path(transport.token_file)
    if configured.is_absolute():
        return configured
    base = (config_path() if config_file is None else Path(config_file)).parent
    return base / configured


def bootstrap_config(path: Path | None = None) -> Path:
    path = config_path() if path is None else path
    if path.exists():
        return path
    write_private_json(
        path,
        {
            "schema": SCHEMA_V2,
            "machine_name": DEFAULT_MACHINE_NAME,
            "collection_seconds": DEFAULT_COLLECTION_SECONDS,
            "projects": [],
            "sources": [],
            "transports": [],
        },
    )
    return path
