from __future__ import annotations

import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from byte_bot.service_manager import (
    ServiceManagerError,
    read_service_state,
    start_service,
    stop_service,
)

PROJECT = "byte-bot"
OFFICIAL_INDEX = "https://pypi.org/simple"
UPDATE_TIMEOUT_SECONDS = 300.0
OUTPUT_LIMIT = 64 * 1024
_UNTRUSTED_UV_SOURCE_ENV = (
    "UV_INDEX",
    "UV_INDEX_URL",
    "UV_EXTRA_INDEX_URL",
    "UV_DEFAULT_INDEX",
    "UV_FIND_LINKS",
    "UV_NO_INDEX",
    "UV_INSECURE_HOST",
    "UV_CONFIG_FILE",
    "UV_TOOL_DIR",
    "UV_TOOL_BIN_DIR",
)


class UpdateError(RuntimeError):
    """A bounded self-update could not be completed safely."""


@dataclass(frozen=True)
class UpdateResult:
    before: str
    after: str
    service_restarted: bool

    @property
    def changed(self) -> bool:
        return self.before != self.after


def _is_executable(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


def find_launcher(argv0: str | None = None) -> Path:
    """Find the actual byte-bot launcher path without resolving its uv-tool symlink."""

    raw = argv0 or PROJECT
    candidate = Path(raw).expanduser()
    if candidate.name == PROJECT:
        if candidate.is_absolute() or candidate.parent != Path("."):
            absolute = candidate.absolute()
            if _is_executable(absolute):
                return absolute
        found = shutil.which(raw)
        if found:
            launcher = Path(found).absolute()
            if launcher.name == PROJECT and _is_executable(launcher):
                return launcher

    found = shutil.which(PROJECT)
    if found:
        launcher = Path(found).absolute()
        if launcher.name == PROJECT and _is_executable(launcher):
            return launcher

    raise UpdateError("cannot resolve the running byte-bot launcher")


def find_uv(executable: Path) -> Path:
    """Find the user-local uv that manages Byte without executing project content."""

    sibling = executable.parent / "uv"
    if _is_executable(sibling):
        return sibling.resolve()

    found = shutil.which("uv")
    if found:
        return Path(found).resolve()

    fallback = Path.home() / ".local" / "bin" / "uv"
    if _is_executable(fallback):
        return fallback.resolve()

    raise UpdateError(
        "uv is not available. Re-run the Byte installer to restore the update tool."
    )


def _clean_update_env() -> dict[str, str]:
    env = dict(os.environ)
    for key in _UNTRUSTED_UV_SOURCE_ENV:
        env.pop(key, None)
    return env


def _run(
    argv: list[str],
    *,
    env: dict[str, str],
    timeout: float = UPDATE_TIMEOUT_SECONDS,
) -> subprocess.CompletedProcess[str]:
    try:
        result = subprocess.run(
            argv,
            shell=False,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env=env,
        )
    except FileNotFoundError as exc:
        raise UpdateError(f"update executable is missing: {argv[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise UpdateError("Byte update timed out") from exc

    if len(result.stdout) > OUTPUT_LIMIT or len(result.stderr) > OUTPUT_LIMIT:
        raise UpdateError("Byte update returned unexpectedly large output")
    return result


def _tool_root(uv: Path, *, env: dict[str, str]) -> Path:
    result = _run([str(uv), "tool", "dir", "--no-config"], env=env, timeout=15.0)
    if result.returncode != 0:
        raise UpdateError("could not verify Byte's uv tool installation")
    raw = result.stdout.strip()
    if not raw or "\x00" in raw or "\n" in raw or "\r" in raw:
        raise UpdateError("uv returned an invalid tool directory")
    path = Path(raw).expanduser()
    if not path.is_absolute():
        raise UpdateError("uv returned a non-absolute tool directory")
    return path.resolve(strict=False)


def _require_uv_tool_install(uv: Path, *, prefix: Path, env: dict[str, str]) -> None:
    expected = (_tool_root(uv, env=env) / PROJECT).resolve(strict=False)
    current = prefix.resolve(strict=False)
    if current != expected:
        raise UpdateError(
            "This Byte is not a normal installed copy, so it will not update itself. "
            "If you are running from source, update that checkout instead."
        )


def _read_installed_version(executable: Path, *, env: dict[str, str]) -> str:
    result = _run([str(executable), "--version"], env=env, timeout=20.0)
    if result.returncode != 0:
        raise UpdateError("updated Byte could not report its version")
    prefix = "byte-bot "
    value = result.stdout.strip()
    if not value.startswith(prefix):
        raise UpdateError("updated Byte returned an unexpected version string")
    version = value[len(prefix) :].strip()
    if not version or len(version) > 64:
        raise UpdateError("updated Byte returned an invalid version")
    return version


def _active_service() -> bool:
    if not sys.platform.startswith("linux"):
        return False
    try:
        return read_service_state().active_state == "active"
    except (OSError, ServiceManagerError, ValueError):
        return False


def update_byte(
    *,
    launcher: Path,
    prefix: Path,
    before_version: str,
) -> UpdateResult:
    """Upgrade an installed Byte uv tool from official PyPI and verify the result."""

    launcher = launcher.absolute()
    if launcher.name != PROJECT or not _is_executable(launcher):
        raise UpdateError("cannot resolve the running byte-bot launcher")
    executable = launcher.resolve(strict=False)
    if not _is_executable(executable):
        raise UpdateError("cannot resolve the running byte-bot executable")

    uv = find_uv(executable)
    env = _clean_update_env()
    env["UV_TOOL_BIN_DIR"] = str(launcher.parent.resolve(strict=False))
    _require_uv_tool_install(uv, prefix=prefix, env=env)

    service_was_active = _active_service()
    if service_was_active:
        try:
            stop_service()
        except (OSError, ServiceManagerError, ValueError) as exc:
            raise UpdateError(f"could not stop the Byte service before updating: {exc}") from exc

    update_error: UpdateError | None = None
    after_version = before_version
    try:
        result = _run(
            [
                str(uv),
                "tool",
                "install",
                "--force",
                "--upgrade",
                "--no-config",
                "--default-index",
                OFFICIAL_INDEX,
                PROJECT,
            ],
            env=env,
        )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout).strip()
            if len(detail) > 500:
                detail = detail[:500] + "…"
            suffix = f": {detail}" if detail else ""
            raise UpdateError(f"uv could not update Byte{suffix}")
        if not _is_executable(launcher):
            raise UpdateError("Byte update removed its launcher")
        after_version = _read_installed_version(launcher, env=env)
    except UpdateError as exc:
        update_error = exc

    restart_error: Exception | None = None
    if service_was_active:
        try:
            start_service()
        except (OSError, ServiceManagerError, ValueError) as exc:
            restart_error = exc

    if update_error is not None:
        if restart_error is not None:
            raise UpdateError(
                f"{update_error}; the Byte service also could not be restarted: {restart_error}"
            ) from update_error
        raise update_error
    if restart_error is not None:
        raise UpdateError(
            "Byte was updated but its user service could not be restarted: "
            f"{restart_error}"
        ) from restart_error

    return UpdateResult(
        before=before_version,
        after=after_version,
        service_restarted=service_was_active,
    )
