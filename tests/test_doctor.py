"""B24 read-only and sanitized doctor tests."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import byte_bot.cli as cli
import byte_bot.doctor as doctor_module
from byte_bot.app import snapshot_path_for_state
from byte_bot.doctor import build_doctor_report
from byte_bot.model import (
    CollectionError,
    Machine,
    ModelWarning,
    Snapshot,
    SourceHealth,
    SourceStatus,
    snapshot_to_dict,
)
from byte_bot.notifications import NotificationState
from byte_bot.storage import (
    acquire_state_lock,
    write_private_json,
    write_private_text,
)
from byte_bot.telegram import TelegramTransientError

TOKEN = "123456:DOCTOR_TEST_TOKEN"


def local_config() -> dict[str, object]:
    return {
        "schema": 2,
        "machine_name": "Private machine label",
        "collection_seconds": 5,
        "projects": [
            {"id": "secret-project-id", "name": "Private Project Name", "roots": []}
        ],
        "sources": [],
        "transports": [],
    }


def telegram_config() -> dict[str, object]:
    payload = local_config()
    payload["transports"] = [
        {
            "id": "private-mobile-id",
            "type": "telegram",
            "enabled": True,
            "token_file": "telegram.token",
            "projects": ["secret-project-id"],
            "include": ["project_label", "state", "checks"],
            "legacy_disclosure": {},
            "disclosure_revision": 0,
        }
    ]
    return payload


class FakeTelegram:
    calls = 0

    def __init__(self, token: str) -> None:
        if token != TOKEN:
            raise AssertionError("unexpected token")
        type(self).calls += 1

    def get_me(self) -> dict[str, object]:
        return {"id": 999999, "username": "private_owner_bot"}


class DoctorCliTests(unittest.TestCase):
    def _paths(self, tmp: str) -> tuple[Path, Path]:
        root = Path(tmp)
        return root / "config" / "config.json", root / "state" / "state.json"

    def _run(
        self,
        config_file: Path,
        state_file: Path,
        *args: str,
    ) -> tuple[int, str, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            patch.object(cli, "config_path", return_value=config_file),
            patch.object(cli, "state_path", return_value=state_file),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            code = cli.main(["doctor", *args])
        return code, stdout.getvalue(), stderr.getvalue()

    def test_absent_config_reports_not_configured_and_creates_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, state = self._paths(tmp)
            root = Path(tmp)
            before = sorted(path.relative_to(root) for path in root.rglob("*"))

            code, out, err = self._run(cfg, state)

            after = sorted(path.relative_to(root) for path in root.rglob("*"))
            self.assertEqual(code, 1)
            self.assertEqual(err, "")
            self.assertIn("ERROR CONFIG_NOT_CONFIGURED", out)
            self.assertIn("RUNNER_STOPPED", out)
            self.assertEqual(after, before)
            self.assertFalse(cfg.exists())
            self.assertFalse(state.exists())

    def test_valid_local_only_config_is_healthy_without_state_or_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, state = self._paths(tmp)
            write_private_json(cfg, local_config())
            before = cfg.read_bytes()

            code, out, err = self._run(cfg, state)

            self.assertEqual(code, 0)
            self.assertEqual(err, "")
            self.assertIn("OK CONFIG_OK", out)
            self.assertIn("INFO STATE_NOT_STARTED", out)
            self.assertIn("INFO SNAPSHOT_NOT_AVAILABLE", out)
            self.assertIn("OK TELEGRAM_DISABLED", out)
            self.assertIn("overall: OK", out)
            self.assertEqual(cfg.read_bytes(), before)
            self.assertFalse(state.parent.exists())

    def test_corrupt_config_is_sanitized_and_not_rewritten(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, state = self._paths(tmp)
            write_private_text(cfg, '{"schema":2,"private_secret":"DO_NOT_PRINT"')
            before = cfg.read_bytes()

            code, out, err = self._run(cfg, state)

            self.assertEqual(code, 1)
            self.assertEqual(err, "")
            self.assertIn("CONFIG_INVALID", out)
            self.assertNotIn("DO_NOT_PRINT", out)
            self.assertNotIn(str(cfg), out)
            self.assertEqual(cfg.read_bytes(), before)

    def test_permission_failure_uses_stable_code_without_raw_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, state = self._paths(tmp)
            write_private_json(cfg, local_config())
            with patch.object(
                doctor_module,
                "load_config",
                side_effect=PermissionError("PRIVATE/PATH/SHOULD_NOT_PRINT"),
            ):
                code, out, _ = self._run(cfg, state)
            self.assertEqual(code, 1)
            self.assertIn("CONFIG_UNREADABLE", out)
            self.assertNotIn("PRIVATE/PATH/SHOULD_NOT_PRINT", out)

    def test_unsupported_config_version_is_actionable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, state = self._paths(tmp)
            write_private_json(cfg, {"schema": 99, "projects": []})

            code, out, _ = self._run(cfg, state)

            self.assertEqual(code, 1)
            self.assertIn("CONFIG_UNSUPPORTED_VERSION", out)
            self.assertIn("Upgrade byte-bot", out)

    def test_json_output_is_one_sanitized_object(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, state = self._paths(tmp)
            write_private_json(cfg, telegram_config())
            write_private_json(
                state,
                {
                    "schema": 1,
                    "chat_id": 123456789,
                    "user_id": 987654321,
                    "telegram_username": "private_owner_name",
                    "bot_id": 999999,
                    "pairing_generation": 1,
                    "disclosure_revision": 0,
                    "telegram_offset": 0,
                    "journal_positions": {},
                },
            )
            write_private_text(cfg.parent / "telegram.token", TOKEN + "\n")

            code, out, err = self._run(cfg, state, "--json")

            self.assertEqual(code, 0)
            self.assertEqual(err, "")
            self.assertEqual(len(out.splitlines()), 1)
            payload = json.loads(out)
            self.assertEqual(payload["schema"], 1)
            self.assertIn(payload["overall"], {"OK", "DEGRADED"})
            for sensitive in (
                "Private Project Name",
                "secret-project-id",
                "private_owner_name",
                "123456789",
                "987654321",
                TOKEN,
                str(cfg),
                str(state),
            ):
                self.assertNotIn(sensitive, out)

    def test_network_is_only_used_with_explicit_flag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, state = self._paths(tmp)
            write_private_json(cfg, telegram_config())
            write_private_json(
                state,
                {
                    "schema": 1,
                    "chat_id": 1,
                    "user_id": 2,
                    "bot_id": 3,
                    "pairing_generation": 1,
                    "disclosure_revision": 0,
                    "telegram_offset": 0,
                    "journal_positions": {},
                },
            )
            write_private_text(cfg.parent / "telegram.token", TOKEN + "\n")
            FakeTelegram.calls = 0

            with patch.object(doctor_module, "TelegramClient", FakeTelegram):
                code, out, _ = self._run(cfg, state)
                self.assertEqual(code, 0)
                self.assertIn("NETWORK_NOT_REQUESTED", out)
                self.assertEqual(FakeTelegram.calls, 0)

                code, out, _ = self._run(cfg, state, "--network")
                self.assertEqual(code, 0)
                self.assertIn("TELEGRAM_NETWORK_OK", out)
                self.assertEqual(FakeTelegram.calls, 1)
                self.assertNotIn("private_owner_bot", out)

    def test_network_request_is_skipped_for_healthy_local_only_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, state = self._paths(tmp)
            write_private_json(cfg, local_config())
            FakeTelegram.calls = 0
            with patch.object(doctor_module, "TelegramClient", FakeTelegram):
                code, out, _ = self._run(cfg, state, "--network")
            self.assertEqual(code, 0)
            self.assertIn("NETWORK_SKIPPED", out)
            self.assertEqual(FakeTelegram.calls, 0)

    def test_unsupported_state_version_is_reported_without_rewrite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, state = self._paths(tmp)
            write_private_json(cfg, local_config())
            write_private_json(state, {"schema": 99, "private": "DO_NOT_PRINT"})
            before = state.read_bytes()

            code, out, err = self._run(cfg, state)

            self.assertEqual(code, 1)
            self.assertEqual(err, "")
            self.assertIn("STATE_UNSUPPORTED_VERSION", out)
            self.assertNotIn("DO_NOT_PRINT", out)
            self.assertEqual(state.read_bytes(), before)

    def test_network_failure_is_sanitized(self) -> None:
        class OfflineTelegram:
            def __init__(self, _token: str) -> None:
                pass

            def get_me(self) -> dict[str, object]:
                raise TelegramTransientError("PRIVATE RAW NETWORK DETAIL")

        with tempfile.TemporaryDirectory() as tmp:
            cfg, state = self._paths(tmp)
            write_private_json(cfg, telegram_config())
            write_private_json(
                state,
                {
                    "schema": 1,
                    "chat_id": 1,
                    "user_id": 2,
                    "bot_id": 3,
                    "pairing_generation": 1,
                    "disclosure_revision": 0,
                    "telegram_offset": 0,
                    "journal_positions": {},
                },
            )
            write_private_text(cfg.parent / "telegram.token", TOKEN + "\n")

            with patch.object(doctor_module, "TelegramClient", OfflineTelegram):
                code, out, err = self._run(cfg, state, "--network")

            self.assertEqual(code, 1)
            self.assertEqual(err, "")
            self.assertIn("TELEGRAM_NETWORK_ERROR", out)
            self.assertIn("kind=transient", out)
            self.assertNotIn("PRIVATE RAW NETWORK DETAIL", out)

    def test_doctor_never_executes_configured_project_command(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, state = self._paths(tmp)
            write_private_json(
                cfg,
                {
                    "schema": 2,
                    "projects": [
                        {"id": "alpha", "name": "Alpha", "roots": []},
                    ],
                    "sources": [
                        {
                            "id": "legacy:alpha",
                            "adapter": "legacy-command",
                            "project_id": "alpha",
                            "status_command": [
                                "definitely-must-not-run",
                                "--private-argument",
                            ],
                        }
                    ],
                    "transports": [],
                },
            )

            with patch(
                "byte_bot.projects.run_command",
                side_effect=AssertionError("doctor executed a source command"),
            ):
                code, out, err = self._run(cfg, state)

            self.assertEqual(code, 0)
            self.assertEqual(err, "")
            self.assertIn("CONFIG_OK", out)
            self.assertIn("SNAPSHOT_NOT_AVAILABLE", out)



class DoctorRuntimeTests(unittest.TestCase):
    def test_runner_lock_is_reported_without_modifying_lock_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = root / "config.json"
            state = root / "state" / "state.json"
            write_private_json(cfg, local_config())

            lock = acquire_state_lock(state)
            with lock:
                lock_path = lock.lock_path
                before = (lock_path.read_bytes(), lock_path.stat().st_mtime_ns)
                report = build_doctor_report(cfg, state)
                after = (lock_path.read_bytes(), lock_path.stat().st_mtime_ns)

            codes = {check.code for check in report.checks}
            self.assertIn("RUNNER_ACTIVE", codes)
            self.assertEqual(after, before)

    def test_stale_limited_source_health_is_count_only_and_redacted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = root / "config.json"
            state = root / "state" / "state.json"
            write_private_json(cfg, local_config())
            old = datetime.now(UTC) - timedelta(minutes=5)
            snapshot = Snapshot(
                machine=Machine(
                    id="machine-private-id",
                    display_name="Private Machine Name",
                ),
                generated_at=old,
                source_health=(
                    SourceHealth(
                        source_id="secret-source-one",
                        status=SourceStatus.ERROR,
                        detail="PRIVATE SOURCE FAILURE CONTENT",
                        observed_at=old,
                    ),
                    SourceHealth(
                        source_id="secret-source-two",
                        status=SourceStatus.OK,
                        observed_at=old,
                    ),
                ),
                errors=(
                    CollectionError(
                        code="unsupported_schema",
                        message="PRIVATE ERROR MESSAGE",
                        source_id="secret-source-one",
                    ),
                ),
                warnings=(
                    ModelWarning(
                        code="future_value",
                        field="PRIVATE.FIELD",
                        value="PRIVATE VALUE",
                    ),
                ),
                omitted_sessions=4,
                omitted_events=9,
            )
            write_private_json(
                snapshot_path_for_state(state),
                snapshot_to_dict(snapshot),
            )

            report = build_doctor_report(cfg, state)
            encoded = json.dumps(report.to_dict(), sort_keys=True)

            codes = {check.code for check in report.checks}
            self.assertIn("SNAPSHOT_STALE", codes)
            self.assertIn("SOURCE_HEALTH", codes)
            self.assertIn("COLLECTION_ERRORS", codes)
            self.assertIn("COLLECTION_WARNINGS", codes)
            self.assertIn("SNAPSHOT_LIMITED", codes)
            self.assertIn('"code": "COLLECTION_ERRORS"', encoded)
            self.assertIn('"code": "COLLECTION_WARNINGS"', encoded)
            self.assertIn('"count": 1', encoded)
            self.assertNotIn("unsupported_schema", encoded)
            for sensitive in (
                "secret-source-one",
                "secret-source-two",
                "PRIVATE SOURCE FAILURE CONTENT",
                "PRIVATE ERROR MESSAGE",
                "PRIVATE.FIELD",
                "PRIVATE VALUE",
                "Private Machine Name",
                "machine-private-id",
            ):
                self.assertNotIn(sensitive, encoded)

    def test_notification_loss_and_backoff_are_visible_without_item_ids(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = root / "config.json"
            state = root / "state.json"
            write_private_json(cfg, local_config())
            now = datetime.now(UTC)
            notifications = NotificationState(
                loss_count=3,
                next_send_at=now + timedelta(seconds=90),
            )
            write_private_json(
                state,
                {
                    "schema": 1,
                    "telegram_offset": 0,
                    "journal_positions": {},
                    "notifications": notifications.to_dict(),
                },
            )

            report = build_doctor_report(cfg, state, now=now)
            encoded = json.dumps(report.to_dict(), sort_keys=True)

            self.assertIn("NOTIFICATIONS_DEGRADED", encoded)
            self.assertIn("NOTIFICATION_BACKOFF", encoded)
            self.assertIn('"lost": 3', encoded)
            self.assertIn('"retry_in_seconds": 90', encoded)

    def test_corrupt_state_is_reported_and_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = root / "config.json"
            state = root / "state.json"
            write_private_json(cfg, local_config())
            write_private_text(state, '{"schema":1,"private":"DO_NOT_PRINT"')
            before = state.read_bytes()

            report = build_doctor_report(cfg, state)
            encoded = json.dumps(report.to_dict(), sort_keys=True)

            self.assertIn("STATE_INVALID", encoded)
            self.assertNotIn("DO_NOT_PRINT", encoded)
            self.assertEqual(state.read_bytes(), before)

    def test_bad_token_permissions_are_reported_without_repair(self) -> None:
        if os.name != "posix":
            self.skipTest("POSIX private mode test")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = root / "config.json"
            state = root / "state.json"
            token = root / "telegram.token"
            payload = telegram_config()
            payload["transports"][0]["token_file"] = "telegram.token"  # type: ignore[index]
            write_private_json(cfg, payload)
            write_private_json(
                state,
                {
                    "schema": 1,
                    "chat_id": 1,
                    "user_id": 2,
                    "bot_id": 3,
                    "pairing_generation": 1,
                    "disclosure_revision": 0,
                    "telegram_offset": 0,
                    "journal_positions": {},
                },
            )
            write_private_text(token, TOKEN + "\n")
            token.chmod(0o644)
            before_mode = token.stat().st_mode & 0o777

            report = build_doctor_report(cfg, state)

            self.assertIn(
                "TELEGRAM_TOKEN_UNREADABLE",
                {check.code for check in report.checks},
            )
            self.assertEqual(token.stat().st_mode & 0o777, before_mode)


if __name__ == "__main__":
    unittest.main()
