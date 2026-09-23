"""B35 bounded Linux user-service lifecycle tests."""

from __future__ import annotations

import io
import os
import shutil
import socket
import stat
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import byte_bot.cli as cli
import byte_bot.service_manager as manager
from byte_bot.service_manager import ServiceManagerError, ServiceState
from byte_bot.systemd_unit import SystemdUnitPreview, SystemdValidation


def completed(
    returncode: int = 0,
    stdout: str = "",
    stderr: str = "",
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(
        ["systemctl"],
        returncode,
        stdout=stdout,
        stderr=stderr,
    )


class ServiceManagerTests(unittest.TestCase):
    def test_user_unit_path_is_fixed_and_xdg_aware(self) -> None:
        self.assertEqual(
            manager.systemd_user_unit_path(
                home=Path("/home/alice"),
                env={},
            ),
            Path("/home/alice/.config/systemd/user/byte-bot.service"),
        )
        self.assertEqual(
            manager.systemd_user_unit_path(
                home=Path("/home/alice"),
                env={"XDG_CONFIG_HOME": "/srv/alice config"},
            ),
            Path("/srv/alice config/systemd/user/byte-bot.service"),
        )
        with self.assertRaisesRegex(ValueError, "absolute"):
            manager.systemd_user_unit_path(
                home=Path("/home/alice"),
                env={"XDG_CONFIG_HOME": "relative"},
            )

    def test_missing_user_bus_env_recovers_only_same_user_private_socket(self) -> None:
        if os.name != "posix" or not hasattr(os, "getuid"):
            self.skipTest("POSIX user bus test")
        uid = os.getuid()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runtime = root / str(uid)
            runtime.mkdir(mode=0o700)
            bus = runtime / "bus"
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                sock.bind(str(bus))
                resolved = manager._systemctl_environment(
                    env={"PATH": "/usr/bin"},
                    runtime_root=root,
                    uid=uid,
                )
            finally:
                sock.close()

        self.assertEqual(resolved["XDG_RUNTIME_DIR"], str(runtime))
        self.assertEqual(
            resolved["DBUS_SESSION_BUS_ADDRESS"],
            f"unix:path={bus}",
        )
        self.assertEqual(resolved["PATH"], "/usr/bin")

    def test_explicit_user_bus_env_is_preserved(self) -> None:
        original = {
            "XDG_RUNTIME_DIR": "/custom/runtime",
            "DBUS_SESSION_BUS_ADDRESS": "unix:path=/custom/bus",
        }
        self.assertEqual(manager._systemctl_environment(env=original), original)

    def test_user_bus_recovery_rejects_symlink_socket(self) -> None:
        if os.name != "posix" or not hasattr(os, "getuid"):
            self.skipTest("POSIX user bus test")
        uid = os.getuid()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            runtime = root / str(uid)
            runtime.mkdir(mode=0o700)
            real_bus = runtime / "real-bus"
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                sock.bind(str(real_bus))
                (runtime / "bus").symlink_to(real_bus.name)
                resolved = manager._systemctl_environment(
                    env={}, runtime_root=root, uid=uid
                )
            finally:
                sock.close()
        self.assertNotIn("XDG_RUNTIME_DIR", resolved)
        self.assertNotIn("DBUS_SESSION_BUS_ADDRESS", resolved)

    def test_exact_systemctl_argv_has_no_shell_or_user_selected_service(self) -> None:
        calls: list[tuple[list[str], dict[str, object]]] = []

        def fake_run(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append((argv, kwargs))
            if "show" in argv:
                return completed(
                    stdout=(
                        "LoadState=loaded\n"
                        "ActiveState=active\n"
                        "SubState=running\n"
                        "UnitFileState=enabled\n"
                    )
                )
            return completed()

        with patch.object(manager.subprocess, "run", side_effect=fake_run):
            manager.ensure_user_manager()
            manager.daemon_reload()
            manager.enable_service()
            manager.start_service()
            manager.stop_service()
            manager.disable_service()
            state = manager.read_service_state()

        self.assertEqual(
            [item[0] for item in calls],
            [
                ["systemctl", "--user", "show", "--property=Version"],
                ["systemctl", "--user", "daemon-reload"],
                ["systemctl", "--user", "enable", "byte-bot.service"],
                ["systemctl", "--user", "start", "byte-bot.service"],
                ["systemctl", "--user", "stop", "byte-bot.service"],
                ["systemctl", "--user", "disable", "byte-bot.service"],
                [
                    "systemctl",
                    "--user",
                    "show",
                    "byte-bot.service",
                    "--property=LoadState",
                    "--property=ActiveState",
                    "--property=SubState",
                    "--property=UnitFileState",
                ],
            ],
        )
        for _, kwargs in calls:
            self.assertIs(kwargs["shell"], False)
            self.assertEqual(kwargs["timeout"], manager.SYSTEMCTL_TIMEOUT_SECONDS)
            self.assertIs(kwargs["check"], False)
        self.assertEqual(
            state,
            ServiceState(
                load_state="loaded",
                active_state="active",
                sub_state="running",
                unit_file_state="enabled",
            ),
        )

    def test_manager_failures_are_bounded_and_control_sanitized(self) -> None:
        with (
            patch.object(
                manager.subprocess,
                "run",
                return_value=completed(
                    returncode=1,
                    stderr="failed\x1b]52;c;SECRET\x07\nnext",
                ),
            ),
            self.assertRaises(ServiceManagerError) as caught,
        ):
            manager.start_service()
        message = str(caught.exception)
        self.assertNotIn("\x1b", message)
        self.assertNotIn("\x07", message)
        self.assertNotIn("\n", message)

        with (
            patch.object(
                manager.subprocess,
                "run",
                side_effect=subprocess.TimeoutExpired(["systemctl"], 8),
            ),
            self.assertRaisesRegex(ServiceManagerError, "timed out"),
        ):
            manager.stop_service()

        with (
            patch.object(
                manager.subprocess,
                "run",
                return_value=completed(stdout="x" * (manager._MANAGER_OUTPUT_MAX + 1)),
            ),
            self.assertRaisesRegex(ServiceManagerError, "large output"),
        ):
            manager.read_service_state()

    def test_install_replace_and_remove_are_idempotent_and_private(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "systemd" / "user" / manager.SERVICE_NAME
            sibling = root / "keep.txt"
            sibling.write_text("preserve", encoding="utf-8")

            self.assertTrue(manager.install_unit_file(path, "unit one\n"))
            self.assertEqual(path.read_text(encoding="utf-8"), "unit one\n")
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.assertFalse(manager.install_unit_file(path, "unit one\n"))
            self.assertTrue(manager.install_unit_file(path, "unit two\n"))
            self.assertEqual(path.read_text(encoding="utf-8"), "unit two\n")

            self.assertTrue(manager.remove_unit_file(path))
            self.assertFalse(path.exists())
            self.assertFalse(manager.remove_unit_file(path))
            self.assertEqual(sibling.read_text(encoding="utf-8"), "preserve")

    def test_unit_file_mutation_refuses_other_names_and_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wrong = root / "systemd" / "user" / "other.service"
            with self.assertRaisesRegex(ValueError, "except byte-bot"):
                manager.install_unit_file(wrong, "x")

            real = root / "real"
            real.mkdir()
            linked = root / "linked"
            linked.symlink_to(real, target_is_directory=True)
            bad = linked / "systemd" / "user" / manager.SERVICE_NAME
            with self.assertRaisesRegex(ValueError, "symlink"):
                manager.install_unit_file(bad, "x")

    def test_existing_world_writable_unit_is_refused(self) -> None:
        if os.name != "posix":
            self.skipTest("POSIX mode test")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "systemd" / "user" / manager.SERVICE_NAME
            path.parent.mkdir(parents=True, mode=0o700)
            path.write_text("old", encoding="utf-8")
            path.chmod(0o666)
            with self.assertRaisesRegex(PermissionError, "writable"):
                manager.install_unit_file(path, "new")


class ServiceCliTests(unittest.TestCase):
    def _state(self, *, active: str = "inactive") -> ServiceState:
        return ServiceState(
            load_state="loaded",
            active_state=active,
            sub_state="running" if active == "active" else "dead",
            unit_file_state="enabled",
        )

    def test_parser_exposes_only_fixed_service_actions(self) -> None:
        parser = cli.build_parser()
        for action in ("install", "start", "stop", "status", "remove"):
            args = parser.parse_args(["service", action])
            self.assertEqual(args.command, "service")
            self.assertEqual(args.service_command, action)
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            parser.parse_args(["service", "restart"])

    def test_install_requires_tty_confirmation_before_any_write(self) -> None:
        preview = SystemdUnitPreview("[Service]\n", ())
        with (
            patch.object(cli, "_current_systemd_preview", return_value=preview),
            patch.object(
                cli,
                "systemd_user_unit_path",
                return_value=Path("/home/test/.config/systemd/user/byte-bot.service"),
            ),
            patch.object(
                cli,
                "validate_systemd_user_unit",
                return_value=SystemdValidation(False, None, "unavailable"),
            ),
            patch.object(cli, "ensure_user_manager"),
            patch.object(cli.sys.stdin, "isatty", return_value=False),
            patch.object(
                cli,
                "install_unit_file",
                side_effect=AssertionError("must not write"),
            ),
            redirect_stdout(io.StringIO()),
            redirect_stderr(io.StringIO()),
        ):
            self.assertEqual(cli.main(["service", "install"]), 2)

    def test_confirmed_install_orders_write_reload_enable_and_readback(self) -> None:
        preview = SystemdUnitPreview("[Service]\n", ())
        state = self._state()
        calls: list[str] = []
        with tempfile.TemporaryDirectory() as tmp:
            unit = Path(tmp) / "systemd" / "user" / manager.SERVICE_NAME
            with (
                patch.object(cli, "_current_systemd_preview", return_value=preview),
                patch.object(cli, "systemd_user_unit_path", return_value=unit),
                patch.object(
                    cli,
                    "validate_systemd_user_unit",
                    return_value=SystemdValidation(True, True, "accepted"),
                ),
                patch.object(
                    cli,
                    "ensure_user_manager",
                    side_effect=lambda: calls.append("preflight"),
                ),
                patch.object(cli.sys.stdin, "isatty", return_value=True),
                patch("builtins.input", return_value="INSTALL SERVICE"),
                patch.object(
                    cli,
                    "install_unit_file",
                    side_effect=lambda *_: calls.append("write") or True,
                ),
                patch.object(
                    cli,
                    "daemon_reload",
                    side_effect=lambda: calls.append("reload"),
                ),
                patch.object(
                    cli,
                    "enable_service",
                    side_effect=lambda: calls.append("enable"),
                ),
                patch.object(
                    cli,
                    "read_service_state",
                    side_effect=lambda: calls.append("read") or state,
                ),
                redirect_stdout(io.StringIO()) as stdout,
                redirect_stderr(io.StringIO()) as stderr,
            ):
                code = cli.main(["service", "install"])
        self.assertEqual(code, 0)
        self.assertEqual(calls, ["preflight", "write", "reload", "enable", "read"])
        self.assertEqual(stderr.getvalue(), "")
        self.assertIn("Next: byte-bot service start", stdout.getvalue())

    def test_validation_failure_prevents_install(self) -> None:
        preview = SystemdUnitPreview("[Service]\n", ())
        with (
            patch.object(cli, "_current_systemd_preview", return_value=preview),
            patch.object(
                cli,
                "systemd_user_unit_path",
                return_value=Path("/home/test/.config/systemd/user/byte-bot.service"),
            ),
            patch.object(
                cli,
                "validate_systemd_user_unit",
                return_value=SystemdValidation(True, False, "bad unit"),
            ),
            patch.object(
                cli,
                "install_unit_file",
                side_effect=AssertionError("must not write"),
            ),
            redirect_stdout(io.StringIO()),
            redirect_stderr(io.StringIO()) as stderr,
        ):
            code = cli.main(["service", "install"])
        self.assertEqual(code, 1)
        self.assertIn("refused: bad unit", stderr.getvalue())

    def test_manager_preflight_failure_happens_before_install_write(self) -> None:
        preview = SystemdUnitPreview("[Service]\n", ())
        with (
            patch.object(cli, "_current_systemd_preview", return_value=preview),
            patch.object(
                cli,
                "systemd_user_unit_path",
                return_value=Path("/home/test/.config/systemd/user/byte-bot.service"),
            ),
            patch.object(
                cli,
                "validate_systemd_user_unit",
                return_value=SystemdValidation(True, True, "accepted"),
            ),
            patch.object(
                cli,
                "ensure_user_manager",
                side_effect=ServiceManagerError("no user manager"),
            ),
            patch.object(
                cli,
                "install_unit_file",
                side_effect=AssertionError("must not write"),
            ),
            redirect_stdout(io.StringIO()),
            redirect_stderr(io.StringIO()) as stderr,
        ):
            code = cli.main(["service", "install"])
        self.assertEqual(code, 1)
        self.assertIn("user manager unavailable", stderr.getvalue())

    def test_start_stop_status_read_back_and_show_journal(self) -> None:
        unit = Path("/home/test/.config/systemd/user/byte-bot.service")
        for action, method in (("start", "start_service"), ("stop", "stop_service")):
            with (
                patch.object(cli, "systemd_user_unit_path", return_value=unit),
                patch.object(cli, method),
                patch.object(
                    cli,
                    "read_service_state",
                    return_value=self._state(active="active" if action == "start" else "inactive"),
                ),
                redirect_stdout(io.StringIO()) as stdout,
                redirect_stderr(io.StringIO()) as stderr,
            ):
                code = cli.main(["service", action])
            self.assertEqual(code, 0)
            self.assertEqual(stderr.getvalue(), "")
            self.assertIn("journalctl --user -u byte-bot.service", stdout.getvalue())
            self.assertIn("never enables linger", stdout.getvalue())

        with (
            patch.object(cli, "systemd_user_unit_path", return_value=unit),
            patch.object(cli, "read_service_state", return_value=self._state()),
            patch.object(Path, "exists", return_value=False),
            redirect_stdout(io.StringIO()) as stdout,
            redirect_stderr(io.StringIO()) as stderr,
        ):
            code = cli.main(["service", "status"])
        self.assertEqual(code, 0)
        self.assertEqual(stderr.getvalue(), "")
        self.assertIn("unit file: not installed", stdout.getvalue())

    def test_confirmed_remove_is_bounded_and_preserves_data(self) -> None:
        state = ServiceState("not-found", "inactive", "dead", "disabled")
        calls: list[str] = []
        with tempfile.TemporaryDirectory() as tmp:
            unit = Path(tmp) / "systemd" / "user" / manager.SERVICE_NAME
            unit.parent.mkdir(parents=True)
            unit.write_text("unit", encoding="utf-8")
            with (
                patch.object(cli, "systemd_user_unit_path", return_value=unit),
                patch.object(cli.sys.stdin, "isatty", return_value=True),
                patch("builtins.input", return_value="REMOVE SERVICE"),
                patch.object(
                    cli,
                    "stop_service",
                    side_effect=lambda: calls.append("stop"),
                ),
                patch.object(
                    cli,
                    "disable_service",
                    side_effect=lambda: calls.append("disable"),
                ),
                patch.object(
                    cli,
                    "remove_unit_file",
                    side_effect=lambda *_: calls.append("remove") or True,
                ),
                patch.object(
                    cli,
                    "daemon_reload",
                    side_effect=lambda: calls.append("reload"),
                ),
                patch.object(
                    cli,
                    "read_service_state",
                    side_effect=lambda: calls.append("read") or state,
                ),
                redirect_stdout(io.StringIO()) as stdout,
                redirect_stderr(io.StringIO()) as stderr,
            ):
                code = cli.main(["service", "remove"])
        self.assertEqual(code, 0)
        self.assertEqual(calls, ["stop", "disable", "remove", "reload", "read"])
        self.assertEqual(stderr.getvalue(), "")
        self.assertIn("Config, state and projects were preserved", stdout.getvalue())

    def test_remove_cancelled_does_not_touch_manager_or_unit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            unit = Path(tmp) / "systemd" / "user" / manager.SERVICE_NAME
            unit.parent.mkdir(parents=True)
            unit.write_text("unit", encoding="utf-8")
            with (
                patch.object(cli, "systemd_user_unit_path", return_value=unit),
                patch.object(cli.sys.stdin, "isatty", return_value=True),
                patch("builtins.input", return_value="no"),
                patch.object(
                    cli,
                    "stop_service",
                    side_effect=AssertionError("must not stop"),
                ),
                patch.object(
                    cli,
                    "remove_unit_file",
                    side_effect=AssertionError("must not remove"),
                ),
                redirect_stdout(io.StringIO()) as stdout,
                redirect_stderr(io.StringIO()) as stderr,
            ):
                code = cli.main(["service", "remove"])
            unit_still_exists = unit.exists()
        self.assertEqual(code, 2)
        self.assertEqual(stderr.getvalue(), "")
        self.assertTrue(unit_still_exists)
        self.assertIn("cancelled", stdout.getvalue())

    def test_remove_missing_unit_is_idempotent_without_stop_or_disable(self) -> None:
        state = ServiceState("not-found", "inactive", "dead", "disabled")
        with tempfile.TemporaryDirectory() as tmp:
            unit = Path(tmp) / "systemd" / "user" / manager.SERVICE_NAME
            with (
                patch.object(cli, "systemd_user_unit_path", return_value=unit),
                patch.object(
                    cli,
                    "stop_service",
                    side_effect=AssertionError("must not stop"),
                ),
                patch.object(
                    cli,
                    "disable_service",
                    side_effect=AssertionError("must not disable"),
                ),
                patch.object(cli, "daemon_reload") as reload_mock,
                patch.object(cli, "read_service_state", return_value=state),
                redirect_stdout(io.StringIO()) as stdout,
                redirect_stderr(io.StringIO()) as stderr,
            ):
                code = cli.main(["service", "remove"])
        self.assertEqual(code, 0)
        self.assertEqual(stderr.getvalue(), "")
        reload_mock.assert_called_once_with()
        self.assertIn("already removed", stdout.getvalue())

    def test_non_linux_lifecycle_refuses_before_manager_call(self) -> None:
        with (
            patch.object(cli.sys, "platform", "darwin"),
            patch.object(
                cli,
                "start_service",
                side_effect=AssertionError("must not call manager"),
            ),
            redirect_stdout(io.StringIO()),
            redirect_stderr(io.StringIO()) as stderr,
        ):
            code = cli.main(["service", "start"])
        self.assertEqual(code, 2)
        self.assertIn("Linux/WSL", stderr.getvalue())


@unittest.skipUnless(
    os.environ.get("BYTE_BOT_RUN_SYSTEMD_SMOKE") == "1"
    and shutil.which("systemd-run")
    and shutil.which("systemctl"),
    "opt-in isolated systemd user-manager smoke",
)
class IsolatedSystemdUserSmokeTests(unittest.TestCase):
    def test_user_manager_can_run_isolated_transient_unit(self) -> None:
        unit = f"byte-bot-smoke-{os.getpid()}.service"
        command = [
            "systemd-run",
            "--user",
            "--unit",
            unit,
            "--collect",
            "--wait",
            "/usr/bin/true",
        ]
        try:
            result = subprocess.run(
                command,
                shell=False,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        finally:
            subprocess.run(
                ["systemctl", "--user", "reset-failed", unit],
                shell=False,
                capture_output=True,
                text=True,
                timeout=8,
                check=False,
            )


if __name__ == "__main__":
    unittest.main()
