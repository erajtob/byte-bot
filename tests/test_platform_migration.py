"""B32 explicit macOS platform-path migration tests."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from byte_bot.config import PlatformPaths, load_config
from byte_bot.platform_migration import (
    apply_platform_path_migration,
    plan_platform_path_migration,
)
from byte_bot.storage import (
    load_json,
    read_private_token,
    write_private_json,
    write_private_text,
)


def paths(root: Path) -> PlatformPaths:
    legacy_config = root / "legacy config" / "byte-bot" / "config.json"
    legacy_state = root / "legacy state" / "byte-bot" / "state.json"
    native = root / "Library" / "Application Support" / "byte-bot"
    return PlatformPaths(
        family="macos",
        config_file=legacy_config,
        state_file=legacy_state,
        token_file=legacy_config.with_name("telegram.token"),
        native_config_file=native / "config" / "config.json",
        native_state_file=native / "state" / "state.json",
        native_token_file=native / "config" / "telegram.token",
        legacy_config_file=legacy_config,
        legacy_state_file=legacy_state,
        legacy_token_file=legacy_config.with_name("telegram.token"),
        uses_legacy_xdg=True,
        migration_available=True,
        migration_conflict=False,
        secret_storage_supported=True,
        selection_reason="existing legacy XDG config",
    )


def populate(root: Path) -> PlatformPaths:
    selected = paths(root)
    write_private_json(
        selected.legacy_config_file,
        {
            "schema": 2,
            "machine_name": "Mac fixture",
            "collection_seconds": 5,
            "projects": [],
            "sources": [],
            "transports": [],
        },
    )
    write_private_text(selected.legacy_token_file, "fixture-token\n")
    state_dir = selected.legacy_state_file.parent
    write_private_json(selected.legacy_state_file, {"schema": 1})
    write_private_json(state_dir / "snapshot.json", {"schema_version": 1})
    write_private_json(state_dir / "compatibility.json", {"entries": {}})
    write_private_json(state_dir / "consent.json", {"schema": 1})
    # Explicitly not part of the migration allowlist.
    write_private_text(state_dir / "runner.lock", "leave-me\n")
    write_private_text(state_dir / "unknown.txt", "leave-me-too\n")
    return selected


class PlatformMigrationTests(unittest.TestCase):
    def test_plan_is_read_only_and_lists_only_known_owned_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            selected = populate(Path(tmp))
            before = {
                path: path.read_bytes()
                for path in (
                    selected.legacy_config_file,
                    selected.legacy_token_file,
                    selected.legacy_state_file,
                    selected.legacy_state_file.with_name("snapshot.json"),
                    selected.legacy_state_file.with_name("runner.lock"),
                    selected.legacy_state_file.with_name("unknown.txt"),
                )
            }

            plan = plan_platform_path_migration(selected)

            self.assertEqual(
                {item.label for item in plan.items},
                {
                    "config",
                    "Telegram token",
                    "state.json",
                    "snapshot.json",
                    "compatibility.json",
                    "consent.json",
                },
            )
            self.assertNotIn("runner.lock", {item.source.name for item in plan.items})
            self.assertNotIn("unknown.txt", {item.source.name for item in plan.items})
            self.assertFalse(selected.native_config_file.exists())
            for source, content in before.items():
                self.assertEqual(source.read_bytes(), content)

    def test_apply_moves_known_files_and_keeps_private_rollback_backups(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            selected = populate(Path(tmp))
            runner = selected.legacy_state_file.with_name("runner.lock")
            unknown = selected.legacy_state_file.with_name("unknown.txt")
            plan = plan_platform_path_migration(selected)

            result = apply_platform_path_migration(plan, confirmed=True)

            config = load_config(selected.native_config_file)
            self.assertEqual(config.machine_name, "Mac fixture")
            self.assertEqual(
                read_private_token(selected.native_token_file),
                "fixture-token",
            )
            self.assertEqual(load_json(selected.native_state_file)["schema"], 1)
            self.assertTrue(
                selected.native_state_file.with_name("snapshot.json").exists()
            )
            self.assertTrue(runner.exists())
            self.assertEqual(runner.read_text(encoding="utf-8"), "leave-me\n")
            self.assertTrue(unknown.exists())
            self.assertEqual(unknown.read_text(encoding="utf-8"), "leave-me-too\n")

            backups = dict(result.backups)
            self.assertEqual(
                set(backups),
                {
                    "config",
                    "Telegram token",
                    "state.json",
                    "snapshot.json",
                    "compatibility.json",
                    "consent.json",
                },
            )
            for backup in backups.values():
                self.assertTrue(backup.exists())
                self.assertIn(".xdg.bak", backup.name)
            self.assertFalse(selected.legacy_config_file.exists())
            self.assertFalse(selected.legacy_token_file.exists())
            self.assertFalse(selected.legacy_state_file.exists())

    def test_existing_native_target_refuses_before_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            selected = populate(Path(tmp))
            selected.native_config_file.parent.mkdir(parents=True)
            selected.native_config_file.write_text("native", encoding="utf-8")
            before = selected.legacy_config_file.read_bytes()

            with self.assertRaisesRegex(ValueError, "target already exists"):
                plan_platform_path_migration(selected)

            self.assertEqual(selected.legacy_config_file.read_bytes(), before)
            self.assertEqual(
                selected.native_config_file.read_text(encoding="utf-8"),
                "native",
            )

    def test_copy_failure_rolls_back_new_targets_and_keeps_legacy_authority(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            selected = populate(Path(tmp))
            plan = plan_platform_path_migration(selected)
            original = selected.legacy_config_file.read_bytes()

            from byte_bot import platform_migration

            real_write = platform_migration._write_item
            calls = 0

            def fail_second(item, value):  # type: ignore[no-untyped-def]
                nonlocal calls
                calls += 1
                if calls == 2:
                    raise OSError("fixture failure")
                return real_write(item, value)

            with (
                patch(
                    "byte_bot.platform_migration._write_item",
                    side_effect=fail_second,
                ),
                self.assertRaises(OSError),
            ):
                apply_platform_path_migration(plan, confirmed=True)

            self.assertEqual(selected.legacy_config_file.read_bytes(), original)
            self.assertFalse(selected.native_config_file.exists())
            self.assertFalse(selected.native_token_file.exists())
            self.assertFalse(selected.native_state_file.exists())

    def test_confirmation_and_platform_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            selected = populate(Path(tmp))
            plan = plan_platform_path_migration(selected)
            with self.assertRaisesRegex(ValueError, "explicit confirmation"):
                apply_platform_path_migration(plan, confirmed=False)

            linux = PlatformPaths(
                **{
                    **selected.__dict__,
                    "family": "linux",
                    "migration_available": False,
                }
            )
            with self.assertRaisesRegex(ValueError, "only on macOS"):
                plan_platform_path_migration(linux)


if __name__ == "__main__":
    unittest.main()


class PlatformMigrationCliTests(unittest.TestCase):
    def test_setup_parser_exposes_explicit_platform_migration_flag(self) -> None:
        from byte_bot.cli import build_parser

        args = build_parser().parse_args(["setup", "--migrate-platform-paths"])
        self.assertTrue(args.migrate_platform_paths)

    def test_locked_setup_cancel_changes_nothing(self) -> None:
        import io
        from contextlib import redirect_stdout

        from byte_bot import cli

        with tempfile.TemporaryDirectory() as tmp:
            selected = populate(Path(tmp))
            plan = plan_platform_path_migration(selected)
            original = selected.legacy_config_file.read_bytes()
            output = io.StringIO()

            with (
                patch.object(cli, "plan_platform_path_migration", return_value=plan),
                patch("builtins.input", return_value="NO"),
                redirect_stdout(output),
            ):
                code = cli._setup_migrate_platform_paths_locked()

            self.assertEqual(code, 2)
            self.assertIn("migration preview", output.getvalue())
            self.assertIn("cancelled", output.getvalue())
            self.assertEqual(selected.legacy_config_file.read_bytes(), original)
            self.assertFalse(selected.native_config_file.exists())


    def test_platform_preflight_failure_happens_before_writer_lock(self) -> None:
        import io
        from contextlib import redirect_stderr

        from byte_bot import cli

        stderr = io.StringIO()
        with (
            patch.object(
                cli,
                "plan_platform_path_migration",
                side_effect=ValueError("only on macOS"),
            ),
            patch.object(cli, "_acquire_writer_lock") as acquire,
            redirect_stderr(stderr),
        ):
            code = cli._setup(False, migrate_platform_paths=True)

        self.assertEqual(code, 2)
        acquire.assert_not_called()
        self.assertIn("only on macOS", stderr.getvalue())

    def test_locked_setup_confirm_runs_real_migration(self) -> None:
        import io
        from contextlib import redirect_stdout

        from byte_bot import cli

        with tempfile.TemporaryDirectory() as tmp:
            selected = populate(Path(tmp))
            plan = plan_platform_path_migration(selected)
            output = io.StringIO()

            with (
                patch.object(cli, "plan_platform_path_migration", return_value=plan),
                patch("builtins.input", return_value="MIGRATE PATHS"),
                redirect_stdout(output),
            ):
                code = cli._setup_migrate_platform_paths_locked()

            self.assertEqual(code, 0)
            self.assertTrue(selected.native_config_file.exists())
            self.assertIn("macOS native location", output.getvalue())
            self.assertIn("rollback backup", output.getvalue())


class WindowsPlatformDiagnosticTests(unittest.TestCase):
    def test_doctor_reports_actionable_local_only_windows_gap_without_token_read(
        self,
    ) -> None:
        from byte_bot.doctor import build_doctor_report

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_file = root / "config" / "config.json"
            state_file = root / "state" / "state.json"
            write_private_json(
                config_file,
                {
                    "schema": 2,
                    "machine_name": "Windows fixture",
                    "collection_seconds": 5,
                    "projects": [],
                    "sources": [],
                    "transports": [],
                },
            )

            with (
                patch(
                    "byte_bot.doctor.secret_storage_supported",
                    return_value=False,
                ),
                patch(
                    "byte_bot.doctor.configured_token_path"
                ) as configured_token,
            ):
                report = build_doctor_report(config_file, state_file, network=True)

            configured_token.assert_not_called()
            by_code = {item.code: item for item in report.checks}
            self.assertEqual(
                by_code["WINDOWS_SECRET_STORAGE_UNSUPPORTED"].status.value,
                "DEGRADED",
            )
            self.assertIn(
                "local-only",
                dict(by_code["WINDOWS_SECRET_STORAGE_UNSUPPORTED"].facts)["action"],
            )
            self.assertEqual(by_code["TELEGRAM_DISABLED"].status.value, "OK")
            self.assertIn("NETWORK_SKIPPED", by_code)


    def test_doctor_offers_macos_path_migration_without_writes(self) -> None:
        from byte_bot.doctor import build_doctor_report

        with tempfile.TemporaryDirectory() as tmp:
            selected = populate(Path(tmp))
            before = selected.legacy_config_file.read_bytes()

            with patch(
                "byte_bot.doctor.resolve_platform_paths",
                return_value=selected,
            ):
                report = build_doctor_report(
                    selected.legacy_config_file,
                    selected.legacy_state_file,
                )

            by_code = {item.code: item for item in report.checks}
            self.assertIn("PLATFORM_PATH_MIGRATION_AVAILABLE", by_code)
            facts = dict(by_code["PLATFORM_PATH_MIGRATION_AVAILABLE"].facts)
            self.assertIn("--migrate-platform-paths", facts["action"])
            self.assertEqual(selected.legacy_config_file.read_bytes(), before)
            self.assertFalse(selected.native_config_file.exists())

    def test_guided_telegram_setup_refuses_before_token_prompt_on_windows(self) -> None:
        import io
        from contextlib import redirect_stderr

        from byte_bot import cli

        stderr = io.StringIO()
        with (
            patch.object(
                cli,
                "require_secret_storage_supported",
                side_effect=RuntimeError(
                    "Telegram secret storage is disabled on Windows; use local-only mode."
                ),
            ),
            patch.object(cli.getpass, "getpass") as getpass,
            redirect_stderr(stderr),
        ):
            code = cli._setup_telegram_guided(False)

        self.assertEqual(code, 2)
        getpass.assert_not_called()
        self.assertIn("local-only", stderr.getvalue())
