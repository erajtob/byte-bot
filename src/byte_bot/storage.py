from __future__ import annotations

import contextlib
import errno
import json
import os
import stat as stat_module
import tempfile
from enum import StrEnum
from pathlib import Path
from typing import Any

#: State ceiling per docs/architecture.md (5 MiB) and config ceiling (1 MiB).
STATE_MAX_BYTES = 5 * 1024 * 1024
CONFIG_MAX_BYTES = 1 * 1024 * 1024
#: Small bound for secret token files; tokens are short ASCII lines.
TOKEN_MAX_BYTES = 16 * 1024
#: Writer lock file owned by byte-bot inside its own state directory.
LOCK_FILENAME = "runner.lock"

_WINDOWS_GAP = (
    "state writer lock requires POSIX flock semantics; "
    "Windows is not supported for locked state mutation "
    "(see docs/security.md Windows ACL gate)"
)


class LockProbe(StrEnum):
    ABSENT = "absent"
    FREE = "free"
    HELD = "held"
    UNSUPPORTED = "unsupported"


class StateLockedError(RuntimeError):
    """A competing byte-bot writer already owns the state directory."""


class UnsafePathError(ValueError):
    """A private path is a symlink or otherwise unsafe for mutation."""


class StateCorruptError(ValueError):
    """Private JSON is corrupt and preserved for explicit local repair."""


class StateTooLargeError(ValueError):
    """Private JSON exceeds its bounded size before parsing."""


def state_lock_path(state_file: Path) -> Path:
    """Return the byte-bot-owned lock file for a state file's directory."""
    return Path(state_file).parent / LOCK_FILENAME


def _euid() -> int | None:
    geteuid = getattr(os, "geteuid", None)
    if geteuid is None:
        return None
    try:
        return int(geteuid())
    except OSError:
        return None


def _reject_symlink(path: Path) -> None:
    """Reject any existing symlink component in a private path."""
    absolute = Path(os.path.abspath(path))
    current = Path(absolute.anchor)
    for part in absolute.parts[1:]:
        current /= part
        try:
            if os.path.lexists(current) and os.path.islink(current):
                raise UnsafePathError(
                    f"refusing private path with symlink component: {current}"
                )
        except UnsafePathError:
            raise
        except OSError as exc:
            raise UnsafePathError(
                f"cannot validate private path component {current}: {exc}"
            ) from exc


def ensure_private_dir(path: Path) -> Path:
    """Create/validate a byte-bot-owned private directory (POSIX 0700)."""
    _reject_symlink(path)
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    _reject_symlink(path)
    try:
        st = path.stat()
    except OSError as exc:
        raise PermissionError(f"cannot stat private directory {path}: {exc}") from exc
    if not stat_module.S_ISDIR(st.st_mode):
        raise UnsafePathError(f"private directory path is not a directory: {path}")
    if os.name == "posix":
        if st.st_mode & 0o077:
            raise PermissionError(
                f"private directory {path} must not be readable by group or others"
            )
        euid = _euid()
        if euid is not None and st.st_uid != euid:
            raise PermissionError(f"private directory {path} must be owned by current user")
    return path


def _check_private_file_stat(st: os.stat_result, path: Path) -> None:
    if not stat_module.S_ISREG(st.st_mode):
        raise UnsafePathError(f"private file {path} must be a regular file")
    if os.name != "posix":
        return
    if st.st_mode & 0o077:
        raise PermissionError(
            f"private file {path} must not be readable by group or others"
        )
    euid = _euid()
    if euid is not None and st.st_uid != euid:
        raise PermissionError(f"private file {path} must be owned by current user")


def _validate_existing_for_write(path: Path) -> None:
    if not os.path.lexists(path):
        return
    _reject_symlink(path)
    try:
        st = path.stat()
    except OSError as exc:
        raise PermissionError(f"cannot stat private file {path}: {exc}") from exc
    _check_private_file_stat(st, path)


def validate_private_file(path: Path) -> bool:
    """Validate an existing same-user private regular file without reading it."""

    path = Path(path)
    if not os.path.lexists(path):
        return False
    _reject_symlink(path)
    try:
        st = path.stat()
    except OSError as exc:
        raise PermissionError(f"cannot stat private file {path}: {exc}") from exc
    _check_private_file_stat(st, path)
    return True


def remove_private_file(path: Path) -> bool:
    """Remove an owned private file without following symlinks."""

    path = Path(path)
    if not validate_private_file(path):
        return False
    try:
        os.unlink(path)
    except OSError as exc:
        raise PermissionError(f"cannot remove private file {path}: {exc}") from exc
    _fsync_dir(path.parent)
    return True


def _read_bounded_fd(fd: int, max_bytes: int) -> bytes:
    chunks: list[bytes] = []
    remaining = max_bytes + 1
    while remaining > 0:
        try:
            chunk = os.read(fd, min(64 * 1024, remaining))
        except InterruptedError:
            continue
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    data = b"".join(chunks)
    if len(data) > max_bytes:
        raise StateTooLargeError(
            f"private file exceeds {max_bytes} byte limit; refusing unbounded parse"
        )
    return data


def _open_private_read(path: Path, max_bytes: int) -> bytes:
    _reject_symlink(path)
    try:
        st = path.stat()
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise PermissionError(f"cannot stat private file {path}: {exc}") from exc
    _check_private_file_stat(st, path)
    if st.st_size > max_bytes:
        raise StateTooLargeError(
            f"private file {path} exceeds {max_bytes} byte limit; refusing unbounded parse"
        )
    flags = os.O_RDONLY
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    if os.name == "posix" and nofollow:
        flags |= nofollow
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.EMLINK):
            raise UnsafePathError(f"refusing symlink private path: {path}") from exc
        raise
    try:
        fresh = os.fstat(fd)
        _check_private_file_stat(fresh, path)
        if fresh.st_size > max_bytes:
            raise StateTooLargeError(
                f"private file {path} exceeds {max_bytes} byte limit; "
                "refusing unbounded parse"
            )
        return _read_bounded_fd(fd, max_bytes)
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)


def _fsync_dir(dir_path: Path) -> None:
    if os.name != "posix":
        return
    try:
        fd = os.open(dir_path, os.O_RDONLY | os.O_DIRECTORY)
    except OSError:
        return
    try:
        os.fsync(fd)
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)


def write_private_text(path: Path, text: str) -> None:
    path = Path(path)
    ensure_private_dir(path.parent)
    _validate_existing_for_write(path)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent, text=True)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
        path.chmod(0o600)
        _fsync_dir(path.parent)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp_name)
        raise


def write_private_json(path: Path, value: dict[str, Any]) -> None:
    write_private_text(path, json.dumps(value, indent=2, sort_keys=True) + "\n")


def load_json(
    path: Path,
    default: dict[str, Any] | None = None,
    *,
    max_bytes: int = STATE_MAX_BYTES,
) -> dict[str, Any]:
    path = Path(path)
    if os.path.islink(path):
        raise UnsafePathError(f"refusing symlink state file: {path}")
    if not os.path.lexists(path):
        return {} if default is None else dict(default)
    if not path.exists():
        # Broken symlink or otherwise unreadable link target: never follow.
        raise UnsafePathError(f"refusing unreadable symlinked state file: {path}")
    try:
        raw = _open_private_read(path, max_bytes)
    except (PermissionError, UnsafePathError, StateTooLargeError):
        raise
    except OSError as exc:
        raise PermissionError(f"cannot read private file {path}: {exc}") from exc
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise StateCorruptError(
            f"{path} is corrupt (invalid UTF-8); preserved for explicit local repair"
        ) from exc
    try:
        value = json.loads(text)
    except json.JSONDecodeError as exc:
        raise StateCorruptError(
            f"{path} is corrupt (invalid JSON); preserved for explicit local repair"
        ) from exc
    if not isinstance(value, dict):
        raise StateCorruptError(
            f"{path} must contain a JSON object; preserved for explicit local repair"
        )
    return value


def read_private_token(path: Path, *, max_bytes: int = TOKEN_MAX_BYTES) -> str:
    path = Path(path)
    try:
        raw = _open_private_read(path, max_bytes)
    except (PermissionError, UnsafePathError, StateTooLargeError):
        raise
    except OSError as exc:
        raise PermissionError(f"cannot read token file {path}: {exc}") from exc
    try:
        token = raw.decode("utf-8").strip()
    except UnicodeDecodeError as exc:
        raise StateCorruptError(f"token file {path} is corrupt; refusing to use") from exc
    if not token:
        raise ValueError(f"token file {path} is empty")
    return token


class StateLock:
    """POSIX OS-released exclusive lock on a byte-bot state directory.

    The lock covers only the byte-bot-owned ``runner.lock`` file, never
    project/agent/journal files. The kernel releases the lock when the owner
    process dies or the fd closes, so no stale-PID deletion is used.
    """

    def __init__(self, lock_path: Path, fd: int) -> None:
        self._lock_path = Path(lock_path)
        self._fd = fd
        self._closed = False

    @property
    def lock_path(self) -> Path:
        return self._lock_path

    @property
    def closed(self) -> bool:
        return self._closed

    def release(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            try:
                import fcntl  # noqa: PLC0415

                with contextlib.suppress(OSError):
                    fcntl.flock(self._fd, fcntl.LOCK_UN)
            except ImportError:
                pass
        finally:
            with contextlib.suppress(OSError):
                os.close(self._fd)

    def __enter__(self) -> StateLock:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.release()

    def __del__(self) -> None:  # pragma: no cover - best effort cleanup
        with contextlib.suppress(Exception):
            self.release()


def probe_state_lock(state_file: Path) -> LockProbe:
    """Inspect writer ownership without creating or modifying the lock file."""

    if os.name != "posix":
        return LockProbe.UNSUPPORTED
    try:
        import fcntl  # noqa: PLC0415
    except ImportError:
        return LockProbe.UNSUPPORTED

    lock_path = state_lock_path(state_file)
    if not os.path.lexists(lock_path):
        return LockProbe.ABSENT
    if os.path.islink(lock_path):
        raise UnsafePathError("refusing symlinked state lock")

    flags = os.O_RDONLY
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    if nofollow:
        flags |= nofollow
    try:
        fd = os.open(lock_path, flags)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.EMLINK):
            raise UnsafePathError("refusing symlinked state lock") from exc
        raise PermissionError("cannot inspect state lock") from exc

    try:
        st = os.fstat(fd)
        if not stat_module.S_ISREG(st.st_mode):
            raise UnsafePathError("state lock is not a regular file")
        euid = _euid()
        if euid is not None and st.st_uid != euid:
            raise PermissionError("state lock is not owned by current user")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                return LockProbe.HELD
            if isinstance(exc, BlockingIOError):
                return LockProbe.HELD
            raise PermissionError("cannot probe state lock") from exc
        else:
            fcntl.flock(fd, fcntl.LOCK_UN)
            return LockProbe.FREE
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)


def acquire_state_lock(state_file: Path) -> StateLock:
    """Acquire the exclusive writer lock for a state file's directory.

    Non-blocking: raises :class:`StateLockedError` with a clear stop-the-runner
    message when a competing runner/setup process owns the lock. The lock is
    OS-released on process death, so a crash is recoverable by reacquiring.
    """
    if os.name != "posix":
        raise RuntimeError(_WINDOWS_GAP)
    try:
        import fcntl  # noqa: PLC0415
    except ImportError as exc:
        raise RuntimeError(_WINDOWS_GAP) from exc
    state_file = Path(state_file)
    state_dir = state_file.parent
    ensure_private_dir(state_dir)
    lock_path = state_lock_path(state_file)
    if os.path.islink(lock_path):
        raise UnsafePathError(f"refusing symlinked lock file: {lock_path}")
    flags = os.O_CREAT | os.O_RDWR
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    if nofollow:
        flags |= nofollow
    try:
        fd = os.open(lock_path, flags, 0o600)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.EMLINK):
            raise UnsafePathError(f"refusing symlinked lock file: {lock_path}") from exc
        raise
    try:
        st = os.fstat(fd)
        if not stat_module.S_ISREG(st.st_mode):
            raise UnsafePathError(f"lock file {lock_path} must be a regular file")
        with contextlib.suppress(OSError):
            os.fchmod(fd, 0o600)
        if os.name == "posix":
            euid = _euid()
            if euid is not None and st.st_uid != euid:
                raise PermissionError(
                    f"lock file {lock_path} must be owned by current user"
                )
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                raise StateLockedError(
                    f"another byte-bot writer owns {state_dir} "
                    f"(lock {lock_path}); stop the runner before "
                    "starting setup/run again"
                ) from exc
            # BlockingIOError is an OSError subclass without errno on some builds.
            if isinstance(exc, BlockingIOError):
                raise StateLockedError(
                    f"another byte-bot writer owns {state_dir} "
                    f"(lock {lock_path}); stop the runner before "
                    "starting setup/run again"
                ) from exc
            raise
    except BaseException:
        with contextlib.suppress(OSError):
            os.close(fd)
        raise
    return StateLock(lock_path, fd)