"""Safe Linux systemd user-unit generation and optional syntax validation."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from byte_bot.config import Config

_TMP_ROOTS = (Path("/tmp"), Path("/var/tmp"))  # nosec B108: roots are compared, never created


@dataclass(frozen=True)
class SystemdUnitPreview:
    unit: str
    warnings: tuple[str, ...]


@dataclass(frozen=True)
class SystemdValidation:
    available: bool
    ok: bool | None
    detail: str


def _absolute_safe_path(value: Path | str, field: str) -> Path:
    path = Path(value)
    if not path.is_absolute():
        raise ValueError(f"{field} must be an absolute path")
    text = str(path)
    if "\x00" in text or "\n" in text or "\r" in text:
        raise ValueError(f"{field} contains an unsupported control character")
    return path


def _systemd_quote(value: str) -> str:
    """Quote one systemd word while preserving literal user path characters."""
    if "\x00" in value or "\n" in value or "\r" in value:
        raise ValueError("systemd value contains an unsupported control character")
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\t", "\\t")
        .replace("%", "%%")
    )
    return f'"{escaped}"'


def _under_private_tmp(path: Path) -> bool:
    candidate = path.resolve(strict=False)
    return any(
        candidate == root or candidate.is_relative_to(root)
        for root in _TMP_ROOTS
    )


def _source_paths(config: Config) -> tuple[tuple[str, Path], ...]:
    found: list[tuple[str, Path]] = []
    for source in config.sources:
        for path in (source.path, source.journal, source.password_file):
            if path is not None:
                found.append((source.source_id, Path(path)))
    for project in config.projects:
        if project.journal is not None:
            found.append((f"project:{project.project_id}", Path(project.journal)))
    return tuple(found)


def source_visibility_warnings(config: Config) -> tuple[str, ...]:
    """Explain selected source paths that the service cannot safely observe."""
    warnings: set[str] = set()
    for source_id, path in _source_paths(config):
        if _under_private_tmp(path):
            warnings.add(
                f"{source_id} reads {path}, but PrivateTmp=yes hides host /tmp and "
                "/var/tmp. Move the observed file or run byte-bot in the "
                "foreground; the generator will not disable PrivateTmp."
            )
            continue
        if path.exists() and not os.access(path, os.R_OK):
            warnings.add(
                f"{source_id} reads {path}, but that path is not readable by the "
                "current user. Fix source permissions or run byte-bot in the "
                "foreground with an account that can read it."
            )
    return tuple(sorted(warnings))


def generate_systemd_user_unit(
    *,
    executable: Path,
    config_file: Path,
    state_file: Path,
    config: Config,
    token_file: Path | None = None,
) -> SystemdUnitPreview:
    """Generate a hardened preview only; never install, enable or start anything."""
    executable = _absolute_safe_path(executable, "executable")
    config_file = _absolute_safe_path(config_file, "config_file")
    state_file = _absolute_safe_path(state_file, "state_file")
    state_dir = state_file.parent
    if token_file is not None:
        token_file = _absolute_safe_path(token_file, "token_file")

    for label, path in (
        ("executable", executable),
        ("config_file", config_file),
        ("state_file", state_file),
    ):
        if _under_private_tmp(path):
            raise ValueError(
                f"{label} cannot live under /tmp or /var/tmp while PrivateTmp=yes"
            )
    if token_file is not None and _under_private_tmp(token_file):
        raise ValueError(
            "token_file cannot live under /tmp or /var/tmp while PrivateTmp=yes"
        )

    environment = [
        _systemd_quote(f"BYTE_BOT_CONFIG={config_file}"),
        _systemd_quote(f"BYTE_BOT_STATE={state_file}"),
        _systemd_quote("PYTHONDONTWRITEBYTECODE=1"),
    ]
    if token_file is not None:
        environment.append(_systemd_quote(f"BYTE_BOT_TOKEN_FILE={token_file}"))

    lines = [
        "[Unit]",
        "Description=byte-bot developer status companion",
        "After=network-online.target",
        "Wants=network-online.target",
        "",
        "[Service]",
        "Type=simple",
        f"ExecStart=:{_systemd_quote(str(executable))} run",
        *[f"Environment={value}" for value in environment],
        "WorkingDirectory=%h",
        "Restart=on-failure",
        "RestartSec=5",
        "UMask=0077",
        "NoNewPrivileges=yes",
        "PrivateTmp=yes",
        "ProtectSystem=strict",
        "ProtectHome=read-only",
        f"ReadWritePaths={_systemd_quote(str(state_dir))}",
        "StandardOutput=journal",
        "StandardError=journal",
        "",
        "[Install]",
        "WantedBy=default.target",
        "",
    ]
    return SystemdUnitPreview(
        unit="\n".join(lines),
        warnings=source_visibility_warnings(config),
    )


def resolve_console_executable(argv0: str | None = None) -> Path:
    """Resolve the installed console script without assuming a checkout path."""
    argv0 = argv0 or ""
    if argv0:
        candidate = Path(argv0)
        if candidate.name == "byte-bot":
            if candidate.is_absolute() or candidate.parent != Path("."):
                resolved = candidate.resolve(strict=False)
                if resolved.is_file() and os.access(resolved, os.X_OK):
                    return resolved
            found = shutil.which(argv0)
            if found:
                return Path(found).resolve()
    for name in ("byte-bot",):
        found = shutil.which(name)
        if found:
            return Path(found).resolve()
    raise RuntimeError(
        "cannot resolve the installed byte-bot executable from PATH"
    )


def validate_systemd_user_unit(
    unit: str,
    *,
    timeout_seconds: float = 5.0,
) -> SystemdValidation:
    """Parse a generated unit with systemd-analyze when the host provides it."""
    analyzer = shutil.which("systemd-analyze")
    if analyzer is None:
        return SystemdValidation(
            available=False,
            ok=None,
            detail="systemd-analyze is not installed; validation was skipped",
        )
    try:
        with tempfile.TemporaryDirectory(prefix="byte-bot-unit-") as tmp:
            unit_path = Path(tmp) / "byte-bot.service"
            unit_path.write_text(unit, encoding="utf-8")
            result = subprocess.run(
                [analyzer, "verify", str(unit_path)],
                shell=False,
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
                check=False,
            )
    except subprocess.TimeoutExpired:
        return SystemdValidation(
            available=True,
            ok=False,
            detail="systemd-analyze validation timed out",
        )
    detail = (result.stderr or result.stdout).strip()
    if result.returncode == 0:
        return SystemdValidation(
            available=True,
            ok=True,
            detail="systemd-analyze accepted the generated unit",
        )
    return SystemdValidation(
        available=True,
        ok=False,
        detail=detail or f"systemd-analyze exited {result.returncode}",
    )
