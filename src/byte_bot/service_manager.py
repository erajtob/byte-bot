"""Bounded local lifecycle helpers for byte-bot's one Linux user service."""

from __future__ import annotations

import contextlib
import os
import stat
import subprocess
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

SERVICE_NAME = "byte-bot.service"
SYSTEMCTL_TIMEOUT_SECONDS = 8.0
_MANAGER_OUTPUT_MAX = 16 * 1024


class ServiceManagerError(RuntimeError):
    """A bounded local service-manager operation failed."""


@dataclass(frozen=True)
class ServiceState:
    load_state: str
    active_state: str
    sub_state: str
    unit_file_state: str


def systemd_user_unit_path(
    *,
    home: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    home = Path.home() if home is None else Path(home)
    env = os.environ if env is None else env
    root = Path(env.get("XDG_CONFIG_HOME", home / ".config"))
    if not root.is_absolute():
        raise ValueError("XDG_CONFIG_HOME must be absolute for service management")
    return root / "systemd" / "user" / SERVICE_NAME


def journal_command() -> str:
    return f"journalctl --user -u {SERVICE_NAME}"


def linger_note() -> str:
    return (
        "Logout persistence depends on your user manager. byte-bot never enables "
        "linger or uses sudo; check your distro/session policy and, if needed, ask an "
        "administrator about loginctl enable-linger."
    )


def _safe_text(value: str) -> str:
    cleaned = "".join(char if 32 <= ord(char) < 127 or ord(char) >= 160 else " " for char in value)
    return cleaned[:_MANAGER_OUTPUT_MAX].strip()


def _systemctl_environment(
    *,
    env: Mapping[str, str] | None = None,
    runtime_root: Path | None = None,
    uid: int | None = None,
) -> dict[str, str]:
    """Return a safe same-user environment for systemctl --user.

    Some login/sudo shells omit the usual user-bus variables even while the
    same user's systemd manager is alive. Recover only the conventional
    /run/user/<uid>/bus path after validating ownership and file types.
    """

    source = os.environ if env is None else env
    resolved = dict(source)
    if resolved.get("XDG_RUNTIME_DIR") or resolved.get("DBUS_SESSION_BUS_ADDRESS"):
        return resolved
    if os.name != "posix" or not hasattr(os, "getuid"):
        return resolved

    current_uid = os.getuid() if uid is None else uid
    root = Path("/run/user") if runtime_root is None else Path(runtime_root)
    runtime = root / str(current_uid)
    bus = runtime / "bus"
    try:
        runtime_stat = runtime.lstat()
        bus_stat = bus.lstat()
    except OSError:
        return resolved

    if runtime.is_symlink() or bus.is_symlink():
        return resolved
    if not stat.S_ISDIR(runtime_stat.st_mode):
        return resolved
    if runtime_stat.st_uid != current_uid or runtime_stat.st_mode & 0o022:
        return resolved
    if not stat.S_ISSOCK(bus_stat.st_mode) or bus_stat.st_uid != current_uid:
        return resolved

    resolved["XDG_RUNTIME_DIR"] = str(runtime)
    resolved["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={bus}"
    return resolved


def _systemctl(*args: str) -> subprocess.CompletedProcess[str]:
    argv = ["systemctl", "--user", *args]
    try:
        result = subprocess.run(
            argv,
            shell=False,
            capture_output=True,
            text=True,
            timeout=SYSTEMCTL_TIMEOUT_SECONDS,
            check=False,
            env=_systemctl_environment(),
        )
    except FileNotFoundError as exc:
        raise ServiceManagerError("systemctl is not installed") from exc
    except subprocess.TimeoutExpired as exc:
        raise ServiceManagerError("systemctl --user timed out") from exc

    if len(result.stdout) > _MANAGER_OUTPUT_MAX or len(result.stderr) > _MANAGER_OUTPUT_MAX:
        raise ServiceManagerError("systemctl --user returned unexpectedly large output")
    return result


def _require_success(result: subprocess.CompletedProcess[str], action: str) -> None:
    if result.returncode == 0:
        return
    detail = _safe_text(result.stderr or result.stdout)
    suffix = f": {detail}" if detail else ""
    raise ServiceManagerError(f"systemctl --user {action} failed{suffix}")


def ensure_user_manager() -> None:
    """Fail before mutation when the local systemd user manager is unavailable."""
    _require_success(_systemctl("show", "--property=Version"), "manager preflight")


def daemon_reload() -> None:
    _require_success(_systemctl("daemon-reload"), "daemon-reload")


def enable_service() -> None:
    _require_success(_systemctl("enable", SERVICE_NAME), "enable")


def disable_service() -> None:
    _require_success(_systemctl("disable", SERVICE_NAME), "disable")


def start_service() -> None:
    _require_success(_systemctl("start", SERVICE_NAME), "start")


def stop_service() -> None:
    _require_success(_systemctl("stop", SERVICE_NAME), "stop")


def read_service_state() -> ServiceState:
    result = _systemctl(
        "show",
        SERVICE_NAME,
        "--property=LoadState",
        "--property=ActiveState",
        "--property=SubState",
        "--property=UnitFileState",
    )
    values: dict[str, str] = {}
    for line in result.stdout.splitlines():
        key, sep, value = line.partition("=")
        if sep and key in {"LoadState", "ActiveState", "SubState", "UnitFileState"}:
            values[key] = value.strip()
    if result.returncode != 0 and not values:
        _require_success(result, "show")
    return ServiceState(
        load_state=values.get("LoadState", "unknown"),
        active_state=values.get("ActiveState", "unknown"),
        sub_state=values.get("SubState", "unknown"),
        unit_file_state=values.get("UnitFileState", "unknown"),
    )


def _validate_owned_unit_path(path: Path) -> Path:
    path = Path(path)
    if not path.is_absolute():
        raise ValueError("service unit path must be absolute")
    if (
        path.name != SERVICE_NAME
        or path.parent.name != "user"
        or path.parent.parent.name != "systemd"
    ):
        raise ValueError("refusing to manage any service path except byte-bot.service")
    text = str(path)
    if "\x00" in text or "\n" in text or "\r" in text:
        raise ValueError("service unit path contains an unsupported control character")
    current = Path(path.anchor)
    for part in path.parts[1:]:
        current /= part
        if os.path.lexists(current) and current.is_symlink():
            raise ValueError(f"refusing symlink service path component: {current}")
    return path


def _validate_unit_parent(parent: Path) -> None:
    parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    st = parent.stat()
    if not stat.S_ISDIR(st.st_mode):
        raise ValueError("systemd user unit parent is not a directory")
    if os.name == "posix":
        if st.st_mode & 0o022:
            raise PermissionError(
                "systemd user unit directory must not be writable by group or others"
            )
        geteuid = getattr(os, "geteuid", None)
        if geteuid is not None and st.st_uid != geteuid():
            raise PermissionError("systemd user unit directory must be owned by current user")


def _validate_existing_unit(path: Path) -> None:
    if not os.path.lexists(path):
        return
    st = path.stat()
    if not stat.S_ISREG(st.st_mode):
        raise ValueError("existing byte-bot service unit is not a regular file")
    if os.name == "posix":
        if st.st_mode & 0o022:
            raise PermissionError(
                "existing byte-bot service unit is writable by group or others"
            )
        geteuid = getattr(os, "geteuid", None)
        if geteuid is not None and st.st_uid != geteuid():
            raise PermissionError(
                "existing byte-bot service unit must be owned by current user"
            )


def install_unit_file(path: Path, unit: str) -> bool:
    """Atomically install only byte-bot's fixed user unit. Return changed."""
    path = _validate_owned_unit_path(path)
    _validate_unit_parent(path.parent)
    _validate_existing_unit(path)
    encoded = unit.encode("utf-8")
    if path.exists() and path.read_bytes() == encoded:
        return False

    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{SERVICE_NAME}.",
        dir=path.parent,
    )
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
        path.chmod(0o600)
        if os.name == "posix":
            dir_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp_name)
        raise
    return True


def remove_unit_file(path: Path) -> bool:
    """Remove only byte-bot's fixed user unit. Return whether it existed."""
    path = _validate_owned_unit_path(path)
    if not os.path.lexists(path):
        return False
    _validate_existing_unit(path)
    path.unlink()
    if os.name == "posix":
        dir_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    return True
