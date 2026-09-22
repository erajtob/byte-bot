from __future__ import annotations

import contextlib
import os
import selectors
import signal
import stat as stat_module
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from byte_bot.config import ProjectConfig

#: Combined stdout+stderr cap enforced incrementally while the child is alive.
MAX_COMMAND_OUTPUT_BYTES = 256 * 1024
#: Bound on bytes fed to formatter/input commands over their stdin pipe.
MAX_COMMAND_INPUT_BYTES = 256 * 1024
_CHUNK_BYTES = 32 * 1024

#: Minimal documented child environment. Everything else from the runner,
#: including byte-bot/Telegram secrets, is withheld from children.
_ALLOWED_ENV_VARS = frozenset(
    {
        "PATH",
        "HOME",
        "LANG",
        "LC_ALL",
        "LC_MESSAGES",
        "LANGUAGE",
        "TZ",
        "TERM",
        "TMPDIR",
        "PYTHONIOENCODING",
        "PYTHONUTF8",
        "SYSTEMROOT",
        "WINDIR",
        "PATHEXT",
    }
)


@dataclass(frozen=True)
class CommandResult:
    ok: bool
    text: str
    returncode: int | None = None


def _skip_csi(text: str, index: int) -> int:
    while index < len(text):
        code = ord(text[index])
        if 0x40 <= code <= 0x7E:
            return index + 1
        if text[index] in "\n\t":
            return index
        index += 1
    return index


def _skip_string_control(text: str, index: int, *, bell_terminates: bool) -> int:
    while index < len(text):
        if bell_terminates and text[index] == "\x07":
            return index + 1
        if text[index] == "\x9c":
            return index + 1
        if text[index] == "\x1b" and index + 1 < len(text) and text[index + 1] == "\\":
            return index + 2
        index += 1
    return index


def _skip_escape(text: str, index: int) -> int:
    if index >= len(text):
        return index
    marker = text[index]
    if marker == "[":
        return _skip_csi(text, index + 1)
    if marker == "]":
        return _skip_string_control(text, index + 1, bell_terminates=True)
    if marker in {"P", "X", "^", "_"}:
        return _skip_string_control(text, index + 1, bell_terminates=False)

    cursor = index
    while cursor < len(text) and 0x20 <= ord(text[cursor]) <= 0x2F:
        cursor += 1
    if cursor < len(text) and 0x30 <= ord(text[cursor]) <= 0x7E:
        return cursor + 1
    return index


def clean_text(text: str) -> str:
    """Return terminal-safe text while preserving ordinary Unicode, tabs and newlines."""
    cleaned: list[str] = []
    index = 0
    while index < len(text):
        char = text[index]
        code = ord(char)

        if char == "\x1b":
            index = _skip_escape(text, index + 1)
            continue
        if char == "\x9b":
            index = _skip_csi(text, index + 1)
            continue
        if char == "\x9d":
            index = _skip_string_control(text, index + 1, bell_terminates=True)
            continue
        if char in {"\x90", "\x98", "\x9e", "\x9f"}:
            index = _skip_string_control(text, index + 1, bell_terminates=False)
            continue

        if char in {"\n", "\t"}:
            cleaned.append(char)
        elif code < 0x20 or 0x7F <= code <= 0x9F:
            pass
        else:
            cleaned.append(char)
        index += 1

    return "".join(cleaned).strip()


def _child_env() -> dict[str, str]:
    """Return the minimal allowlisted environment passed to child commands."""
    env: dict[str, str] = {}
    for key in sorted(_ALLOWED_ENV_VARS):
        value = os.environ.get(key)
        if value is not None:
            env[key] = value
    if "PATH" not in env:
        env["PATH"] = os.defpath
    return env


def _encode_input(input_text: str) -> bytes:
    data = input_text.encode("utf-8")
    if len(data) <= MAX_COMMAND_INPUT_BYTES:
        return data
    cut = MAX_COMMAND_INPUT_BYTES
    while cut > 0 and (data[cut] & 0xC0) == 0x80:
        cut -= 1
    return data[:cut]


def _finish_result(returncode: int | None, stdout: bytes, stderr: bytes) -> CommandResult:
    out_text = clean_text(stdout.decode("utf-8", errors="replace"))
    err_text = clean_text(stderr.decode("utf-8", errors="replace"))
    if returncode == 0:
        combined = out_text or "Command completed with no output."
        return CommandResult(True, combined, 0)
    detail = err_text or out_text or "no output"
    return CommandResult(
        False, f"Command failed with exit {returncode}: {detail[:800]}", returncode
    )


def _close_quietly(stream: object) -> None:
    close = getattr(stream, "close", None)
    if close is None:
        return
    with contextlib.suppress(BrokenPipeError, OSError, ValueError):
        close()


def _unregister_quietly(selector: selectors.BaseSelector, stream: object) -> None:
    with contextlib.suppress(KeyError, ValueError):
        selector.unregister(stream)


#: Windows descendant containment (Job Objects) is not implemented.
#: POSIX process-group containment only; Windows children are terminated
#: via the direct-child fallback without any group signalling.
WINDOWS_DESCENDANT_CONTAINMENT_IMPLEMENTED = False

#: Bounded waits for owned-group shutdown: SIGTERM grace, then SIGKILL.
_TERM_GRACE_SECONDS = 0.5
_KILL_WAIT_SECONDS = 2.0


def _posix_session_supported() -> bool:
    """Return True only on POSIX runtimes with process-group signalling."""
    return os.name == "posix" and hasattr(os, "killpg") and hasattr(os, "getpgid")


def _owned_pgid(proc: subprocess.Popen[bytes]) -> int | None:
    """Return the executor-owned pgid, or None when signalling is unsafe.

    The executor launches each POSIX child with ``start_new_session=True``,
    so an owned child is its session/group leader (pgid == pid) and is
    distinct from the caller group. Any other shape means "do not signal a
    group": fall back to the direct child only. Never returns the caller's
    own process group.
    """
    if not _posix_session_supported():
        return None
    pid = getattr(proc, "pid", None)
    if not isinstance(pid, int) or pid <= 0:
        return None
    try:
        pgid = os.getpgid(pid)
    except OSError:
        return None
    if pgid != pid:
        return None
    try:
        own_pgid = os.getpgrp()
    except OSError:
        return None
    if pgid == own_pgid:
        return None
    return pgid


def _stop_child(proc: subprocess.Popen[bytes], pgid: int | None = None) -> None:
    """Bounded shutdown of an executor-owned child (and group, when owned).

    Sends SIGTERM to the owned group (or direct child fallback), waits a
    bounded grace period, escalates to SIGKILL, then always reaps the direct
    child. Never signals arbitrary PIDs or the caller/agent process group:
    group signalling happens only for the validated ``pgid``.
    """
    if pgid is not None and _posix_session_supported():
        with contextlib.suppress(OSError):
            os.killpg(pgid, signal.SIGTERM)
        with contextlib.suppress(subprocess.TimeoutExpired, OSError, ValueError):
            proc.wait(timeout=_TERM_GRACE_SECONDS)
        try:
            os.killpg(pgid, 0)
        except OSError:
            with contextlib.suppress(subprocess.TimeoutExpired, OSError, ValueError):
                proc.wait(timeout=0)
            return
        with contextlib.suppress(OSError):
            os.killpg(pgid, signal.SIGKILL)
        with contextlib.suppress(subprocess.TimeoutExpired, OSError, ValueError):
            proc.wait(timeout=_KILL_WAIT_SECONDS)
        return
    with contextlib.suppress(OSError):
        proc.terminate()
    try:
        proc.wait(timeout=_TERM_GRACE_SECONDS)
        return
    except (subprocess.TimeoutExpired, OSError, ValueError):
        pass
    with contextlib.suppress(OSError):
        proc.kill()
    with contextlib.suppress(subprocess.TimeoutExpired, OSError, ValueError):
        proc.wait(timeout=_KILL_WAIT_SECONDS)


def _run_bounded(
    argv: tuple[str, ...], timeout: float, input_bytes: bytes | None
) -> CommandResult:
    if not argv:
        return CommandResult(False, "No command configured.")
    for part in argv:
        if not isinstance(part, str):
            return CommandResult(False, "Invalid configured command.")
    try:
        deadline_span = float(timeout)
    except (TypeError, ValueError):
        return CommandResult(False, "Invalid configured command timeout.")
    if not deadline_span > 0:
        return CommandResult(False, "Invalid configured command timeout.")
    argv_list = list(argv)
    stdin_config = subprocess.DEVNULL if input_bytes is None else subprocess.PIPE
    popen_kwargs: dict[str, object] = {
        "shell": False,
        "stdin": stdin_config,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "env": _child_env(),
        "cwd": None,
    }
    # POSIX only: each executor-owned command gets its own session/process
    # group so timeout/overflow cleanup can signal exactly that group. The
    # new session never attaches to monitored agent groups or terminals.
    # Windows descendant containment is not implemented (see
    # WINDOWS_DESCENDANT_CONTAINMENT_IMPLEMENTED).
    if _posix_session_supported():
        popen_kwargs["start_new_session"] = True
    try:
        proc = subprocess.Popen(argv_list, **popen_kwargs)  # type: ignore[call-overload]
    except FileNotFoundError:
        safe_prog = clean_text(argv_list[0])[:200] or "unknown"
        return CommandResult(False, f"Configured executable not found: {safe_prog}")
    except OSError as exc:
        detail = clean_text(str(exc))[:200] or "startup failed"
        return CommandResult(False, f"Configured command failed to start: {detail}")
    owned_pgid = _owned_pgid(proc)

    assert proc.stdout is not None and proc.stderr is not None
    for stream in (proc.stdout, proc.stderr):
        os.set_blocking(stream.fileno(), False)
    stdin_write: bytes | None = input_bytes
    stdin_offset = 0
    stdin_file = proc.stdin
    if stdin_file is not None:
        if not stdin_write:
            _close_quietly(stdin_file)
            stdin_file = None
            stdin_write = None
        else:
            os.set_blocking(stdin_file.fileno(), False)

    stdout_chunks = bytearray()
    stderr_chunks = bytearray()
    stdout_eof = False
    stderr_eof = False
    deadline = time.monotonic() + deadline_span
    overflow = False
    timed_out = False
    selector = selectors.DefaultSelector()
    try:
        selector.register(proc.stdout, selectors.EVENT_READ, data="stdout")
        selector.register(proc.stderr, selectors.EVENT_READ, data="stderr")
        if stdin_file is not None:
            selector.register(stdin_file, selectors.EVENT_WRITE, data="stdin")
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            if proc.poll() is not None and stdout_eof and stderr_eof and stdin_file is None:
                break
            events = selector.select(timeout=min(remaining, 0.2))
            if not events:
                if proc.poll() is not None and stdout_eof and stderr_eof and stdin_file is None:
                    break
                continue
            for key, mask in events:
                if key.data == "stdout" and (mask & selectors.EVENT_READ):
                    try:
                        chunk = os.read(proc.stdout.fileno(), _CHUNK_BYTES)
                    except OSError:
                        chunk = b""
                    if chunk:
                        stdout_chunks.extend(chunk)
                    else:
                        stdout_eof = True
                        _unregister_quietly(selector, proc.stdout)
                elif key.data == "stderr" and (mask & selectors.EVENT_READ):
                    try:
                        chunk = os.read(proc.stderr.fileno(), _CHUNK_BYTES)
                    except OSError:
                        chunk = b""
                    if chunk:
                        stderr_chunks.extend(chunk)
                    else:
                        stderr_eof = True
                        _unregister_quietly(selector, proc.stderr)
                elif key.data == "stdin" and stdin_file is not None and stdin_write is not None:
                    try:
                        written = os.write(stdin_file.fileno(), stdin_write[stdin_offset:])
                        stdin_offset += written
                    except BlockingIOError:
                        pass
                    except OSError:
                        stdin_offset = len(stdin_write)
                    if stdin_offset >= len(stdin_write):
                        _unregister_quietly(selector, stdin_file)
                        _close_quietly(stdin_file)
                        stdin_file = None
                        stdin_write = None
            if len(stdout_chunks) + len(stderr_chunks) > MAX_COMMAND_OUTPUT_BYTES:
                overflow = True
                break
    finally:
        selector.close()

    if overflow:
        _stop_child(proc, owned_pgid)
        for stream in (proc.stdout, proc.stderr):
            _close_quietly(stream)
        if stdin_file is not None:
            _close_quietly(stdin_file)
        limit_kib = MAX_COMMAND_OUTPUT_BYTES // 1024
        return CommandResult(False, f"Command output exceeded {limit_kib} KiB limit.")
    if timed_out:
        _stop_child(proc, owned_pgid)
        for stream in (proc.stdout, proc.stderr):
            _close_quietly(stream)
        if stdin_file is not None:
            _close_quietly(stdin_file)
        return CommandResult(False, f"Configured command timed out after {timeout}s.")

    try:
        returncode = proc.wait(timeout=max(0.0, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        _stop_child(proc, owned_pgid)
        for stream in (proc.stdout, proc.stderr):
            _close_quietly(stream)
        if stdin_file is not None:
            _close_quietly(stdin_file)
        return CommandResult(False, f"Configured command timed out after {timeout}s.")
    # Drain any remaining buffered pipe data after exit without blocking.
    if not stdout_eof:
        while True:
            try:
                chunk = os.read(proc.stdout.fileno(), _CHUNK_BYTES)
            except OSError:
                break
            if not chunk:
                break
            stdout_chunks.extend(chunk)
            if len(stdout_chunks) + len(stderr_chunks) > MAX_COMMAND_OUTPUT_BYTES:
                _stop_child(proc, owned_pgid)
                for stream in (proc.stdout, proc.stderr):
                    _close_quietly(stream)
                limit_kib = MAX_COMMAND_OUTPUT_BYTES // 1024
                return CommandResult(False, f"Command output exceeded {limit_kib} KiB limit.")
    if not stderr_eof:
        while True:
            try:
                chunk = os.read(proc.stderr.fileno(), _CHUNK_BYTES)
            except OSError:
                break
            if not chunk:
                break
            stderr_chunks.extend(chunk)
            if len(stdout_chunks) + len(stderr_chunks) > MAX_COMMAND_OUTPUT_BYTES:
                _stop_child(proc, owned_pgid)
                for stream in (proc.stdout, proc.stderr):
                    _close_quietly(stream)
                limit_kib = MAX_COMMAND_OUTPUT_BYTES // 1024
                return CommandResult(False, f"Command output exceeded {limit_kib} KiB limit.")
    for stream in (proc.stdout, proc.stderr):
        _close_quietly(stream)
    if stdin_file is not None:
        _close_quietly(stdin_file)
    return _finish_result(returncode, bytes(stdout_chunks), bytes(stderr_chunks))


def run_command(argv: tuple[str, ...], timeout: int) -> CommandResult:
    return _run_bounded(argv, timeout, None)


def run_command_input(argv: tuple[str, ...], timeout: int, input_text: str) -> CommandResult:
    return _run_bounded(argv, timeout, _encode_input(input_text))


JOURNAL_MAX_READ_BYTES = 256 * 1024
JOURNAL_MAX_RECORD_BYTES = 64 * 1024
JOURNAL_MAX_RECORDS = 500
TAIL_MAX_BYTES = 256 * 1024


@dataclass(frozen=True)
class JournalCursor:
    """Durable incremental-read position using POSIX file identity.

    ``offset`` is a complete-record byte offset: it points at the start of
    the retained partial suffix (or at EOF when no partial data exists).
    Incomplete trailing bytes are never emitted; the file itself retains
    them and the next read resumes at ``offset``. ``dev``/``ino`` detect
    rotation/replacement, ``size`` detects truncation, and
    ``mtime_ns``/``ctime_ns`` detect same-size replacement.
    """

    offset: int = 0
    dev: int | None = None
    ino: int | None = None
    size: int = 0
    mtime_ns: int = 0
    ctime_ns: int = 0

    def to_dict(self) -> dict[str, int | None]:
        return {
            "offset": self.offset,
            "dev": self.dev,
            "ino": self.ino,
            "size": self.size,
            "mtime_ns": self.mtime_ns,
            "ctime_ns": self.ctime_ns,
        }

    @staticmethod
    def from_dict(raw: object) -> JournalCursor:
        if not isinstance(raw, dict):
            raise ValueError("journal cursor must be an object")

        def _int(name: str) -> int:
            value = raw.get(name, 0)
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError(f"journal cursor {name} must be an integer")
            return value

        dev = raw.get("dev")
        ino = raw.get("ino")
        for name, value in (("dev", dev), ("ino", ino)):
            if value is not None and (isinstance(value, bool) or not isinstance(value, int)):
                raise ValueError(f"journal cursor {name} must be an integer or null")
        offset = _int("offset")
        size = _int("size")
        if offset < 0 or size < 0:
            raise ValueError("journal cursor offsets must be non-negative")
        return JournalCursor(
            offset=offset,
            dev=dev,
            ino=ino,
            size=size,
            mtime_ns=_int("mtime_ns"),
            ctime_ns=_int("ctime_ns"),
        )


@dataclass(frozen=True)
class JournalResult:
    """Bounded incremental-read outcome. Never mutates the source file."""

    cursor: JournalCursor
    lines: list[str]
    reset: bool = False
    truncated: bool = False
    error: str | None = None


def _bound_line(line: str) -> str:
    if len(line) > JOURNAL_MAX_RECORD_BYTES:
        return line[:JOURNAL_MAX_RECORD_BYTES]
    if len(line.encode("utf-8")) > JOURNAL_MAX_RECORD_BYTES:
        raw = line.encode("utf-8")[:JOURNAL_MAX_RECORD_BYTES]
        return raw.decode("utf-8", errors="ignore")
    return line


def _decode_complete_records(data: bytes) -> list[str]:
    lines = [
        line
        for line in data.decode("utf-8", errors="replace").splitlines()
        if line.strip()
    ]
    return [_bound_line(line) for line in lines]


def _split_complete(chunk: bytes) -> tuple[bytes, int]:
    """Split chunk into (complete_prefix, complete_length)."""
    index = chunk.rfind(b"\n")
    if index < 0:
        return b"", 0
    return chunk[: index + 1], index + 1


def _open_journal_readonly(path: Path) -> tuple[int, os.stat_result]:
    """Open one selected journal path read-only without following symlinks."""

    path = Path(path)
    # Reject FIFOs after opening without waiting for a writer, including
    # regular-file replacement races between metadata checks and open().
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    before: os.stat_result | None = None
    if nofollow:
        flags |= nofollow
    else:
        before = path.lstat()
        if stat_module.S_ISLNK(before.st_mode):
            raise OSError("refusing symlinked journal path")
    fd = os.open(path, flags)
    try:
        metadata = os.fstat(fd)
        if not stat_module.S_ISREG(metadata.st_mode):
            raise OSError("journal path is not a regular file")
        if before is not None and (
            before.st_dev != metadata.st_dev
            or before.st_ino != metadata.st_ino
        ):
            raise OSError("journal path changed while opening")
        return fd, metadata
    except Exception:
        with contextlib.suppress(OSError):
            os.close(fd)
        raise


def _read_fd(fd: int, offset: int, count: int) -> bytes:
    os.lseek(fd, offset, os.SEEK_SET)
    return os.read(fd, count)


def _rebaseline_tail(
    fd: int,
    metadata: os.stat_result,
) -> tuple[JournalCursor, list[str], bool]:
    """Bounded rebaseline using the already-verified open file descriptor."""

    size = metadata.st_size
    start = max(0, size - TAIL_MAX_BYTES)
    data = _read_fd(fd, start, size - start)
    truncated = start > 0
    if start > 0:
        cut = data.find(b"\n")
        if cut < 0:
            data = b""
            truncated = True
        else:
            data = data[cut + 1 :]
    complete, complete_len = _split_complete(data)
    remainder_len = len(data) - complete_len
    if remainder_len > JOURNAL_MAX_RECORD_BYTES:
        remainder_len = JOURNAL_MAX_RECORD_BYTES
        truncated = True
    lines = _decode_complete_records(complete)
    truncated_lines = False
    if len(lines) > JOURNAL_MAX_RECORDS:
        lines = lines[-JOURNAL_MAX_RECORDS:]
        truncated_lines = True
    cursor = JournalCursor(
        offset=size - remainder_len,
        dev=metadata.st_dev,
        ino=metadata.st_ino,
        size=size,
        mtime_ns=metadata.st_mtime_ns,
        ctime_ns=metadata.st_ctime_ns,
    )
    return cursor, lines, (truncated or truncated_lines)


def baseline_journal_cursor(path: Path) -> JournalCursor:
    """Return a cursor at the current end of a verified regular file."""

    try:
        fd, metadata = _open_journal_readonly(path)
    except OSError:
        return JournalCursor()
    try:
        return JournalCursor(
            offset=metadata.st_size,
            dev=metadata.st_dev,
            ino=metadata.st_ino,
            size=metadata.st_size,
            mtime_ns=metadata.st_mtime_ns,
            ctime_ns=metadata.st_ctime_ns,
        )
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)


def read_journal(path: Path, cursor: JournalCursor | None) -> JournalResult:
    """Incremental bounded journal read with safe file-identity checks."""

    if cursor is None:
        cursor = JournalCursor()
    try:
        fd, metadata = _open_journal_readonly(path)
    except FileNotFoundError:
        return JournalResult(
            cursor=cursor,
            lines=[],
            error="journal not found",
        )
    except OSError:
        return JournalResult(
            cursor=cursor,
            lines=[],
            error="journal read failed",
        )

    try:
        size = metadata.st_size
        identity = (metadata.st_dev, metadata.st_ino)
        known = cursor.dev is not None and cursor.ino is not None
        cur_offset = cursor.offset
        if (
            not isinstance(cur_offset, int)
            or isinstance(cur_offset, bool)
            or cur_offset < 0
        ):
            cur_offset = 0

        def rebaseline(*, force_truncated: bool = False) -> JournalResult:
            try:
                fresh, lines, truncated = _rebaseline_tail(fd, metadata)
            except OSError:
                return JournalResult(
                    cursor=cursor,
                    lines=[],
                    error="journal read failed",
                )
            return JournalResult(
                cursor=fresh,
                lines=lines,
                reset=True,
                truncated=bool(force_truncated or truncated),
            )

        if known and (cursor.dev, cursor.ino) != identity:
            return rebaseline()
        if known and size < cur_offset:
            return rebaseline()
        if (
            known
            and size == cursor.size
            and cursor.offset <= size
            and (
                metadata.st_mtime_ns != cursor.mtime_ns
                or metadata.st_ctime_ns != cursor.ctime_ns
            )
        ):
            return rebaseline()

        if not known:
            offset = cur_offset
            if offset > size:
                fresh = JournalCursor(
                    offset=size,
                    dev=metadata.st_dev,
                    ino=metadata.st_ino,
                    size=size,
                    mtime_ns=metadata.st_mtime_ns,
                    ctime_ns=metadata.st_ctime_ns,
                )
                return JournalResult(cursor=fresh, lines=[], reset=True)
            if size - offset > JOURNAL_MAX_READ_BYTES:
                return rebaseline(force_truncated=True)

        offset = cur_offset
        if offset > size:
            return rebaseline()
        if size == offset:
            fresh = JournalCursor(
                offset=size,
                dev=metadata.st_dev,
                ino=metadata.st_ino,
                size=size,
                mtime_ns=metadata.st_mtime_ns,
                ctime_ns=metadata.st_ctime_ns,
            )
            return JournalResult(cursor=fresh, lines=[])

        readable = size - offset
        to_read = min(readable, JOURNAL_MAX_READ_BYTES)
        hit_cap = readable > JOURNAL_MAX_READ_BYTES
        try:
            chunk = _read_fd(fd, offset, to_read)
        except OSError:
            return JournalResult(
                cursor=cursor,
                lines=[],
                error="journal read failed",
            )

        at_eof = len(chunk) >= readable or offset + len(chunk) >= size
        complete, complete_len = _split_complete(chunk)
        truncated = hit_cap
        if complete_len == 0:
            if at_eof:
                if len(chunk) <= JOURNAL_MAX_RECORD_BYTES:
                    fresh = JournalCursor(
                        offset=offset,
                        dev=metadata.st_dev,
                        ino=metadata.st_ino,
                        size=size,
                        mtime_ns=metadata.st_mtime_ns,
                        ctime_ns=metadata.st_ctime_ns,
                    )
                    return JournalResult(
                        cursor=fresh,
                        lines=[],
                        truncated=truncated,
                    )
                new_offset = (
                    offset + len(chunk) - JOURNAL_MAX_RECORD_BYTES
                )
                fresh = JournalCursor(
                    offset=new_offset,
                    dev=metadata.st_dev,
                    ino=metadata.st_ino,
                    size=size,
                    mtime_ns=metadata.st_mtime_ns,
                    ctime_ns=metadata.st_ctime_ns,
                )
                return JournalResult(
                    cursor=fresh,
                    lines=[],
                    truncated=True,
                )

            new_offset = offset + len(chunk)
            fresh = JournalCursor(
                offset=new_offset,
                dev=metadata.st_dev,
                ino=metadata.st_ino,
                size=size,
                mtime_ns=metadata.st_mtime_ns,
                ctime_ns=metadata.st_ctime_ns,
            )
            return JournalResult(
                cursor=fresh,
                lines=[],
                truncated=True,
            )

        new_offset = offset + complete_len
        remainder_len = len(chunk) - complete_len
        if remainder_len > JOURNAL_MAX_RECORD_BYTES:
            new_offset = (
                offset + len(chunk) - JOURNAL_MAX_RECORD_BYTES
            )
            truncated = True

        lines = _decode_complete_records(complete)
        if len(lines) > JOURNAL_MAX_RECORDS:
            lines = lines[-JOURNAL_MAX_RECORDS:]
            truncated = True

        fresh = JournalCursor(
            offset=new_offset,
            dev=metadata.st_dev,
            ino=metadata.st_ino,
            size=size,
            mtime_ns=metadata.st_mtime_ns,
            ctime_ns=metadata.st_ctime_ns,
        )
        return JournalResult(
            cursor=fresh,
            lines=lines,
            truncated=truncated,
        )
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)


def tail_lines(path: Path, limit: int = 20) -> list[str]:
    """Return up to ``limit`` recent lines reading at most TAIL_MAX_BYTES.

    Never rereads an entire huge newline-free file: only the trailing
    TAIL_MAX_BYTES window is examined. Fails safe ([]) on missing or
    unreadable files without mutating the source.
    """
    if limit <= 0:
        return []
    try:
        if not path.is_file():
            return []
        size = path.stat().st_size
    except OSError:
        return []
    if size == 0:
        return []
    start = max(0, size - TAIL_MAX_BYTES)
    try:
        with path.open("rb") as handle:
            handle.seek(start)
            data = handle.read(size - start)
    except OSError:
        return []
    if start > 0:
        cut = data.find(b"\n")
        if cut < 0:
            data = data[-TAIL_MAX_BYTES:]
            cut = data.find(b"\n")
            if cut < 0:
                line = _bound_line(data.decode("utf-8", errors="replace").strip())
                return [line] if line else []
            data = data[cut + 1 :]
        else:
            data = data[cut + 1 :]
    lines = _decode_complete_records(data)
    if len(lines) > limit:
        lines = lines[-limit:]
    return lines


def blocker_lines(
    project: ProjectConfig, scan_limit: int = 250, result_limit: int = 8
) -> list[str]:
    if project.journal is None:
        return []
    markers = project.blocker_contains
    matches = [
        line
        for line in tail_lines(project.journal, scan_limit)
        if any(marker in line.lower() for marker in markers)
    ]
    return matches[-result_limit:]


def read_new_journal(path: Path, position: int) -> tuple[int, list[str]]:
    """Legacy compatibility wrapper: bounded offset-only incremental read.

    Emits only complete newline-terminated records; a trailing partial
    line (including a split multibyte UTF-8 suffix) is retained via the
    returned offset and reread on the next call. Reads at most
    JOURNAL_MAX_READ_BYTES and emits at most JOURNAL_MAX_RECORDS lines.
    Rotation/truncation rebaselines to the end without replaying history.
    Read/permission errors return the input position with no lines and
    never mutate the source. New code should prefer
    :func:`read_journal` with :class:`JournalCursor`.
    """
    try:
        if isinstance(position, bool) or not isinstance(position, int):
            try:
                size_probe = path.stat().st_size if path.is_file() else 0
            except OSError:
                if isinstance(position, int) and not isinstance(position, bool):
                    return position, []
                return 0, []
            return size_probe, []
        if not path.is_file():
            return position, []
        size = path.stat().st_size
    except OSError:
        return position, []
    if position < 0 or position > size:
        return size, []
    if position == size:
        return size, []
    to_read = min(size - position, JOURNAL_MAX_READ_BYTES)
    try:
        with path.open("rb") as handle:
            handle.seek(position)
            chunk = handle.read(to_read)
    except OSError:
        return position, []
    at_eof = position + len(chunk) >= size
    complete, complete_len = _split_complete(chunk)
    if complete_len == 0:
        if at_eof:
            if len(chunk) <= JOURNAL_MAX_RECORD_BYTES:
                return position, []
            return size - JOURNAL_MAX_RECORD_BYTES, []
        return position + len(chunk), []
    new_position = position + complete_len
    remainder_len = len(chunk) - complete_len
    if remainder_len > JOURNAL_MAX_RECORD_BYTES:
        new_position = position + len(chunk) - JOURNAL_MAX_RECORD_BYTES
    lines = _decode_complete_records(complete)
    if len(lines) > JOURNAL_MAX_RECORDS:
        lines = lines[-JOURNAL_MAX_RECORDS:]
    return new_position, lines