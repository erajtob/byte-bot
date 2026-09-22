"""B32 platform path resolution tests."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from byte_bot.config import (
    Config,
    PlatformPaths,
    configured_token_path,
    require_secret_storage_supported,
    resolve_platform_paths,
    token_path,
)


class PlatformPathResolutionTests(unittest.TestCase):
    def test_linux_default_and_xdg_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            default = resolve_platform_paths(
                platform="linux",
                env={},
                home=home,
            )
            self.assertEqual(
                default.config_file,
                home / ".config" / "byte-bot" / "config.json",
            )
            self.assertEqual(
                default.state_file,
                home / ".local" / "state" / "byte-bot" / "state.json",
            )
            self.assertTrue(default.secret_storage_supported)

            xdg = resolve_platform_paths(
                platform="linux",
                env={
                    "XDG_CONFIG_HOME": str(Path(tmp) / "xdg config"),
                    "XDG_STATE_HOME": str(Path(tmp) / "xdg state"),
                },
                home=home,
            )
            self.assertEqual(
                xdg.config_file,
                Path(tmp) / "xdg config" / "byte-bot" / "config.json",
            )
            self.assertEqual(xdg.selection_reason, "explicit XDG path override")

    def test_fresh_macos_uses_native_paths_without_creating_them(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "User With Space"
            paths = resolve_platform_paths(
                platform="darwin",
                env={},
                home=home,
            )

            base = home / "Library" / "Application Support" / "byte-bot"
            self.assertEqual(paths.config_file, base / "config" / "config.json")
            self.assertEqual(paths.state_file, base / "state" / "state.json")
            self.assertEqual(paths.token_file, base / "config" / "telegram.token")
            self.assertEqual(paths.selection_reason, "platform default")
            self.assertFalse(paths.uses_legacy_xdg)
            self.assertFalse(home.exists())

    def test_existing_macos_xdg_config_is_not_shadowed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            legacy = home / ".config" / "byte-bot" / "config.json"
            legacy.parent.mkdir(parents=True)
            legacy.write_text("{}\n", encoding="utf-8")

            paths = resolve_platform_paths(
                platform="darwin",
                env={},
                home=home,
            )

            self.assertEqual(paths.config_file, legacy)
            self.assertEqual(
                paths.state_file,
                home / ".local" / "state" / "byte-bot" / "state.json",
            )
            self.assertTrue(paths.uses_legacy_xdg)
            self.assertTrue(paths.migration_available)
            self.assertFalse(paths.migration_conflict)
            self.assertEqual(paths.selection_reason, "existing legacy XDG config")


    @unittest.skipUnless(hasattr(Path, "symlink_to"), "symlinks unavailable")
    def test_broken_legacy_config_is_not_silently_shadowed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            legacy = home / ".config" / "byte-bot" / "config.json"
            legacy.parent.mkdir(parents=True)
            try:
                legacy.symlink_to(home / "missing-config-target")
            except OSError as exc:
                self.skipTest(f"symlink unavailable: {exc}")

            paths = resolve_platform_paths(
                platform="darwin",
                env={},
                home=home,
            )

            self.assertEqual(paths.config_file, legacy)
            self.assertTrue(paths.uses_legacy_xdg)
            self.assertTrue(paths.migration_available)

    def test_explicit_overrides_win_and_disable_migration_offer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            legacy = home / ".config" / "byte-bot" / "config.json"
            legacy.parent.mkdir(parents=True)
            legacy.write_text("{}\n", encoding="utf-8")

            paths = resolve_platform_paths(
                platform="darwin",
                env={
                    "BYTE_BOT_CONFIG": str(root / "chosen config.json"),
                    "BYTE_BOT_STATE": str(root / "chosen state.json"),
                    "BYTE_BOT_TOKEN_FILE": str(root / "chosen token"),
                },
                home=home,
            )

            self.assertEqual(paths.config_file, root / "chosen config.json")
            self.assertEqual(paths.state_file, root / "chosen state.json")
            self.assertEqual(paths.token_file, root / "chosen token")
            self.assertFalse(paths.migration_available)
            self.assertEqual(
                paths.selection_reason,
                "explicit BYTE_BOT path override",
            )

            xdg = resolve_platform_paths(
                platform="darwin",
                env={"XDG_CONFIG_HOME": str(root / "explicit xdg")},
                home=home,
            )
            self.assertEqual(
                xdg.config_file,
                root / "explicit xdg" / "byte-bot" / "config.json",
            )
            self.assertFalse(xdg.migration_available)

    def test_both_macos_locations_existing_report_conflict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "home"
            legacy = home / ".config" / "byte-bot" / "config.json"
            native = (
                home
                / "Library"
                / "Application Support"
                / "byte-bot"
                / "config"
                / "config.json"
            )
            legacy.parent.mkdir(parents=True)
            native.parent.mkdir(parents=True)
            legacy.write_text("{}\n", encoding="utf-8")
            native.write_text("{}\n", encoding="utf-8")

            paths = resolve_platform_paths(
                platform="darwin",
                env={},
                home=home,
            )

            self.assertEqual(paths.config_file, legacy)
            self.assertTrue(paths.migration_conflict)
            self.assertFalse(paths.migration_available)

    def test_windows_resolves_local_paths_but_disables_secrets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "home"
            local = root / "Local App Data"
            paths = resolve_platform_paths(
                platform="win32",
                env={"LOCALAPPDATA": str(local)},
                home=home,
            )
            base = local / "byte-bot"
            self.assertEqual(paths.config_file, base / "config" / "config.json")
            self.assertEqual(paths.state_file, base / "state" / "state.json")
            self.assertFalse(paths.secret_storage_supported)

            fake = PlatformPaths(
                family="windows",
                config_file=paths.config_file,
                state_file=paths.state_file,
                token_file=paths.token_file,
                native_config_file=paths.native_config_file,
                native_state_file=paths.native_state_file,
                native_token_file=paths.native_token_file,
                legacy_config_file=paths.legacy_config_file,
                legacy_state_file=paths.legacy_state_file,
                legacy_token_file=paths.legacy_token_file,
                uses_legacy_xdg=False,
                migration_available=False,
                migration_conflict=False,
                secret_storage_supported=False,
                selection_reason="platform default",
            )
            with patch(
                "byte_bot.config.resolve_platform_paths",
                return_value=fake,
            ):
                with self.assertRaisesRegex(RuntimeError, "local-only mode"):
                    require_secret_storage_supported()
                with self.assertRaisesRegex(RuntimeError, "local-only mode"):
                    token_path()
                with self.assertRaisesRegex(RuntimeError, "local-only mode"):
                    configured_token_path(Config(projects=()))

    def test_resolver_never_creates_missing_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp) / "missing-home"
            _ = resolve_platform_paths(
                platform="darwin",
                env={},
                home=home,
            )
            self.assertFalse(home.exists())


if __name__ == "__main__":
    unittest.main()
