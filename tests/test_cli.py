from __future__ import annotations

import contextlib
import io
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import byte_bot.cli as cli
from byte_bot.cli import (
    _live,
    _resolve_snapshot_project_id,
    _self_update,
    _style_terminal_status,
    build_parser,
    main,
)
from byte_bot.config import Config, ProjectConfig
from byte_bot.model import Machine, Project, Snapshot
from byte_bot.updater import UpdateError, UpdateResult


class TuiTelegramCliTests(unittest.TestCase):
    def test_tui_telegram_status_requires_enabled_transport_pair_and_private_token(self) -> None:
        fake_config = Mock()
        with (
            patch.object(cli, "load_config", return_value=fake_config),
            patch.object(cli, "telegram_transport_enabled", return_value=True),
            patch.object(cli, "configured_token_path", return_value=Path("/tmp/token")),
            patch.object(cli, "validate_private_file", return_value=True),
            patch.object(
                cli,
                "load_json",
                return_value={"chat_id": 1, "user_id": 2, "bot_id": 3},
            ),
        ):
            self.assertTrue(cli._telegram_tui_configured())

        with (
            patch.object(cli, "load_config", return_value=fake_config),
            patch.object(cli, "telegram_transport_enabled", return_value=False),
        ):
            self.assertFalse(cli._telegram_tui_configured())

    def test_tui_telegram_setup_stops_and_restores_active_byte_service(self) -> None:
        calls: list[str] = []
        with (
            patch.object(cli, "_service_active", return_value=True),
            patch.object(cli, "stop_service", side_effect=lambda: calls.append("stop")),
            patch.object(
                cli,
                "_setup_telegram_guided",
                side_effect=lambda repair: calls.append(f"setup:{repair}") or 0,
            ),
            patch.object(
                cli,
                "_ensure_background_service",
                side_effect=lambda: calls.append("start") or True,
            ),
            patch.object(cli, "_telegram_tui_configured", return_value=True),
        ):
            self.assertTrue(cli._setup_telegram_from_tui())

        self.assertEqual(calls, ["stop", "setup:False", "start"])

    def test_tui_telegram_cancel_restores_previously_active_service(self) -> None:
        calls: list[str] = []
        with (
            patch.object(cli, "_service_active", return_value=True),
            patch.object(cli, "stop_service", side_effect=lambda: calls.append("stop")),
            patch.object(
                cli,
                "_setup_telegram_guided",
                side_effect=lambda repair: calls.append(f"setup:{repair}") or 2,
            ),
            patch.object(
                cli,
                "_ensure_background_service",
                side_effect=lambda: calls.append("start") or True,
            ),
        ):
            self.assertFalse(cli._setup_telegram_from_tui())

        self.assertEqual(calls, ["stop", "setup:False", "start"])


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

    def test_main_runs_legacy_opencode_cleanup_before_version(self) -> None:
        output = io.StringIO()
        with (
            patch("byte_bot.cli.migrate_legacy_opencode_auth") as migrate,
            patch("sys.stdout", output),
            self.assertRaises(SystemExit) as caught,
        ):
            main(["--version"])
        self.assertEqual(caught.exception.code, 0)
        migrate.assert_called_once_with()
        self.assertRegex(output.getvalue(), r"^byte-bot [0-9]+\.[0-9]+\.[0-9]+")

    def test_main_stops_when_legacy_opencode_cleanup_is_unsafe(self) -> None:
        error = io.StringIO()
        with (
            patch(
                "byte_bot.cli.migrate_legacy_opencode_auth",
                side_effect=ValueError("unsafe legacy credential fixture"),
            ),
            contextlib.redirect_stderr(error),
        ):
            self.assertEqual(main(["--version"]), 1)
        self.assertIn("could not migrate obsolete OpenCode credential state", error.getvalue())
        self.assertIn("unsafe legacy credential fixture", error.getvalue())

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
                "byte_bot.updater.find_launcher",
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
                "byte_bot.updater.find_launcher",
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
