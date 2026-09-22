#!/usr/bin/env python3
"""Fail on broken public links or internal-only references in the public tree."""

from __future__ import annotations

import argparse
import re
from pathlib import Path, PurePosixPath

REQUIRED_PUBLIC_SURFACE = {
    "README.md",
    "SECURITY.md",
    "CONTRIBUTING.md",
    "CHANGELOG.md",
    "pyproject.toml",
    ".github/ISSUE_TEMPLATE/bug.md",
    ".github/PULL_REQUEST_TEMPLATE.md",
    ".github/workflows/ci.yml",
    ".github/workflows/release.yml",
    ".github/workflows/security.yml",
    "docs/install.md",
    "docs/compatibility.md",
    "docs/how-it-works.md",
    "docs/threat-model.md",
    "docs/support.md",
    "docs/assets/README.md",
    "examples/project-config.json",
    "install.sh",
}
USER_FACING_TEXT = REQUIRED_PUBLIC_SURFACE | {
    "docs/assets/byte-wordmark.svg",
    "docs/assets/dashboard-demo.svg",
    "docs/assets/status-demo.svg",
    "docs/assets/telegram-preview.svg",
}
TEXT_SUFFIXES = {".md", ".toml", ".yml", ".yaml", ".json", ".sh", ".py", ".txt", ".svg"}

PUBLIC_REPOSITORY_URL = "https://github.com/erajtob/byte-bot"
OWNER_REPOSITORY_RE = re.compile(
    r"https://github[.]com/erajtob/[A-Za-z0-9_.-]+"
)
HOME_PATH_RE = re.compile(r"(?:^|[\s\"'=])/(?:home|Users)/[^/\s\"']+/", re.MULTILINE)
LINK_RE = re.compile(r"\[[^\]]*\]\(([^)]+)\)")
ACTION_RE = re.compile(r"^\s*(?:-\s*)?uses:\s*([^#\s]+)", re.MULTILINE)
PINNED_ACTION_RE = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")
LEGACY_PRODUCT_RE = re.compile("byte" + "status" + "(?:bot)?", re.IGNORECASE)
PRIVATE_PROCESS_RE = re.compile(
    r"private[\s_-]+development|\b"
    + "Chat"
    + r"GPT\b|\b"
    + "As"
    + r"tra\b|"
    + "GPT"
    + "-review",
    re.IGNORECASE,
)


def _safe_relative_link(path: str) -> bool:
    pure = PurePosixPath(path)
    return (
        bool(pure.parts)
        and not path.startswith("/")
        and "\\" not in path
    )


def _public_paths(root: Path) -> set[str]:
    inventory = root / "public-files.txt"
    if inventory.is_file():
        return {
            line.strip()
            for line in inventory.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.lstrip().startswith("#")
        }
    return {
        str(path.relative_to(root))
        for path in root.rglob("*")
        if path.is_file()
        and ".git" not in path.parts
        and ".venv" not in path.parts
        and "__pycache__" not in path.parts
    }


def check_markdown_links(
    root: Path,
    path: Path,
    public_paths: set[str] | None = None,
) -> list[str]:
    failures: list[str] = []
    text = path.read_text(encoding="utf-8")
    for target in LINK_RE.findall(text):
        target = target.strip().strip("<>")
        if (
            not target
            or target.startswith("#")
            or re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", target)
        ):
            continue
        local = target.split("#", 1)[0].split("?", 1)[0]
        if not local:
            continue
        if not _safe_relative_link(local):
            failures.append(f"{path.relative_to(root)}: unsafe local link {target!r}")
            continue
        resolved = (path.parent / local).resolve()
        try:
            resolved.relative_to(root.resolve())
        except ValueError:
            failures.append(f"{path.relative_to(root)}: link escapes repository {target!r}")
            continue
        if not resolved.exists():
            failures.append(f"{path.relative_to(root)}: broken local link {target!r}")
            continue
        if public_paths is not None and resolved.is_file():
            relative = str(resolved.relative_to(root.resolve()))
            if relative not in public_paths:
                failures.append(
                    f"{path.relative_to(root)}: link targets non-public file {target!r}"
                )
    return failures


def check_workflow(root: Path, relative: str) -> list[str]:
    failures: list[str] = []
    path = root / relative
    text = path.read_text(encoding="utf-8")
    actions = ACTION_RE.findall(text)
    if not actions:
        failures.append(f"{relative}: no actions found")
    for action in actions:
        if not PINNED_ACTION_RE.fullmatch(action):
            failures.append(f"{relative}: action is not pinned to a full SHA: {action}")
    if "permissions:\n  contents: read" not in text:
        failures.append(f"{relative}: contents permission is not explicitly read-only")
    for forbidden in (
        "pull_request_target:",
        "id-token: write",
        "contents: write",
        "packages: write",
        "secrets.",
    ):
        if forbidden in text:
            failures.append(f"{relative}: forbidden workflow authority {forbidden!r}")
    return failures


def check(root: Path) -> list[str]:
    root = root.resolve()
    failures: list[str] = []
    public_paths = _public_paths(root)

    for relative in sorted(REQUIRED_PUBLIC_SURFACE):
        path = root / relative
        if relative not in public_paths or not path.is_file() or path.is_symlink():
            failures.append(f"missing public surface file: {relative}")

    for relative in sorted(public_paths):
        path = root / relative
        if not path.is_file() or path.is_symlink() or path.suffix.lower() not in TEXT_SUFFIXES:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        for match in OWNER_REPOSITORY_RE.findall(text):
            if match.rstrip("/").removesuffix(".git") != PUBLIC_REPOSITORY_URL:
                failures.append(
                    f"{relative}: references a non-public project repository"
                )
        if LEGACY_PRODUCT_RE.search(text):
            failures.append(f"{relative}: contains legacy product naming")
        if PRIVATE_PROCESS_RE.search(text):
            failures.append(f"{relative}: contains internal build/review wording")
        if relative in USER_FACING_TEXT and HOME_PATH_RE.search(text):
            failures.append(f"{relative}: contains a user home-directory path")
        if path.suffix.lower() == ".md":
            failures.extend(check_markdown_links(root, path, public_paths))

    for relative in (
        ".github/workflows/ci.yml",
        ".github/workflows/release.yml",
        ".github/workflows/security.yml",
    ):
        if relative in public_paths and (root / relative).is_file():
            failures.extend(check_workflow(root, relative))

    return failures


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", nargs="?", type=Path, default=Path.cwd())
    args = parser.parse_args()
    failures = check(args.root)
    if failures:
        for failure in failures:
            print(failure)
        return 1
    print("public surface check passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
