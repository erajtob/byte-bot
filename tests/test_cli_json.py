"""B19 typed local CLI JSON and snapshot-backed rendering tests."""

from __future__ import annotations

import io
import json
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from byte_bot.cli import (
    _live,
    _render_typed_snapshot,
    _snapshot_json_view,
    build_parser,
    main,
)
from byte_bot.config import Config, ProjectConfig
from byte_bot.model import (
    CollectionError,
    Freshness,
    Lifecycle,
    Machine,
    Project,
    Session,
    Snapshot,
)


class TtyBuffer(io.StringIO):
    def isatty(self) -> bool:
        return True


def config() -> Config:
    return Config(
        projects=(
            ProjectConfig("alpha", "Alpha"),
            ProjectConfig("beta", "Beta"),
        )
    )


def snapshot(*, partial: bool = False, stale: bool = False) -> Snapshot:
    now = datetime.now(UTC)
    generated = now - timedelta(minutes=10) if stale else now
    return Snapshot(
        machine=Machine(id="machine-1", display_name="Local machine"),
        generated_at=generated,
        projects=(
            Project(id="alpha", label="Alpha"),
            Project(id="beta", label="Beta"),
        ),
        sessions=(
            Session(
                id="session-alpha",
                adapter_instance_id="adapter-alpha",
                native_id="native-alpha",
                work_id="work-alpha",
                project_id="alpha",
                lifecycle=Lifecycle.UNKNOWN,
                freshness=Freshness.STALE if stale else Freshness.UNKNOWN,
                observed_at=now,
            ),
            Session(
                id="session-beta",
                adapter_instance_id="adapter-beta",
                native_id="native-beta",
                work_id="work-beta",
                project_id="beta",
                lifecycle=Lifecycle.RUNNING,
                freshness=Freshness.FRESH,
                observed_at=now,
            ),
        ),
        errors=(
            (
                CollectionError(
                    code="source_unavailable",
                    message="source unavailable",
                    source_id="adapter-alpha",
                ),
            )
            if partial
            else ()
        ),
        omitted_sessions=2,
        omitted_events=3,
    )


class ParserContractTests(unittest.TestCase):
    def test_json_flags_exist_for_status_agents_projects(self) -> None:
        status = build_parser().parse_args(["status", "alpha", "--json"])
        agents = build_parser().parse_args(["agents", "alpha", "--json"])
        projects = build_parser().parse_args(["projects", "--json"])
        self.assertTrue(status.json)
        self.assertTrue(agents.json)
        self.assertTrue(projects.json)

    def test_status_json_cannot_be_combined_with_watch(self) -> None:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = main(["status", "--json", "--watch"])
        self.assertEqual(code, 2)
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("cannot be combined", stderr.getvalue())


class JsonOutputTests(unittest.TestCase):
    def test_status_json_is_exact_one_object_with_nulls_and_project_filter(self) -> None:
        snap = snapshot()
        with patch("byte_bot.cli._load_local_snapshot", return_value=(config(), snap)):
            stdout = io.StringIO()
            stderr = io.StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                code = main(["status", "alpha", "--json"])

        self.assertEqual(code, 0)
        self.assertEqual(stderr.getvalue(), "")
        lines = stdout.getvalue().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertNotIn("\x1b", lines[0])

        payload = json.loads(lines[0])
        self.assertEqual(payload["schema_version"], 1)
        self.assertEqual(payload["query"], {"kind": "status", "project_id": "alpha"})
        self.assertEqual([item["id"] for item in payload["projects"]], ["alpha"])
        self.assertEqual([item["id"] for item in payload["sessions"]], ["session-alpha"])
        session = payload["sessions"][0]
        self.assertEqual(session["lifecycle"], "UNKNOWN")
        self.assertEqual(session["freshness"], "UNKNOWN")
        self.assertIsNone(session["title"])
        self.assertIsNone(session["model"])
        self.assertIsNone(session["provider"])
        self.assertIsNone(session["last_activity_at"])
        self.assertIsNone(session["usage"])
        self.assertEqual(payload["errors"], [])
        self.assertEqual(payload["omitted_sessions"], 2)
        self.assertEqual(payload["omitted_events"], 3)

        expected = _snapshot_json_view(snap, kind="status", project_id="alpha")
        expected_line = json.dumps(
            expected,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        self.assertEqual(lines[0], expected_line)

    def test_agents_json_contains_sessions_but_not_status_sections(self) -> None:
        with patch(
            "byte_bot.cli._load_local_snapshot",
            return_value=(config(), snapshot()),
        ):
            stdout = io.StringIO()
            with redirect_stdout(stdout):
                code = main(["agents", "alpha", "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload["query"]["kind"], "agents")
        self.assertEqual([item["id"] for item in payload["sessions"]], ["session-alpha"])
        self.assertEqual(payload["blockers"], [])
        self.assertEqual(payload["checks"], [])
        self.assertEqual(payload["source_health"], [])

    def test_projects_json_contains_projects_and_empty_entity_views(self) -> None:
        with patch(
            "byte_bot.cli._load_local_snapshot",
            return_value=(config(), snapshot()),
        ):
            stdout = io.StringIO()
            with redirect_stdout(stdout):
                code = main(["projects", "--json"])
        self.assertEqual(code, 0)
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload["query"], {"kind": "projects", "project_id": None})
        self.assertEqual([item["id"] for item in payload["projects"]], ["alpha", "beta"])
        self.assertEqual(payload["sessions"], [])
        self.assertEqual(payload["blockers"], [])
        self.assertEqual(payload["checks"], [])

    def test_partial_snapshot_emits_json_and_returns_one(self) -> None:
        with patch(
            "byte_bot.cli._load_local_snapshot",
            return_value=(config(), snapshot(partial=True)),
        ):
            stdout = io.StringIO()
            stderr = io.StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                code = main(["status", "--json"])
        self.assertEqual(code, 1)
        self.assertEqual(stderr.getvalue(), "")
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload["errors"][0]["code"], "source_unavailable")

    def test_missing_snapshot_has_no_json_stdout(self) -> None:
        with patch(
            "byte_bot.cli._load_local_snapshot",
            return_value=(config(), None),
        ):
            stdout = io.StringIO()
            stderr = io.StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                code = main(["agents", "--json"])
        self.assertEqual(code, 1)
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("cached snapshot unavailable", stderr.getvalue())

    def test_unknown_project_is_usage_error_not_json(self) -> None:
        with patch(
            "byte_bot.cli._load_local_snapshot",
            return_value=(config(), snapshot()),
        ):
            stdout = io.StringIO()
            stderr = io.StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                code = main(["status", "../../tmp", "--json"])
        self.assertEqual(code, 2)
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("Unknown project", stderr.getvalue())


class TypedTextTests(unittest.TestCase):
    def test_stale_unknown_snapshot_text_is_typed(self) -> None:
        with patch(
            "byte_bot.cli._load_local_snapshot",
            return_value=(config(), snapshot(stale=True)),
        ):
            text = _render_typed_snapshot("status", "alpha")
        assert text is not None
        self.assertIn("cached", text)
        self.assertIn("UNKNOWN", text)
        self.assertIn("STALE", text)


class TerminalBehaviorTests(unittest.TestCase):
    def test_no_color_preserves_tty_restoration_without_semantic_color(self) -> None:
        output = TtyBuffer()
        with (
            patch("byte_bot.cli.sys.stdout", output),
            patch("byte_bot.cli._render_local_status", return_value="READY"),
            patch("byte_bot.cli.time.sleep", side_effect=KeyboardInterrupt),
            patch.dict(os.environ, {"TERM": "xterm-256color", "NO_COLOR": "1"}, clear=False),
        ):
            self.assertEqual(_live(None, 2.0), 0)
        rendered = output.getvalue()
        self.assertIn("\x1b[?1049h\x1b[?25l", rendered)
        self.assertNotIn("\x1b[32;1mREADY", rendered)
        self.assertTrue(rendered.endswith("\x1b[?25h\x1b[?1049l"))

    def test_term_dumb_uses_no_terminal_controls_even_when_isatty(self) -> None:
        output = TtyBuffer()
        with (
            patch("byte_bot.cli.sys.stdout", output),
            patch("byte_bot.cli._render_local_status", return_value="READY"),
            patch("byte_bot.cli.time.sleep", side_effect=KeyboardInterrupt),
            patch.dict(os.environ, {"TERM": "dumb"}, clear=False),
        ):
            self.assertEqual(_live(None, 2.0), 0)
        rendered = output.getvalue()
        self.assertNotIn("\x1b[?1049h", rendered)
        self.assertNotIn("\x1b[H\x1b[2J", rendered)
        self.assertNotIn("\x1b[32;1m", rendered)

    def test_non_tty_has_no_terminal_controls(self) -> None:
        output = io.StringIO()
        with (
            patch("byte_bot.cli.sys.stdout", output),
            patch("byte_bot.cli._render_local_status", return_value="READY"),
            patch("byte_bot.cli.time.sleep", side_effect=KeyboardInterrupt),
        ):
            self.assertEqual(_live(None, 2.0), 0)
        self.assertNotIn("\x1b", output.getvalue())

    def test_terminal_restores_after_render_exception(self) -> None:
        output = TtyBuffer()
        with (
            patch("byte_bot.cli.sys.stdout", output),
            patch(
                "byte_bot.cli._render_local_status",
                side_effect=RuntimeError("synthetic render failure"),
            ),
            patch.dict(os.environ, {"TERM": "xterm-256color"}, clear=False),
            self.assertRaises(RuntimeError),
        ):
            _live(None, 2.0)
        rendered = output.getvalue()
        self.assertTrue(rendered.startswith("\x1b[?1049h\x1b[?25l"))
        self.assertTrue(rendered.endswith("\x1b[?25h\x1b[?1049l"))


if __name__ == "__main__":
    unittest.main()
