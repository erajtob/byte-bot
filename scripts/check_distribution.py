#!/usr/bin/env python3
"""Build-artifact inventory and isolated-install smoke for byte-bot."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import zipfile
from email.parser import Parser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PRIVATE_BASENAMES = {
    "telegram.token",
    "state.json",
    "snapshot.json",
    "compatibility.json",
    "consent.json",
    "runner.lock",
}
PRIVATE_PARTS = {".env", ".venv", ".git", "__pycache__"}
EXPECTED_RUNTIME_DEPENDENCIES = {"textual<9,>=8.2.8"}


def _run(
    argv: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv,
        cwd=cwd,
        env=env,
        text=True,
        capture_output=True,
        check=True,
    )


def _project_metadata() -> tuple[str, str]:
    raw = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    project = raw["project"]
    return str(project["name"]), str(project["version"])


def _source_version() -> str:
    text = (ROOT / "src" / "byte_bot" / "__init__.py").read_text(
        encoding="utf-8"
    )
    match = re.search(r'^__version__\s*=\s*"([^"]+)"\s*$', text, re.MULTILINE)
    if match is None:
        raise RuntimeError("source __version__ is missing")
    return match.group(1)


def _installer_version() -> str:
    installer = ROOT / "install.sh"
    text = installer.read_text(encoding="utf-8")
    match = re.search(r'^DEFAULT_VERSION="([^"]+)"\s*$', text, re.MULTILINE)
    if match is None:
        raise RuntimeError("installer default version is missing")
    if os.name != "nt" and installer.stat().st_mode & 0o111 == 0:
        raise RuntimeError("installer is not executable")
    return match.group(1)


def _artifact_paths(dist: Path, name: str, version: str) -> tuple[Path, Path]:
    wheel = dist / f"{name.replace('-', '_')}-{version}-py3-none-any.whl"
    sdist = dist / f"{name.replace('-', '_')}-{version}.tar.gz"
    if not wheel.is_file() or not sdist.is_file():
        raise RuntimeError(
            f"expected exactly named wheel/sdist for {name} {version} in {dist}"
        )
    return wheel, sdist


def _forbidden_member(name: str) -> bool:
    path = Path(name)
    lowered = {part.lower() for part in path.parts}
    if lowered & PRIVATE_PARTS:
        return True
    basename = path.name.lower()
    if basename in PRIVATE_BASENAMES:
        return True
    return any(
        token in basename
        for token in (".pem", ".key", ".p12", ".pfx", ".secret", ".credentials")
    )


def _inspect_wheel(wheel: Path, project_name: str, version: str) -> None:
    with zipfile.ZipFile(wheel) as archive:
        names = archive.namelist()
        if any(_forbidden_member(name) for name in names):
            raise RuntimeError("wheel contains a private-state/secret-like path")
        if any(name.startswith(("tests/", "docs/", "contrib/", "scripts/")) for name in names):
            raise RuntimeError("wheel contains development/contrib files")
        if not all(
            name.startswith("byte_bot/")
            or ".dist-info/" in name
            for name in names
        ):
            raise RuntimeError("wheel contains an unexpected top-level path")

        metadata_name = next(
            (name for name in names if name.endswith(".dist-info/METADATA")),
            None,
        )
        entry_name = next(
            (name for name in names if name.endswith(".dist-info/entry_points.txt")),
            None,
        )
        license_name = next(
            (
                name
                for name in names
                if ".dist-info/licenses/" in name and name.endswith("/LICENSE")
            ),
            None,
        )
        if metadata_name is None or entry_name is None or license_name is None:
            raise RuntimeError("wheel metadata/license/entry points are incomplete")

        metadata_text = archive.read(metadata_name).decode("utf-8")
        metadata = Parser().parsestr(metadata_text)
        if metadata.get("Name") != project_name:
            raise RuntimeError("wheel project name does not match pyproject")
        if metadata.get("Version") != version:
            raise RuntimeError("wheel version does not match pyproject")
        if metadata.get("Requires-Python") != ">=3.12":
            raise RuntimeError("wheel Requires-Python drifted")
        if metadata.get("License") != "MIT":
            raise RuntimeError("wheel license metadata drifted")
        runtime_dependencies = set(metadata.get_all("Requires-Dist") or ())
        if runtime_dependencies != EXPECTED_RUNTIME_DEPENDENCIES:
            raise RuntimeError(
                "wheel runtime dependencies drifted: "
                f"expected {sorted(EXPECTED_RUNTIME_DEPENDENCIES)}, "
                f"got {sorted(runtime_dependencies)}"
            )
        readme_body = metadata.get_payload()
        if not isinstance(readme_body, str) or "# byte-bot" not in readme_body:
            raise RuntimeError("README content is missing from wheel metadata")

        entries = archive.read(entry_name).decode("utf-8")
        expected = {"byte-bot = byte_bot.cli:main"}
        installed = {
            line.strip()
            for line in entries.splitlines()
            if line.strip() and not line.startswith("[")
        }
        if installed != expected:
            raise RuntimeError(
                f"wheel console entry points drifted: expected {sorted(expected)}, "
                f"got {sorted(installed)}"
            )


def _inspect_sdist(sdist: Path, project_name: str, version: str) -> None:
    prefix = f"{project_name.replace('-', '_')}-{version}/"
    with tarfile.open(sdist, "r:gz") as archive:
        names = archive.getnames()
        if any(_forbidden_member(name) for name in names):
            raise RuntimeError("sdist contains a private-state/secret-like path")
        allowed_root = {".gitignore", "README.md", "LICENSE", "pyproject.toml", "PKG-INFO"}
        for member in archive.getmembers():
            relative = member.name.removeprefix(prefix)
            if member.isdir():
                continue
            if not member.isfile() or not (
                relative in allowed_root or relative.startswith("src/byte_bot/")
            ):
                raise RuntimeError("sdist contains a non-distribution member")
        required = {
            prefix + "pyproject.toml",
            prefix + "README.md",
            prefix + "LICENSE",
            prefix + "src/byte_bot/__init__.py",
            prefix + "src/byte_bot/cli.py",
        }
        missing = sorted(required - set(names))
        if missing:
            raise RuntimeError(f"sdist is missing required files: {missing}")
        if not any(name.startswith(prefix + "src/byte_bot/") for name in names):
            raise RuntimeError("sdist does not contain the package source")


def _write_fixture(root: Path) -> tuple[Path, Path]:
    config_dir = root / "config"
    state_dir = root / "state"
    config_dir.mkdir(mode=0o700, parents=True)
    state_dir.mkdir(mode=0o700, parents=True)
    config_file = config_dir / "config.json"
    state_file = state_dir / "state.json"
    snapshot_file = state_dir / "snapshot.json"
    config = {
        "schema": 2,
        "machine_name": "Distribution smoke",
        "collection_seconds": 5,
        "projects": [{"id": "smoke", "name": "Smoke project", "roots": []}],
        "sources": [],
        "transports": [],
    }
    snapshot = {
        "schema_version": 1,
        "generated_at": "2026-09-19T00:00:00Z",
        "machine": {"id": "machine-smoke", "display_name": "Distribution smoke"},
        "projects": [
            {
                "id": "smoke",
                "label": "Smoke project",
                "roots": [],
                "worktrees": [],
                "adapter_instance_ids": [],
            }
        ],
        "adapters": [],
        "sessions": [],
        "blockers": [],
        "checks": [],
        "events": [],
        "source_health": [],
        "errors": [],
        "warnings": [],
        "omitted_sessions": 0,
        "omitted_events": 0,
    }
    for path, value in ((config_file, config), (snapshot_file, snapshot)):
        path.write_text(json.dumps(value) + "\n", encoding="utf-8")
        path.chmod(0o600)
    return config_file, state_file
def _venv_python(venv: Path) -> Path:
    if os.name == "nt":
        return venv / "Scripts" / "python.exe"
    return venv / "bin" / "python"


def _venv_bin(venv: Path, command: str) -> Path:
    if os.name == "nt":
        return venv / "Scripts" / f"{command}.exe"
    return venv / "bin" / command


def _smoke_install(artifact: Path, label: str) -> None:
    with tempfile.TemporaryDirectory(prefix=f"byte-bot-{label}-") as tmp:
        root = Path(tmp)
        venv = root / "venv"
        outside = root / "outside-checkout"
        outside.mkdir()
        _run(["uv", "venv", "--python", sys.executable, str(venv)])
        python = _venv_python(venv)
        _run(
            [
                "uv",
                "pip",
                "install",
                "--python",
                str(python),
                "--no-cache",
                str(artifact.resolve()),
            ],
            cwd=outside,
        )

        clean_env = {
            key: value
            for key, value in os.environ.items()
            if key not in {"PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV"}
        }
        clean_env["PYTHONDONTWRITEBYTECODE"] = "1"

        for command in ("byte-bot",):
            executable = _venv_bin(venv, command)
            if not executable.is_file():
                raise RuntimeError(f"{label}: missing installed entry point {command}")
            help_result = _run(
                [str(executable), "--help"],
                cwd=outside,
                env=clean_env,
            )
            if "usage:" not in help_result.stdout.lower():
                raise RuntimeError(f"{label}: {command} --help did not run")

        _, expected_version = _project_metadata()
        cli_version = _run(
            [str(_venv_bin(venv, "byte-bot")), "--version"],
            cwd=outside,
            env=clean_env,
        )
        if cli_version.stdout.strip() != f"byte-bot {expected_version}":
            raise RuntimeError(f"{label}: byte-bot --version drifted")

        version_result = _run(
            [
                str(python),
                "-c",
                (
                    "import pathlib, byte_bot; "
                    "print(byte_bot.__version__); "
                    "print(pathlib.Path(byte_bot.__file__).resolve())"
                ),
            ],
            cwd=outside,
            env=clean_env,
        )
        lines = version_result.stdout.splitlines()
        if len(lines) != 2:
            raise RuntimeError(f"{label}: installed package identity output malformed")
        if lines[0] != expected_version:
            raise RuntimeError(f"{label}: installed package version drifted")
        imported = Path(lines[1])
        try:
            imported.relative_to(ROOT)
        except ValueError:
            pass
        else:
            raise RuntimeError(f"{label}: import fell back to the source checkout")

        config_file, state_file = _write_fixture(root / "fixture")
        smoke_env = dict(clean_env)
        smoke_env["BYTE_BOT_CONFIG"] = str(config_file)
        smoke_env["BYTE_BOT_STATE"] = str(state_file)
        status = _run(
            [str(_venv_bin(venv, "byte-bot")), "status", "smoke", "--json"],
            cwd=outside,
            env=smoke_env,
        )
        payload = json.loads(status.stdout)
        if payload.get("query") != {"kind": "status", "project_id": "smoke"}:
            raise RuntimeError(f"{label}: installed status JSON smoke failed")
        projects = payload.get("projects")
        if not isinstance(projects, list) or not projects or projects[0].get("id") != "smoke":
            raise RuntimeError(f"{label}: installed status JSON project missing")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("dist", type=Path)
    parser.add_argument(
        "--inspect-only",
        action="store_true",
        help="inspect artifact inventory/metadata without isolated installs",
    )
    args = parser.parse_args()

    project_name, version = _project_metadata()
    if _source_version() != version:
        raise RuntimeError("source __version__ does not match pyproject")
    if _installer_version() != version:
        raise RuntimeError("installer default version does not match pyproject")
    wheel, sdist = _artifact_paths(args.dist, project_name, version)
    _inspect_wheel(wheel, project_name, version)
    _inspect_sdist(sdist, project_name, version)

    if not args.inspect_only:
        _smoke_install(wheel, "wheel")
        _smoke_install(sdist, "sdist")

    print(
        f"distribution check passed: {wheel.name} + {sdist.name}"
        + (" (inventory only)" if args.inspect_only else " (isolated installs)")
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
