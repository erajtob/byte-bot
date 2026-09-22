"""B21 bounded metadata-only discovery tests."""

from __future__ import annotations

import io
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from byte_bot.cli import main
from byte_bot.discovery import (
    CandidateState,
    DiscoveryScope,
    default_scope,
    discover,
)


class DiscoveryTests(unittest.TestCase):
    def test_fake_home_and_executable_inventory_find_hints_without_enrollment(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            bin_dir = root / "bin"
            home.mkdir()
            bin_dir.mkdir()
            (home / ".codex").mkdir()
            executable = bin_dir / "opencode"
            executable.write_text("#!/bin/sh\\nexit 99\\n", encoding="utf-8")
            executable.chmod(0o755)

            result = discover(
                DiscoveryScope(
                    home=home,
                    executable_path=str(bin_dir),
                )
            )
            by_key = {candidate.key: candidate for candidate in result.candidates}
            self.assertEqual(by_key["tool:opencode"].state, CandidateState.FOUND)
            self.assertTrue(
                any(
                    str(executable) in item
                    for item in by_key["tool:opencode"].evidence
                )
            )
            self.assertEqual(by_key["tool:codex"].state, CandidateState.FOUND)
            self.assertFalse(by_key["tool:opencode"].monitored)
            self.assertFalse(by_key["tool:codex"].monitored)
            self.assertIn(
                "nothing yet; setup must select a reviewed source",
                by_key["tool:opencode"].would_read,
            )

    def test_explicit_existing_and_missing_roots_are_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace = root / "project"
            missing = root / "missing"
            workspace.mkdir()
            result = discover(
                DiscoveryScope(
                    home=root / "empty-home",
                    executable_path="",
                    roots=(workspace, missing),
                ),
                which=lambda _exe, _path: None,
            )
            roots = [
                candidate
                for candidate in result.candidates
                if candidate.key.startswith("root:")
            ]
            self.assertEqual(len(roots), 2)
            self.assertEqual(roots[0].state, CandidateState.FOUND)
            self.assertEqual(roots[0].likely_project, "project")
            self.assertFalse(roots[0].monitored)
            self.assertEqual(roots[1].state, CandidateState.NOT_FOUND)
            self.assertIsNone(roots[1].likely_project)

    def test_permission_denied_is_visible_unknown_not_exception(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            home.mkdir()

            def fake_stat(path: Path) -> os.stat_result:
                if path == home / ".gemini":
                    raise PermissionError("denied")
                raise FileNotFoundError(path)

            result = discover(
                DiscoveryScope(home=home, executable_path=""),
                which=lambda _exe, _path: None,
                stat_path=fake_stat,
            )
            candidate = next(
                item for item in result.candidates if item.key == "tool:gemini"
            )
            self.assertEqual(candidate.state, CandidateState.NO_ACCESS)
            self.assertIn("cannot inspect metadata", candidate.evidence[0])

    def test_symlink_root_is_not_followed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "target"
            target.mkdir()
            link = root / "link"
            link.symlink_to(target, target_is_directory=True)

            result = discover(
                DiscoveryScope(
                    home=root / "home",
                    executable_path="",
                    roots=(link,),
                ),
                which=lambda _exe, _path: None,
            )
            candidate = next(
                item for item in result.candidates if item.key == "root:0"
            )
            self.assertEqual(candidate.state, CandidateState.UNSUPPORTED)
            self.assertIn("symlink not followed", candidate.evidence[0])

    def test_candidate_limit_is_bounded_and_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            roots = []
            for index in range(4):
                path = root / f"p{index}"
                path.mkdir()
                roots.append(path)

            result = discover(
                DiscoveryScope(
                    home=root / "home",
                    executable_path="",
                    roots=tuple(roots),
                    max_candidates=2,
                ),
                which=lambda _exe, _path: None,
            )
            self.assertEqual(len(result.candidates), 2)
            self.assertTrue(result.truncated)

    def test_time_budget_stops_checks(self) -> None:
        ticks = iter((0.0, 1.0, 2.0, 3.0))

        result = discover(
            DiscoveryScope(
                home=Path("/does/not/matter"),
                executable_path="",
                time_budget_seconds=0.5,
            ),
            which=lambda _exe, _path: None,
            monotonic=lambda: next(ticks),
        )
        self.assertTrue(result.timed_out)
        self.assertEqual(result.candidates, ())

    def test_process_flag_is_explicitly_unsupported_without_inspection(self) -> None:
        result = discover(
            DiscoveryScope(
                home=Path("/does/not/matter"),
                executable_path="",
                include_processes=True,
            ),
            which=lambda _exe, _path: None,
            stat_path=lambda path: (_ for _ in ()).throw(FileNotFoundError(path)),
        )
        self.assertIsNotNone(result.process_note)
        assert result.process_note is not None
        self.assertIn("no process table was inspected", result.process_note)

    def test_discovery_does_not_read_candidate_contents(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            state_dir = home / ".claude"
            state_dir.mkdir(parents=True)
            secret = state_dir / "conversation.jsonl"
            secret.write_text("do-not-read", encoding="utf-8")
            before = secret.stat()

            result = discover(
                DiscoveryScope(home=home, executable_path=""),
                which=lambda _exe, _path: None,
            )
            self.assertTrue(
                any(item.key == "tool:claude" for item in result.candidates)
            )
            after = secret.stat()
            self.assertEqual(before.st_size, after.st_size)
            self.assertEqual(secret.read_text(encoding="utf-8"), "do-not-read")


class DiscoveryCliTests(unittest.TestCase):
    def test_cli_output_says_found_not_monitored_and_makes_no_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            workspace = root / "workspace"
            config_home = root / "config"
            state_home = root / "state"
            home.mkdir()
            workspace.mkdir()

            stdout = io.StringIO()
            stderr = io.StringIO()
            with (
                patch.dict(
                    os.environ,
                    {
                        "HOME": str(home),
                        "PATH": "",
                        "XDG_CONFIG_HOME": str(config_home),
                        "XDG_STATE_HOME": str(state_home),
                    },
                    clear=False,
                ),
                redirect_stdout(stdout),
                redirect_stderr(stderr),
            ):
                code = main(["discover", str(workspace)])

            self.assertEqual(code, 0)
            self.assertEqual(stderr.getvalue(), "")
            output = stdout.getvalue()
            self.assertIn("read-only hints", output)
            self.assertIn("not automatically monitored", output)
            self.assertIn("Nothing was enrolled or changed.", output)
            self.assertFalse(config_home.exists())
            self.assertFalse(state_home.exists())

    def test_cli_process_request_reports_no_process_inspection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            stdout = io.StringIO()
            with (
                patch.dict(
                    os.environ,
                    {"HOME": tmp, "PATH": ""},
                    clear=False,
                ),
                redirect_stdout(stdout),
            ):
                code = main(["discover", "--processes"])
            self.assertEqual(code, 0)
            self.assertIn(
                "no process table was inspected",
                stdout.getvalue(),
            )


class ScopeValidationTests(unittest.TestCase):
    def test_default_scope_uses_fake_home_and_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(
                os.environ,
                {"HOME": tmp, "PATH": "/fake/bin"},
                clear=False,
            ):
                scope = default_scope()
            self.assertEqual(scope.home, Path(tmp))
            self.assertEqual(scope.executable_path, "/fake/bin")

    def test_bounds_reject_invalid_limits(self) -> None:
        with self.assertRaises(ValueError):
            DiscoveryScope(
                home=Path("/tmp"),
                executable_path="",
                max_candidates=101,
            )
        with self.assertRaises(ValueError):
            DiscoveryScope(
                home=Path("/tmp"),
                executable_path="",
                time_budget_seconds=0,
            )


if __name__ == "__main__":
    unittest.main()
