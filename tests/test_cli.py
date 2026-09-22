from __future__ import annotations

import contextlib
import io
import unittest
from pathlib import Path
from unittest.mock import patch

from byte_bot.cli import (
    _live,
    _resolve_snapshot_project_id,
    _self_update,
    _style_terminal_status,
    build_parser,
)
from byte_bot.config import Config, ProjectConfig
from byte_bot.model import Machine, Project, Snapshot
from byte_bot.updater import UpdateError, UpdateResult


class CliTests(unittest.TestCase):
    def test_global_version_is_machine_readable(self) -> None:
        output = io.StringIO()
        with (
            patch("sys.stdout", output),
            self.assertRaises(SystemExit) as caught,
        ):
            build_parser().parse_args(["--version"])
        self.assertEqual(caught.exception.code, 0)
        self.assertRegex(output.getvalue(), r"^byte-bot [0-9]+\.[0-9]+\.[0-9]+")

    def test_live_subcommand_defaults_to_two_seconds(self) -> None:
        args = build_parser().parse_args(["live"])
        self.assertEqual(args.command, "live")
        self.assertEqual(args.interval, 2.0)

    def test_update_subcommand_is_simple(self) -> None:
        args = build_parser().parse_args(["update"])
        self.assertEqual(args.command, "update")

    def test_self_update_reports_version_change_and_service_restart(self) -> None:
        output = io.StringIO()
        with (
            patch(
                "byte_bot.cli.resolve_console_executable",
                return_value=Path("/home/test/.local/bin/byte-bot"),
            ),
            patch("byte_bot.cli._installed_version", return_value="0.1.0"),
            patch(
                "byte_bot.updater.update_byte",
                return_value=UpdateResult(
                    before="0.1.0",
                    after="0.2.0",
                    service_restarted=True,
                ),
            ),
            contextlib.redirect_stdout(output),
        ):
            self.assertEqual(_self_update(), 0)

        self.assertIn("Byte updated: 0.1.0 → 0.2.0", output.getvalue())
        self.assertIn("user service was restarted", output.getvalue())

    def test_self_update_refusal_is_actionable(self) -> None:
        error = io.StringIO()
        with (
            patch(
                "byte_bot.cli.resolve_console_executable",
                return_value=Path("/checkout/.venv/bin/byte-bot"),
            ),
            patch("byte_bot.cli._installed_version", return_value="0.1.0"),
            patch(
                "byte_bot.updater.update_byte",
                side_effect=UpdateError(
                    "This Byte is not a normal installed copy, so it will not update itself."
                ),
            ),
            contextlib.redirect_stderr(error),
        ):
            self.assertEqual(_self_update(), 1)

        self.assertIn("Update stopped:", error.getvalue())
        self.assertIn("not a normal installed copy", error.getvalue())

    def test_local_snapshot_selector_can_target_unassigned_group(self) -> None:
        config = Config(
            projects=(ProjectConfig("alpha", "Alpha"),),
            schema=2,
        )
        snapshot = Snapshot(
            machine=Machine(id="machine", display_name="Machine"),
            projects=(
                Project(id="alpha", label="Alpha"),
                Project(id="__local-unassigned__", label="Other / unassigned"),
            ),
        )

        self.assertEqual(
            _resolve_snapshot_project_id(config, snapshot, "Other / unassigned"),
            "__local-unassigned__",
        )

    def test_status_watch_mode(self) -> None:
        args = build_parser().parse_args(["status", "alpha", "--watch", "--interval", "1.5"])
        self.assertEqual(args.command, "status")
        self.assertTrue(args.watch)
        self.assertEqual(args.project, "alpha")
        self.assertEqual(args.interval, 1.5)


class TtyBuffer(io.StringIO):
    def isatty(self) -> bool:
        return True


class LiveRenderTests(unittest.TestCase):
    def test_terminal_style_adds_semantic_color(self) -> None:
        text = "╭─ READY ─╮\n◆ STALE worker\n• M src/example.py\nByte is waiting"
        styled = _style_terminal_status(text)
        self.assertIn("\x1b[36;1m", styled)
        self.assertIn("\x1b[32;1mREADY\x1b[0m", styled)
        self.assertIn("\x1b[33;1mSTALE\x1b[0m", styled)
        self.assertIn("\x1b[33m• M src/example.py\x1b[0m", styled)
        self.assertIn("\x1b[35;1mByte\x1b[0m", styled)

    def test_terminal_style_sanitizes_before_adding_own_ansi(self) -> None:
        styled = _style_terminal_status("READY\x1b]52;c;clipboard\x07\nnormal")
        self.assertNotIn("clipboard", styled)
        self.assertNotIn("\x1b]", styled)
        self.assertIn("\x1b[32;1mREADY\x1b[0m", styled)
        self.assertIn("normal", styled)

    def test_live_uses_alt_screen_and_restores_terminal(self) -> None:
        output = TtyBuffer()
        with (
            patch("byte_bot.cli.sys.stdout", output),
            patch("byte_bot.cli._render_local_status", return_value="frame"),
            patch("byte_bot.cli.time.sleep", side_effect=KeyboardInterrupt),
        ):
            self.assertEqual(_live(None, 2.0), 0)
        rendered = output.getvalue()
        self.assertTrue(rendered.startswith("\x1b[?1049h\x1b[?25l"))
        self.assertIn("\x1b[H\x1b[2Jframe", rendered)
        self.assertTrue(rendered.endswith("\x1b[?25h\x1b[?1049l"))

    def test_live_repaints_without_collecting_every_frame(self) -> None:
        output = TtyBuffer()
        sleeps = iter((None, KeyboardInterrupt()))

        def fake_sleep(_: float) -> None:
            result = next(sleeps)
            if isinstance(result, BaseException):
                raise result

        with (
            patch("byte_bot.cli.sys.stdout", output),
            patch(
                "byte_bot.cli._render_local_status",
                return_value="cached frame",
            ) as render,
            patch("byte_bot.cli.time.monotonic", side_effect=(0.0, 2.0)),
            patch("byte_bot.cli.time.sleep", side_effect=fake_sleep),
        ):
            self.assertEqual(_live(None, 2.0), 0)
        self.assertEqual(render.call_count, 1)
        self.assertEqual(output.getvalue().count("cached frame"), 2)
