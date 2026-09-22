"""Bounded structured-file snapshot-v1 observation.

The source file is untrusted data. It can describe only the documented
structured-source v1 entities; it cannot select projects, paths, commands,
adapters or transports.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import stat
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from byte_bot.journal_bridge import (
    JournalBridgeResult,
    empty_feed_state,
    observe_lines,
)
from byte_bot.model import (
    Blocker,
    Check,
    CollectionError,
    ModelWarning,
    Session,
    SourceHealth,
    SourceStatus,
)

SNAPSHOT_MAX_BYTES = 256 * 1024
SNAPSHOT_MAX_ENTITIES = 100
MAX_ID_LEN = 128
MAX_RETIRED_STREAMS = 32
SNAPSHOT_KEYS = frozenset(
    {
        "schema",
        "producer_id",
        "stream_id",
        "revision",
        "observed_at",
        "complete",
        "sessions",
        "blockers",
        "checks",
    }
)


@dataclass(frozen=True)
class SnapshotFeedState:
    """Durable producer/generation/revision state for one snapshot source."""

    producer_id: str | None = None
    stream_id: str | None = None
    revision: int = -1
    digest: str | None = None
    retired_streams: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "producer_id": self.producer_id,
            "stream_id": self.stream_id,
            "revision": self.revision,
            "digest": self.digest,
            "retired_streams": list(self.retired_streams),
        }

    @staticmethod
    def from_dict(raw: object) -> SnapshotFeedState:
        if not isinstance(raw, dict):
            raise ValueError("structured snapshot state must be an object")
        producer_id = raw.get("producer_id")
        stream_id = raw.get("stream_id")
        for name, value in (
            ("producer_id", producer_id),
            ("stream_id", stream_id),
        ):
            if value is not None and (
                not isinstance(value, str)
                or not value
                or len(value) > MAX_ID_LEN
                or _has_control(value)
            ):
                raise ValueError(f"structured snapshot {name} is invalid")
        revision = raw.get("revision", -1)
        if (
            isinstance(revision, bool)
            or not isinstance(revision, int)
            or revision < -1
        ):
            raise ValueError("structured snapshot revision must be >= -1")
        digest = raw.get("digest")
        if digest is not None and (
            not isinstance(digest, str) or len(digest) != 64
        ):
            raise ValueError("structured snapshot digest is invalid")
        retired = raw.get("retired_streams", [])
        if not isinstance(retired, list) or any(
            not isinstance(value, str)
            or not value
            or len(value) > MAX_ID_LEN
            or _has_control(value)
            for value in retired
        ):
            raise ValueError("structured snapshot retired_streams is invalid")
        return SnapshotFeedState(
            producer_id=producer_id,
            stream_id=stream_id,
            revision=revision,
            digest=digest,
            retired_streams=tuple(retired[-MAX_RETIRED_STREAMS:]),
        )


@dataclass(frozen=True)
class StructuredSnapshotResult:
    feed_state: SnapshotFeedState
    sessions: tuple[Session, ...] = ()
    blockers: tuple[Blocker, ...] = ()
    checks: tuple[Check, ...] = ()
    warnings: tuple[ModelWarning, ...] = ()
    errors: tuple[CollectionError, ...] = ()
    health: SourceHealth | None = None
    complete: bool | None = None
    reset: bool = False
    duplicate: bool = False


class _SnapshotInvalid(Exception):
    def __init__(self, code: str, field: str) -> None:
        super().__init__(code)
        self.code = code
        self.field = field


class _SnapshotUnsupported(Exception):
    pass


def _has_control(text: str) -> bool:
    return any(
        ord(char) < 0x20 or 0x7F <= ord(char) <= 0x9F
        for char in text
    )


def _id(value: object, field: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or len(value) > MAX_ID_LEN
        or _has_control(value)
    ):
        raise _SnapshotInvalid("invalid_id", field)
    return value


def _time(value: object, field: str) -> datetime:
    if not isinstance(value, str) or not value or not value.endswith("Z"):
        raise _SnapshotInvalid("invalid_time", field)
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError:
        raise _SnapshotInvalid("invalid_time", field) from None
    if parsed.tzinfo is None:
        raise _SnapshotInvalid("invalid_time", field)
    return parsed.astimezone(UTC)


def _health(
    source_id: str,
    status: SourceStatus,
    detail: str | None,
    *,
    observed_at: datetime | None = None,
) -> SourceHealth:
    return SourceHealth(
        source_id=source_id,
        status=status,
        detail=detail,
        observed_at=observed_at or datetime.now(UTC),
    )


def _error_result(
    state: SnapshotFeedState,
    source_id: str,
    code: str,
    *,
    field: str | None = None,
    unsupported: bool = False,
) -> StructuredSnapshotResult:
    warnings = (
        ()
        if field is None
        else (ModelWarning(code=code, field=field, value=None),)
    )
    message = (
        "structured snapshot requires a supported parser version"
        if unsupported
        else "structured snapshot rejected without state update"
    )
    return StructuredSnapshotResult(
        feed_state=state,
        warnings=warnings,
        errors=(
            CollectionError(
                code=code,
                message=message,
                source_id=source_id,
            ),
        ),
        health=_health(source_id, SourceStatus.ERROR, "snapshot rejected"),
    )


def _read_snapshot_bytes(path: Path) -> bytes:
    path = Path(path)
    try:
        metadata = path.lstat()
    except OSError as exc:
        raise _SnapshotInvalid("read_error", "source") from exc
    if stat.S_ISLNK(metadata.st_mode):
        raise _SnapshotInvalid("unsafe_path", "source")
    if not stat.S_ISREG(metadata.st_mode):
        raise _SnapshotInvalid("read_error", "source")
    if metadata.st_size > SNAPSHOT_MAX_BYTES:
        raise _SnapshotInvalid("source_too_large", "source")

    # Reject FIFOs after opening without waiting for a writer, including
    # regular-file replacement races between metadata checks and open().
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    if nofollow:
        flags |= nofollow
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise _SnapshotInvalid("read_error", "source") from exc
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode):
            raise _SnapshotInvalid("read_error", "source")
        if (
            opened.st_dev != metadata.st_dev
            or opened.st_ino != metadata.st_ino
        ):
            raise _SnapshotInvalid("unsafe_path", "source")
        if opened.st_size > SNAPSHOT_MAX_BYTES:
            raise _SnapshotInvalid("source_too_large", "source")
        data = os.read(fd, SNAPSHOT_MAX_BYTES + 1)
        if len(data) > SNAPSHOT_MAX_BYTES:
            raise _SnapshotInvalid("source_too_large", "source")
        return data
    finally:
        with contextlib.suppress(OSError):
            os.close(fd)


def _canonical_digest(value: dict[str, Any]) -> str:
    canonical = json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _entity_id(record: object, kind: str) -> str:
    if not isinstance(record, dict):
        raise _SnapshotInvalid("invalid_data", kind)
    field = "native_id" if kind == "session" else "id"
    return _id(record.get(field), f"{kind}.{field}")


def _validate_unique(
    records: list[object],
    kind: str,
) -> None:
    seen: set[str] = set()
    for record in records:
        value = _entity_id(record, kind)
        if value in seen:
            raise _SnapshotInvalid("duplicate_id", f"{kind}.id")
        seen.add(value)


def _ordered_sessions(records: list[object]) -> list[object]:
    """Order snapshot sessions so in-document native references resolve first."""

    by_id = {
        record["native_id"]: record
        for record in records
        if isinstance(record, dict)
        and isinstance(record.get("native_id"), str)
    }
    ordered: list[object] = []
    visited: set[str] = set()
    visiting: set[str] = set()

    def visit(native_id: str) -> None:
        if native_id in visited or native_id in visiting:
            return
        record = by_id.get(native_id)
        if record is None:
            return
        visiting.add(native_id)
        for field in ("parent_id", "replaces_id"):
            related = record.get(field)
            if isinstance(related, str) and related in by_id:
                visit(related)
        visiting.remove(native_id)
        visited.add(native_id)
        ordered.append(record)

    for record in records:
        if isinstance(record, dict):
            native_id = record.get("native_id")
            if isinstance(native_id, str):
                visit(native_id)
    return ordered


def _synthetic_records(
    producer_id: str,
    stream_id: str,
    observed_at: str,
    sessions: list[object],
    blockers: list[object],
    checks: list[object],
) -> list[str]:
    lines: list[str] = []
    sequence = 0
    for kind, records in (
        ("session", _ordered_sessions(sessions)),
        ("blocker", blockers),
        ("check", checks),
    ):
        for data in records:
            lines.append(
                json.dumps(
                    {
                        "schema": 1,
                        "producer_id": producer_id,
                        "stream_id": stream_id,
                        "sequence": sequence,
                        "occurred_at": observed_at,
                        "kind": kind,
                        "data": data,
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                    ensure_ascii=False,
                )
            )
            sequence += 1
    return lines


def _reference_warnings(
    sessions: list[object],
    blockers: list[object],
    checks: list[object],
) -> list[ModelWarning]:
    native_ids = {
        record.get("native_id")
        for record in sessions
        if isinstance(record, dict)
        and isinstance(record.get("native_id"), str)
    }
    warnings: list[ModelWarning] = []
    for record in sessions:
        assert isinstance(record, dict)
        for field in ("parent_id", "replaces_id"):
            value = record.get(field)
            if value is not None and value not in native_ids:
                warnings.append(
                    ModelWarning(
                        code="unresolved_reference",
                        field=f"session.{field}",
                        value=None,
                    )
                )
    for kind, records in (("blocker", blockers), ("check", checks)):
        for record in records:
            assert isinstance(record, dict)
            value = record.get("session_id")
            if value is not None and value not in native_ids:
                warnings.append(
                    ModelWarning(
                        code="unresolved_reference",
                        field=f"{kind}.session_id",
                        value=None,
                    )
                )
    return warnings


def observe_snapshot(
    path: Path,
    feed_state: SnapshotFeedState | None,
    source_id: str,
    *,
    identity_scope: str | None = None,
) -> StructuredSnapshotResult:
    """Read and validate one complete snapshot-v1 file without source writes."""

    state = feed_state if feed_state is not None else SnapshotFeedState()
    try:
        raw_bytes = _read_snapshot_bytes(path)
        if raw_bytes.startswith(b"\xef\xbb\xbf"):
            raise _SnapshotInvalid("invalid_encoding", "source")
        try:
            raw_text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            raise _SnapshotInvalid("invalid_encoding", "source") from None
        try:
            raw = json.loads(raw_text)
        except json.JSONDecodeError:
            raise _SnapshotInvalid("malformed_json", "snapshot") from None
        if not isinstance(raw, dict):
            raise _SnapshotInvalid("malformed_json", "snapshot")
        if set(raw) != SNAPSHOT_KEYS:
            raise _SnapshotInvalid("snapshot_fields", "snapshot")

        schema = raw.get("schema")
        if isinstance(schema, bool) or not isinstance(schema, int):
            raise _SnapshotInvalid("invalid_schema", "schema")
        if schema != 1:
            raise _SnapshotUnsupported()

        producer_id = _id(raw.get("producer_id"), "producer_id")
        stream_id = _id(raw.get("stream_id"), "stream_id")
        revision = raw.get("revision")
        if (
            isinstance(revision, bool)
            or not isinstance(revision, int)
            or revision < 0
        ):
            raise _SnapshotInvalid("invalid_revision", "revision")
        observed_text = raw.get("observed_at")
        observed_at = _time(observed_text, "observed_at")
        assert isinstance(observed_text, str)
        complete = raw.get("complete")
        if not isinstance(complete, bool):
            raise _SnapshotInvalid("invalid_complete", "complete")

        arrays: dict[str, list[object]] = {}
        for key in ("sessions", "blockers", "checks"):
            value = raw.get(key)
            if not isinstance(value, list):
                raise _SnapshotInvalid("invalid_entities", key)
            if len(value) > SNAPSHOT_MAX_ENTITIES:
                raise _SnapshotInvalid("entity_limit", key)
            arrays[key] = value

        _validate_unique(arrays["sessions"], "session")
        _validate_unique(arrays["blockers"], "blocker")
        _validate_unique(arrays["checks"], "check")
        digest = _canonical_digest(raw)

        reset = False
        retired = list(state.retired_streams)
        if state.producer_id is not None and producer_id != state.producer_id:
            return _error_result(
                state,
                source_id,
                "producer_mismatch",
                field="producer_id",
            )
        if state.stream_id is not None and stream_id != state.stream_id:
            if stream_id in retired:
                return StructuredSnapshotResult(
                    feed_state=state,
                    warnings=(
                        ModelWarning(
                            code="stale_stream",
                            field="stream_id",
                            value=None,
                        ),
                    ),
                    health=_health(
                        source_id,
                        SourceStatus.DEGRADED,
                        "stale snapshot stream ignored",
                        observed_at=observed_at,
                    ),
                )
            if len(retired) >= MAX_RETIRED_STREAMS:
                return _error_result(
                    state,
                    source_id,
                    "generation_history_exhausted",
                    field="stream_id",
                )
            retired.append(state.stream_id)
            retired = retired[-MAX_RETIRED_STREAMS:]
            reset = True
        elif state.stream_id == stream_id:
            if revision < state.revision:
                return StructuredSnapshotResult(
                    feed_state=state,
                    warnings=(
                        ModelWarning(
                            code="old_revision",
                            field="revision",
                            value=None,
                        ),
                    ),
                    health=_health(
                        source_id,
                        SourceStatus.DEGRADED,
                        "old snapshot revision ignored",
                        observed_at=observed_at,
                    ),
                )
            if revision == state.revision:
                if digest == state.digest:
                    return StructuredSnapshotResult(
                        feed_state=state,
                        health=_health(
                            source_id,
                            SourceStatus.OK,
                            None,
                            observed_at=observed_at,
                        ),
                        duplicate=True,
                    )
                return _error_result(
                    state,
                    source_id,
                    "revision_conflict",
                    field="revision",
                )

        mapped: JournalBridgeResult = observe_lines(
            _synthetic_records(
                producer_id,
                stream_id,
                observed_text,
                arrays["sessions"],
                arrays["blockers"],
                arrays["checks"],
            ),
            empty_feed_state(),
            source_id,
            adapter_instance_id=f"structured-file:{source_id}",
            source_kind="structured-file",
            identity_scope=identity_scope,
        )
        if mapped.errors:
            first = mapped.errors[0]
            field = mapped.warnings[0].field if mapped.warnings else "snapshot"
            return _error_result(state, source_id, first.code, field=field)

        warnings = [
            *mapped.warnings,
            *_reference_warnings(
                arrays["sessions"],
                arrays["blockers"],
                arrays["checks"],
            ),
        ]
        next_state = SnapshotFeedState(
            producer_id=producer_id,
            stream_id=stream_id,
            revision=revision,
            digest=digest,
            retired_streams=tuple(retired),
        )
        return StructuredSnapshotResult(
            feed_state=next_state,
            sessions=mapped.sessions,
            blockers=mapped.blockers,
            checks=mapped.checks,
            warnings=tuple(warnings),
            health=_health(
                source_id,
                SourceStatus.DEGRADED if warnings else SourceStatus.OK,
                "snapshot accepted with warnings" if warnings else None,
                observed_at=observed_at,
            ),
            complete=complete,
            reset=reset,
        )
    except _SnapshotUnsupported:
        return _error_result(
            state,
            source_id,
            "unsupported_schema",
            field="schema",
            unsupported=True,
        )
    except _SnapshotInvalid as exc:
        return _error_result(
            state,
            source_id,
            exc.code,
            field=exc.field,
        )
    except Exception:
        return _error_result(
            state,
            source_id,
            "invalid_snapshot",
            field="snapshot",
        )
