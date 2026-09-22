"""Bounded read-only Git metadata observation for configured project roots."""

from __future__ import annotations

import re
from pathlib import Path

from byte_bot.model import RepositoryRef

_MAX_METADATA_BYTES = 4096
_MAX_PACKED_REFS_BYTES = 512 * 1024
_COMMIT_RE = re.compile(r"^[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?$")
_REF_RE = re.compile(r"^refs/[A-Za-z0-9._/-]{1,512}$")


def _read_bounded(path: Path, limit: int) -> str | None:
    """Read one regular non-symlink metadata file within a fixed bound."""

    try:
        if path.is_symlink() or not path.is_file():
            return None
        size = path.stat().st_size
        if size < 0 or size > limit:
            return None
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None


def _valid_commit(value: str) -> str | None:
    value = value.strip()
    return value.lower() if _COMMIT_RE.fullmatch(value) else None


def _resolve_git_dir(root: Path) -> Path | None:
    dot_git = root / ".git"
    try:
        if dot_git.is_symlink():
            return None
        if dot_git.is_dir():
            return dot_git.resolve()
        if not dot_git.is_file():
            return None
    except OSError:
        return None

    text = _read_bounded(dot_git, _MAX_METADATA_BYTES)
    if text is None:
        return None
    line = text.strip()
    if not line.startswith("gitdir: "):
        return None
    raw = line.removeprefix("gitdir: ").strip()
    if not raw or "\x00" in raw:
        return None
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = root / candidate
    try:
        resolved = candidate.resolve(strict=True)
        if resolved.is_symlink() or not resolved.is_dir():
            return None
    except OSError:
        return None
    return resolved


def _common_git_dir(git_dir: Path) -> Path:
    text = _read_bounded(git_dir / "commondir", _MAX_METADATA_BYTES)
    if text is None:
        return git_dir
    raw = text.strip()
    if not raw or "\x00" in raw:
        return git_dir
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = git_dir / candidate
    try:
        resolved = candidate.resolve(strict=True)
        return resolved if resolved.is_dir() else git_dir
    except OSError:
        return git_dir


def _ref_commit(git_dir: Path, common_dir: Path, ref: str) -> str | None:
    if not _REF_RE.fullmatch(ref) or ".." in Path(ref).parts:
        return None

    for base in (git_dir, common_dir):
        text = _read_bounded(base / ref, _MAX_METADATA_BYTES)
        if text is not None:
            commit = _valid_commit(text)
            if commit is not None:
                return commit

    packed = _read_bounded(common_dir / "packed-refs", _MAX_PACKED_REFS_BYTES)
    if packed is None:
        return None
    for line in packed.splitlines():
        if not line or line.startswith(("#", "^")):
            continue
        try:
            commit_text, packed_ref = line.split(" ", 1)
        except ValueError:
            continue
        if packed_ref.strip() != ref:
            continue
        return _valid_commit(commit_text)
    return None


def observe_repository(root: str) -> RepositoryRef | None:
    """Return verified branch/commit metadata without invoking Git or hooks."""

    root_path = Path(root)
    if not root_path.is_absolute():
        return None
    try:
        root_path = root_path.resolve(strict=True)
        if not root_path.is_dir():
            return None
    except OSError:
        return None

    git_dir = _resolve_git_dir(root_path)
    if git_dir is None:
        return None
    common_dir = _common_git_dir(git_dir)

    head = _read_bounded(git_dir / "HEAD", _MAX_METADATA_BYTES)
    if head is None:
        return RepositoryRef(root=str(root_path), worktree_path=str(root_path))

    head = head.strip()
    branch: str | None = None
    commit: str | None = None
    if head.startswith("ref: "):
        ref = head.removeprefix("ref: ").strip()
        if _REF_RE.fullmatch(ref):
            if ref.startswith("refs/heads/"):
                branch = ref.removeprefix("refs/heads/")
            commit = _ref_commit(git_dir, common_dir, ref)
    else:
        commit = _valid_commit(head)

    return RepositoryRef(
        root=str(root_path),
        worktree_path=str(root_path),
        branch=branch,
        commit=commit,
    )
