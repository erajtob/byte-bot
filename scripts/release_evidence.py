#!/usr/bin/env python3
"""Create bounded, non-secret release evidence for built Python artifacts."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import subprocess
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def project_metadata() -> tuple[str, str]:
    raw = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    project = raw["project"]
    return str(project["name"]), str(project["version"])


def source_version() -> str:
    text = (ROOT / "src" / "byte_bot" / "__init__.py").read_text(encoding="utf-8")
    match = re.search(r'^__version__\s*=\s*"([^"]+)"\s*$', text, re.MULTILINE)
    if match is None:
        raise RuntimeError("source __version__ is missing")
    return match.group(1)


def git_commit() -> str:
    value = os.environ.get("GITHUB_SHA")
    if value:
        return value
    return subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=True,
    ).stdout.strip()


def uv_version() -> str:
    return subprocess.run(
        ["uv", "--version"],
        text=True,
        capture_output=True,
        check=True,
    ).stdout.strip()


def validate_ref(version: str) -> None:
    if os.environ.get("GITHUB_REF_TYPE") != "tag":
        return
    ref_name = os.environ.get("GITHUB_REF_NAME", "")
    expected = f"v{version}"
    if ref_name != expected:
        raise RuntimeError(f"release tag must equal package version: expected {expected}")


def expected_artifacts(dist: Path, name: str, version: str) -> tuple[Path, Path]:
    wheel = dist / f"{name.replace('-', '_')}-{version}-py3-none-any.whl"
    sdist = dist / f"{name.replace('-', '_')}-{version}.tar.gz"
    expected = {wheel.name, sdist.name}
    actual = {path.name for path in dist.iterdir() if path.is_file()}
    allowed = expected | {".gitignore"}
    if not expected.issubset(actual) or not actual <= allowed:
        raise RuntimeError(
            "dist must contain exactly the expected wheel and sdist plus optional "
            f".gitignore; expected {sorted(expected)}, found {sorted(actual)}"
        )
    return wheel, sdist


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_evidence(dist: Path, output: Path, github_output: Path | None = None) -> None:
    name, version = project_metadata()
    source = source_version()
    if source != version:
        raise RuntimeError(f"source version {source} does not match package version {version}")
    validate_ref(version)
    wheel, sdist = expected_artifacts(dist, name, version)
    artifacts = sorted((wheel, sdist), key=lambda path: path.name)
    checksums = {path.name: sha256(path) for path in artifacts}

    output.mkdir(parents=True, exist_ok=True)
    (output / "SHA256SUMS").write_text(
        "".join(f"{checksums[path.name]}  {path.name}\n" for path in artifacts),
        encoding="utf-8",
    )
    provenance = {
        "schema": 1,
        "project": name,
        "version": version,
        "source_version": source,
        "source_commit": git_commit(),
        "source_ref": os.environ.get("GITHUB_REF"),
        "workflow": os.environ.get("GITHUB_WORKFLOW"),
        "run_id": os.environ.get("GITHUB_RUN_ID"),
        "python": platform.python_version(),
        "uv": uv_version(),
        "artifacts": [{"name": path.name, "sha256": checksums[path.name]} for path in artifacts],
    }
    (output / "provenance.json").write_text(
        json.dumps(provenance, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    if github_output is not None:
        with github_output.open("a", encoding="utf-8") as handle:
            handle.write(f"version={version}\n")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("dist", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--github-output", type=Path)
    args = parser.parse_args()
    write_evidence(args.dist, args.output, args.github_output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
