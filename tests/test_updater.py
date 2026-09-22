from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from byte_bot import updater


def _completed(
    argv: list[str],
    returncode: int = 0,
    stdout: str = "",
    stderr: str = "",
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(argv, returncode, stdout, stderr)


class UpdaterTests(unittest.TestCase):
    def _installed_layout(self, root: Path) -> tuple[Path, Path, Path, Path]:
        bindir = root / "bin"
        bindir.mkdir()
        executable = bindir / "byte-bot"
        uv = bindir / "uv"
        executable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        uv.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        executable.chmod(0o755)
        uv.chmod(0o755)
        tools = root / "tools"
        prefix = tools / "byte-bot"
        prefix.mkdir(parents=True)
        return executable, uv, tools, prefix

    def test_find_uv_prefers_sibling_installer_uv(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            executable, uv, _, _ = self._installed_layout(root)
            with patch.object(updater.shutil, "which", return_value="/other/uv"):
                self.assertEqual(updater.find_uv(executable), uv.resolve())

    def test_source_checkout_refuses_to_update_an_unrelated_tool(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            executable, _, tools, _ = self._installed_layout(root)
            source_prefix = root / "checkout" / ".venv"
            source_prefix.mkdir(parents=True)
            calls: list[list[str]] = []

            def fake_run(argv, **kwargs):
                del kwargs
                calls.append(argv)
                return _completed(argv, stdout=str(tools) + "\n")

            with (
                patch.object(updater, "_run", side_effect=fake_run),
                self.assertRaisesRegex(
                    updater.UpdateError,
                    "not a normal installed copy",
                ),
            ):
                updater.update_byte(
                    launcher=executable,
                    prefix=source_prefix,
                    before_version="0.1.0",
                )

            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][1:4], ["tool", "dir", "--no-config"])

    def test_update_uses_official_index_and_restarts_active_service(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            executable, _, tools, prefix = self._installed_layout(root)
            calls: list[tuple[list[str], dict[str, str]]] = []

            def fake_run(argv, *, env, timeout=updater.UPDATE_TIMEOUT_SECONDS):
                del timeout
                calls.append((argv, env))
                if argv[1:4] == ["tool", "dir", "--no-config"]:
                    return _completed(argv, stdout=str(tools) + "\n")
                if argv[1:3] == ["tool", "install"]:
                    return _completed(argv)
                if argv == [str(executable.resolve()), "--version"]:
                    return _completed(argv, stdout="byte-bot 0.2.0\n")
                raise AssertionError(argv)

            hostile = {
                "UV_INDEX": "https://example.invalid/index",
                "UV_EXTRA_INDEX_URL": "https://example.invalid/extra",
                "UV_DEFAULT_INDEX": "https://example.invalid/default",
                "UV_FIND_LINKS": "https://example.invalid/wheels",
                "UV_INSECURE_HOST": "example.invalid",
                "UV_TOOL_BIN_DIR": "/tmp/hostile-bin",
            }
            with (
                patch.dict(os.environ, hostile, clear=False),
                patch.object(updater, "_run", side_effect=fake_run),
                patch.object(updater, "_active_service", return_value=True),
                patch.object(updater, "stop_service") as stop,
                patch.object(updater, "start_service") as start,
            ):
                result = updater.update_byte(
                    launcher=executable,
                    prefix=prefix,
                    before_version="0.1.0",
                )

            self.assertTrue(result.changed)
            self.assertEqual(result.after, "0.2.0")
            self.assertTrue(result.service_restarted)
            stop.assert_called_once_with()
            start.assert_called_once_with()

            install_argv, install_env = next(
                item for item in calls if item[0][1:3] == ["tool", "install"]
            )
            self.assertIn("--force", install_argv)
            self.assertIn("--upgrade", install_argv)
            self.assertIn("--no-config", install_argv)
            self.assertEqual(
                install_argv[install_argv.index("--default-index") + 1],
                updater.OFFICIAL_INDEX,
            )
            self.assertEqual(install_argv[-1], "byte-bot")
            for key in hostile:
                if key != "UV_TOOL_BIN_DIR":
                    self.assertNotIn(key, install_env)
            self.assertEqual(
                install_env["UV_TOOL_BIN_DIR"],
                str(executable.parent.resolve()),
            )

    def test_symlink_launcher_preserves_custom_bin_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tools = root / "tools"
            prefix = tools / "byte-bot"
            target = prefix / "bin" / "byte-bot"
            target.parent.mkdir(parents=True)
            target.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            target.chmod(0o755)
            custom_bin = root / "custom-bin"
            custom_bin.mkdir()
            launcher = custom_bin / "byte-bot"
            launcher.symlink_to(target)
            uv = root / "uv"
            uv.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            uv.chmod(0o755)
            calls: list[tuple[list[str], dict[str, str]]] = []

            def fake_run(argv, *, env, timeout=updater.UPDATE_TIMEOUT_SECONDS):
                del timeout
                calls.append((argv, env))
                if argv[1:4] == ["tool", "dir", "--no-config"]:
                    return _completed(argv, stdout=str(tools) + "\n")
                if argv[1:3] == ["tool", "install"]:
                    return _completed(argv)
                if argv == [str(launcher.absolute()), "--version"]:
                    return _completed(argv, stdout="byte-bot 0.1.0\n")
                raise AssertionError(argv)

            with (
                patch.object(updater, "find_uv", return_value=uv),
                patch.object(updater, "_run", side_effect=fake_run),
                patch.object(updater, "_active_service", return_value=False),
            ):
                result = updater.update_byte(
                    launcher=launcher,
                    prefix=prefix,
                    before_version="0.1.0",
                )

            self.assertFalse(result.changed)
            install_env = next(
                env for argv, env in calls if argv[1:3] == ["tool", "install"]
            )
            self.assertEqual(
                install_env["UV_TOOL_BIN_DIR"],
                str(custom_bin.resolve()),
            )

    def test_same_version_reports_no_change_without_service_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            executable, _, tools, prefix = self._installed_layout(root)

            def fake_run(argv, **kwargs):
                del kwargs
                if argv[1:4] == ["tool", "dir", "--no-config"]:
                    return _completed(argv, stdout=str(tools) + "\n")
                if argv[1:3] == ["tool", "install"]:
                    return _completed(argv)
                return _completed(argv, stdout="byte-bot 0.1.0\n")

            with (
                patch.object(updater, "_run", side_effect=fake_run),
                patch.object(updater, "_active_service", return_value=False),
            ):
                result = updater.update_byte(
                    launcher=executable,
                    prefix=prefix,
                    before_version="0.1.0",
                )

            self.assertFalse(result.changed)
            self.assertFalse(result.service_restarted)

    def test_failed_update_restarts_previously_active_service(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            executable, _, tools, prefix = self._installed_layout(root)

            def fake_run(argv, **kwargs):
                del kwargs
                if argv[1:4] == ["tool", "dir", "--no-config"]:
                    return _completed(argv, stdout=str(tools) + "\n")
                return _completed(argv, returncode=1, stderr="registry unavailable")

            with (
                patch.object(updater, "_run", side_effect=fake_run),
                patch.object(updater, "_active_service", return_value=True),
                patch.object(updater, "stop_service") as stop,
                patch.object(updater, "start_service") as start,
                self.assertRaisesRegex(updater.UpdateError, "registry unavailable"),
            ):
                updater.update_byte(
                    launcher=executable,
                    prefix=prefix,
                    before_version="0.1.0",
                )

            stop.assert_called_once_with()
            start.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
