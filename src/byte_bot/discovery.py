"""Bounded metadata-only discovery for local monitoring candidates.

Discovery finds hints only. It never enrolls a source, executes an agent, probes
network ports, recursively scans a home directory, or reads candidate contents.
"""

from __future__ import annotations

import os
import shutil
import stat
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

MAX_CANDIDATES = 100
MAX_EXPLICIT_ROOTS = 100
DEFAULT_TIME_BUDGET_SECONDS = 2.0


class CandidateState(StrEnum):
    FOUND = "found"
    NO_ACCESS = "no_access"
    NOT_FOUND = "not_found"
    UNSUPPORTED = "unsupported"


@dataclass(frozen=True)
class DiscoveryScope:
    home: Path
    executable_path: str
    roots: tuple[Path, ...] = ()
    include_processes: bool = False
    max_candidates: int = MAX_CANDIDATES
    time_budget_seconds: float = DEFAULT_TIME_BUDGET_SECONDS

    def __post_init__(self) -> None:
        if (
            isinstance(self.max_candidates, bool)
            or not isinstance(self.max_candidates, int)
            or not 1 <= self.max_candidates <= MAX_CANDIDATES
        ):
            raise ValueError(f"max_candidates must be between 1 and {MAX_CANDIDATES}")
        if (
            isinstance(self.time_budget_seconds, bool)
            or not isinstance(self.time_budget_seconds, (int, float))
            or not 0 < float(self.time_budget_seconds) <= 30
        ):
            raise ValueError("time_budget_seconds must be between 0 and 30 seconds")
        if len(self.roots) > MAX_EXPLICIT_ROOTS:
            raise ValueError(f"roots exceeds {MAX_EXPLICIT_ROOTS} entries")


@dataclass(frozen=True)
class DiscoveryCandidate:
    key: str
    label: str
    state: CandidateState
    evidence: tuple[str, ...]
    capabilities: tuple[str, ...] = ()
    would_read: tuple[str, ...] = ()
    sensitive_fields: tuple[str, ...] = ()
    likely_project: str | None = None
    monitored: bool = False


@dataclass(frozen=True)
class DiscoveryResult:
    candidates: tuple[DiscoveryCandidate, ...]
    truncated: bool = False
    timed_out: bool = False
    process_note: str | None = None


@dataclass(frozen=True)
class _ToolHint:
    key: str
    label: str
    executable: str
    relative_dirs: tuple[str, ...]
    capabilities: tuple[str, ...]


_TOOL_HINTS: tuple[_ToolHint, ...] = (
    _ToolHint(
        key="opencode",
        label="OpenCode",
        executable="opencode",
        relative_dirs=(".config/opencode", ".local/share/opencode"),
        capabilities=("tool-presence", "known-user-directory"),
    ),
    _ToolHint(
        key="codex",
        label="Codex",
        executable="codex",
        relative_dirs=(".codex",),
        capabilities=("tool-presence", "known-user-directory"),
    ),
    _ToolHint(
        key="claude",
        label="Claude Code",
        executable="claude",
        relative_dirs=(".claude",),
        capabilities=("tool-presence", "known-user-directory"),
    ),
    _ToolHint(
        key="gemini",
        label="Gemini CLI",
        executable="gemini",
        relative_dirs=(".gemini",),
        capabilities=("tool-presence", "known-user-directory"),
    ),
)


def default_scope(
    roots: tuple[Path, ...] = (),
    *,
    include_processes: bool = False,
) -> DiscoveryScope:
    return DiscoveryScope(
        home=Path.home(),
        executable_path=os.environ.get("PATH", ""),
        roots=roots,
        include_processes=include_processes,
    )


def _safe_lstat(
    path: Path,
    *,
    stat_path: Callable[[Path], os.stat_result],
) -> tuple[CandidateState, str | None]:
    try:
        metadata = stat_path(path)
    except FileNotFoundError:
        return CandidateState.NOT_FOUND, None
    except (PermissionError, OSError):
        return CandidateState.NO_ACCESS, f"cannot inspect metadata for {path}"
    if stat.S_ISLNK(metadata.st_mode):
        return CandidateState.UNSUPPORTED, f"symlink not followed: {path}"
    if stat.S_ISDIR(metadata.st_mode):
        return CandidateState.FOUND, f"directory exists: {path}"
    return CandidateState.UNSUPPORTED, f"not a directory: {path}"


def _bounded_append(
    candidates: list[DiscoveryCandidate],
    candidate: DiscoveryCandidate,
    *,
    limit: int,
) -> bool:
    if len(candidates) >= limit:
        return False
    candidates.append(candidate)
    return True


def discover(
    scope: DiscoveryScope,
    *,
    which: Callable[[str, str | None], str | None] | None = None,
    stat_path: Callable[[Path], os.stat_result] | None = None,
    monotonic: Callable[[], float] | None = None,
) -> DiscoveryResult:
    """Return bounded metadata hints without reading candidate contents."""

    which_fn = (
        (lambda executable, path: shutil.which(executable, path=path))
        if which is None
        else which
    )
    stat_fn = (lambda path: path.lstat()) if stat_path is None else stat_path
    clock = time.monotonic if monotonic is None else monotonic
    started = clock()
    budget = float(scope.time_budget_seconds)
    candidates: list[DiscoveryCandidate] = []
    timed_out = False
    truncated = False

    def within_budget() -> bool:
        nonlocal timed_out
        if clock() - started >= budget:
            timed_out = True
            return False
        return True

    for hint in _TOOL_HINTS:
        if not within_budget():
            break
        evidence: list[str] = []
        limitations: list[str] = []
        try:
            executable = which_fn(hint.executable, scope.executable_path)
        except OSError:
            executable = None
            limitations.append(f"cannot inspect executable metadata: {hint.executable}")
        if executable:
            evidence.append(f"executable present: {executable}")

        for relative in hint.relative_dirs:
            if not within_budget():
                break
            path = scope.home / relative
            state, detail = _safe_lstat(path, stat_path=stat_fn)
            if state is CandidateState.FOUND and detail is not None:
                evidence.append(detail)
            elif (
                state in {CandidateState.NO_ACCESS, CandidateState.UNSUPPORTED}
                and detail is not None
            ):
                limitations.append(detail)

        if evidence:
            candidate = DiscoveryCandidate(
                key=f"tool:{hint.key}",
                label=hint.label,
                state=CandidateState.FOUND,
                evidence=tuple(evidence + limitations),
                capabilities=hint.capabilities,
                would_read=(
                    "nothing yet; setup must select a reviewed source",
                ),
                sensitive_fields=(
                    "agent metadata may contain project/session labels once explicitly selected",
                ),
            )
            if not _bounded_append(
                candidates,
                candidate,
                limit=scope.max_candidates,
            ):
                truncated = True
                break
        elif limitations:
            candidate = DiscoveryCandidate(
                key=f"tool:{hint.key}",
                label=hint.label,
                state=CandidateState.NO_ACCESS,
                evidence=tuple(limitations),
                capabilities=(),
                would_read=(),
            )
            if not _bounded_append(
                candidates,
                candidate,
                limit=scope.max_candidates,
            ):
                truncated = True
                break

    for index, root in enumerate(scope.roots):
        if not within_budget():
            break
        if len(candidates) >= scope.max_candidates:
            truncated = True
            break
        state, detail = _safe_lstat(root, stat_path=stat_fn)
        label = root.name or str(root)
        evidence = (
            (detail,)
            if detail is not None
            else (f"explicit root not found: {root}",)
        )
        _bounded_append(
            candidates,
            DiscoveryCandidate(
                key=f"root:{index}",
                label=label,
                state=state,
                evidence=evidence,
                capabilities=(
                    ("explicit-workspace-root",)
                    if state is CandidateState.FOUND
                    else ()
                ),
                would_read=(
                    ("only sources explicitly selected later under this root",)
                    if state is CandidateState.FOUND
                    else ()
                ),
                sensitive_fields=(),
                likely_project=(
                    label if state is CandidateState.FOUND else None
                ),
            ),
            limit=scope.max_candidates,
        )

    process_note = None
    if scope.include_processes:
        process_note = (
            "process discovery is not enabled in this build; no process table was inspected"
        )

    return DiscoveryResult(
        candidates=tuple(candidates),
        truncated=truncated,
        timed_out=timed_out,
        process_note=process_note,
    )
