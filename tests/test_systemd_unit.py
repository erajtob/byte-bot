"""B34 safe Linux systemd user-unit tests."""

from __future__ import annotations

import io
import shutil
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import byte_bot.cli as cli
import byte_bot.systemd_unit as systemd_unit
from byte_bot.config import Config, ProjectConfig, SourceConfig
from byte_bot.systemd_unit import (
    SystemdValidation,
    generate_systemd_user_unit,
    resolve_console_executable,
    source_visibility_warnings,
    validate_systemd_user_unit,
)


class SystemdUnitTests(unittest.TestCase):
    def test_golden_unit_uses_exact_paths_and_hardening(self) -> None:
        config = Config(projects=(), schema=2)
        preview = generate_systemd_user_unit(
            executable=Path('/home/alice/My "Bot"%/byte-bot'),
            config_file=Path("/home/alice/.config/Byte Status%/config.json"),
            state_file=Path("/home/alice/.local/state/Byte Status%/state.json"),
            token_file=Path("/home/alice/.config/Byte Status%/telegram.token"),
            config=config,
        )

        self.assertEqual(
            preview.unit,
            """[Unit]
Description=byte-bot developer status companion
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStart=:"/home/alice/My \\"Bot\\"%%/byte-bot" run
Environment="BYTE_BOT_CONFIG=/home/alice/.config/Byte Status%%/config.json"
Environment="BYTE_BOT_STATE=/home/alice/.local/state/Byte Status%%/state.json"
Environment="PYTHONDONTWRITEBYTECODE=1"
Environment="BYTE_BOT_TOKEN_FILE=/home/alice/.config/Byte Status%%/telegram.token"
WorkingDirectory=%h
Restart=on-failure
RestartSec=5
UMask=0077
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ProtectHome=read-only
ReadWritePaths="/home/alice/.local/state/Byte Status%%"
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=default.target
""",
        )
        self.assertEqual(preview.warnings, ())
        self.assertNotIn("sudo", preview.unit)
        self.assertNotIn("systemctl", preview.unit)
        self.assertNotIn("loginctl", preview.unit)

    def test_generator_rejects_relative_and_newline_paths(self) -> None:
        config = Config(projects=(), schema=2)
        with self.assertRaisesRegex(ValueError, "absolute"):
            generate_systemd_user_unit(
                executable=Path("byte-bot"),
                config_file=Path("/home/a/config.json"),
                state_file=Path("/home/a/state/state.json"),
                config=config,
            )
        with self.assertRaisesRegex(ValueError, "control character"):
            generate_systemd_user_unit(
                executable=Path("/home/a/byte-bot\nInjected=yes"),
                config_file=Path("/home/a/config.json"),
                state_file=Path("/home/a/state/state.json"),
                config=config,
            )

    def test_private_tmp_paths_are_never_silently_weakened(self) -> None:
        source = SourceConfig(
            source_id="codex",
            adapter="codex-exec-jsonl",
            path=Path("/tmp/codex.jsonl"),
        )
        config = Config(projects=(), schema=2, sources=(source,))
        warnings = source_visibility_warnings(config)
        self.assertEqual(len(warnings), 1)
        self.assertIn("PrivateTmp=yes hides host /tmp", warnings[0])

        with self.assertRaisesRegex(ValueError, "PrivateTmp=yes"):
            generate_systemd_user_unit(
                executable=Path("/usr/bin/true"),
                config_file=Path("/etc/hosts"),
                state_file=Path("/tmp/byte-bot/state.json"),
                config=config,
            )

    def test_unreadable_selected_source_is_diagnosed(self) -> None:
        source = SourceConfig(
            source_id="fixture",
            adapter="structured-file",
            path=Path("/etc/hosts"),
            format="snapshot-v1",
        )
        config = Config(projects=(), schema=2, sources=(source,))
        with patch.object(systemd_unit.os, "access", return_value=False):
            warnings = source_visibility_warnings(config)
        self.assertEqual(len(warnings), 1)
        self.assertIn("not readable by the current user", warnings[0])

    def test_project_journal_visibility_is_checked(self) -> None:
        project = ProjectConfig(
            project_id="demo",
            name="Demo",
            journal=Path("/var/tmp/private.log"),
        )
        warnings = source_visibility_warnings(Config(projects=(project,), schema=1))
        self.assertEqual(len(warnings), 1)
        self.assertIn("project:demo", warnings[0])

    def test_generator_has_no_filesystem_side_effect(self) -> None:
        marker = Path("/opt/byte-bot-generator-must-not-create")
        before = marker.exists()
        generate_systemd_user_unit(
            executable=marker / "bin/byte-bot",
            config_file=marker / "config/config.json",
            state_file=marker / "state/state.json",
            config=Config(projects=(), schema=2),
        )
        self.assertEqual(marker.exists(), before)

    @unittest.skipUnless(shutil.which("systemd-analyze"), "systemd-analyze unavailable")
    def test_generated_unit_passes_systemd_analyze_where_available(self) -> None:
        preview = generate_systemd_user_unit(
            executable=Path("/usr/bin/true"),
            config_file=Path("/etc/hosts"),
            state_file=Path("/var/lib/byte-bot-test/state.json"),
            config=Config(projects=(), schema=2),
        )
        result = validate_systemd_user_unit(preview.unit)
        self.assertTrue(result.available)
        self.assertTrue(result.ok, result.detail)


class ConsoleExecutableResolutionTests(unittest.TestCase):
    def test_primary_byte_bot_absolute_path_resolves_without_path_membership(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "byte-bot"
            script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            script.chmod(0o755)
            with patch.object(systemd_unit.shutil, "which", return_value=None):
                self.assertEqual(resolve_console_executable(str(script)), script.resolve())

    def test_path_fallback_prefers_primary_byte_bot_name(self) -> None:
        resolved = Path("/home/test/.local/bin/byte-bot")

        def fake_which(name: str):
            return str(resolved) if name == "byte-bot" else None

        with patch.object(systemd_unit.shutil, "which", side_effect=fake_which):
            self.assertEqual(resolve_console_executable("byte-bot"), resolved.resolve())


class ServiceUnitCliTests(unittest.TestCase):
    def _run(self, *args: str) -> tuple[int, str, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        config = Config(projects=(), schema=2)
        with (
            patch.object(
                cli,
                "config_path",
                return_value=Path("/home/test/.config/byte-bot/config.json"),
            ),
            patch.object(
                cli,
                "state_path",
                return_value=Path("/home/test/.local/state/byte-bot/state.json"),
            ),
            patch.object(cli, "load_config", return_value=config),
            patch.object(
                cli,
                "resolve_console_executable",
                return_value=Path("/home/test/.local/bin/byte-bot"),
            ),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            code = cli.main(["service-unit", *args])
        return code, stdout.getvalue(), stderr.getvalue()

    def test_preview_only_prints_unit_without_validation(self) -> None:
        with patch.object(
            cli,
            "validate_systemd_user_unit",
            side_effect=AssertionError("validation must be opt-in"),
        ):
            code, out, err = self._run()
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertIn("ExecStart=:", out)
        self.assertIn("/home/test/.local/bin/byte-bot", out)
        self.assertNotIn("systemctl", out)

    def test_validate_reports_success_without_installing(self) -> None:
        validation = SystemdValidation(
            available=True,
            ok=True,
            detail="systemd-analyze accepted the generated unit",
        )
        with patch.object(cli, "validate_systemd_user_unit", return_value=validation):
            code, out, err = self._run("--validate")
        self.assertEqual(code, 0)
        self.assertIn("[Service]", out)
        self.assertIn("validation:", err)
        self.assertIn("accepted", err)

    def test_validate_failure_is_nonzero(self) -> None:
        validation = SystemdValidation(
            available=True,
            ok=False,
            detail="bad unit",
        )
        with patch.object(cli, "validate_systemd_user_unit", return_value=validation):
            code, _, err = self._run("--validate")
        self.assertEqual(code, 1)
        self.assertIn("validation failed: bad unit", err)

    def test_non_linux_refuses_without_loading_config(self) -> None:
        with (
            patch.object(cli.sys, "platform", "darwin"),
            patch.object(cli, "load_config", side_effect=AssertionError("must not read config")),
            redirect_stdout(io.StringIO()) as stdout,
            redirect_stderr(io.StringIO()) as stderr,
        ):
            code = cli.main(["service-unit"])
        self.assertEqual(code, 2)
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("Linux/WSL", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
