from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import byte_bot.app as app_module
import byte_bot.cli as cli
from byte_bot.app import (
    ByteApp,
    load_cached_snapshot,
    load_compatibility_cache,
)
from byte_bot.config import Config, ProjectConfig
from byte_bot.storage import acquire_state_lock
from byte_bot.telegram import TelegramTransientError


class FakeClock:
    def __init__(self, value: float = 0.0) -> None:
        self.value = value

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


class RecordingTelegram:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.calls: list[tuple[int, int, int | None]] = []
        self.messages: list[tuple[int, str]] = []

    def get_updates(
        self,
        offset: int,
        timeout: int,
        *,
        request_timeout: int | None = None,
    ) -> list[dict]:
        self.calls.append((offset, timeout, request_timeout))
        if self.fail:
            raise TelegramTransientError(method="getUpdates")
        return []

    def send_message(self, chat_id: int, text: str) -> None:
        self.messages.append((chat_id, text))


def _status_project(project_id: str, text: str) -> ProjectConfig:
    return ProjectConfig(
        project_id,
        project_id.title(),
        status_command=(sys.executable, "-c", f"print({text!r})"),
    )


def _session_record(sequence: int = 1) -> str:
    return json.dumps(
        {
            "schema": 1,
            "producer_id": "scheduler-test",
            "stream_id": "boot-1",
            "sequence": sequence,
            "occurred_at": "2026-09-18T00:00:05Z",
            "kind": "session",
            "data": {
                "native_id": "worker-1",
                "work_id": "task-1",
                "lifecycle": "RUNNING",
            },
        },
        separators=(",", ":"),
    )


class ObservationSchedulerTests(unittest.TestCase):
    def test_local_only_collection_writes_snapshot_and_compatibility_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            clock = FakeClock()
            state_file = Path(tmp) / "state.json"
            config = Config(projects=(_status_project("alpha", "alpha-status"),))
            app = ByteApp(
                config,
                None,
                state_file,
                clock=lambda: 1000.0,
                monotonic=clock,
                sleep=lambda _: None,
            )

            self.assertTrue(app.collect_due())
            snapshot = load_cached_snapshot(state_file)
            self.assertIsNotNone(snapshot)
            assert snapshot is not None
            self.assertEqual(snapshot.sessions, ())
            self.assertEqual(snapshot.source_health[0].source_id, "legacy:alpha")

            cache = load_compatibility_cache(state_file)
            self.assertEqual(
                cache.get_local("legacy:alpha", "status", now=1000.0),
                "alpha-status",
            )

    def test_round_robin_due_sources_are_fair(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            clock = FakeClock()
            config = Config(
                projects=(
                    _status_project("alpha", "alpha-status"),
                    _status_project("beta", "beta-status"),
                )
            )
            app = ByteApp(
                config,
                None,
                Path(tmp) / "state.json",
                clock=lambda: 1000.0 + clock.value,
                monotonic=clock,
                sleep=lambda _: None,
            )
            self.assertTrue(app.collect_due())
            self.assertIsNotNone(app.compatibility.get_local("legacy:alpha", "status", now=1000.0))
            self.assertIsNone(app.compatibility.get_local("legacy:beta", "status", now=1000.0))

            self.assertTrue(app.collect_due())
            self.assertIsNotNone(app.compatibility.get_local("legacy:beta", "status", now=1000.0))
            clock.advance(30)
            self.assertTrue(app.collect_due())
            self.assertEqual(app._schedule_cursor, 1)
            self.assertTrue(app.collect_due())
            self.assertEqual(app._schedule_cursor, 0)

    def test_slow_source_deadline_is_measured_from_completion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            clock = FakeClock()
            config = Config(projects=(_status_project("alpha", "ok"),))
            app = ByteApp(
                config,
                None,
                Path(tmp) / "state.json",
                clock=lambda: 1000.0 + clock.value,
                monotonic=clock,
                sleep=lambda _: None,
            )
            real_observe = app_module.observe_legacy

            def slow_observe(*args, **kwargs):
                clock.advance(7)
                return real_observe(*args, **kwargs)

            with patch.object(app_module, "observe_legacy", side_effect=slow_observe):
                self.assertTrue(app.collect_due())

            self.assertEqual(clock.value, 7)
            self.assertEqual(app._schedule[0].next_due, 37)
            self.assertEqual(app.seconds_until_observation(), 30)

    def test_network_wait_is_capped_before_next_collection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            clock = FakeClock()
            telegram = RecordingTelegram()
            app = ByteApp(
                Config(projects=(_status_project("alpha", "ok"),)),
                telegram,  # type: ignore[arg-type]
                Path(tmp) / "state.json",
                clock=lambda: 1000.0 + clock.value,
                monotonic=clock,
                sleep=lambda _: None,
            )
            app.run_once()
            app.run_once()
            self.assertEqual(len(telegram.calls), 1)
            _, poll_timeout, request_timeout = telegram.calls[0]
            self.assertLessEqual(poll_timeout, 5)
            self.assertIsNotNone(request_timeout)
            assert request_timeout is not None
            self.assertLessEqual(request_timeout, 6)
            self.assertLess(request_timeout, 30)

    def test_telegram_outage_does_not_prevent_due_collection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            clock = FakeClock()
            telegram = RecordingTelegram(fail=True)
            app = ByteApp(
                Config(projects=(_status_project("alpha", "ok"),)),
                telegram,  # type: ignore[arg-type]
                Path(tmp) / "state.json",
                clock=lambda: 1000.0 + clock.value,
                monotonic=clock,
                sleep=lambda _: None,
            )
            app.run_once()
            app.run_once()
            self.assertEqual(len(telegram.calls), 1)
            clock.advance(30)
            before = load_cached_snapshot(app.state_file)
            assert before is not None
            first_time = before.generated_at
            app.run_once()
            after = load_cached_snapshot(app.state_file)
            assert after is not None
            self.assertGreater(after.generated_at, first_time)
            self.assertEqual(len(telegram.calls), 1)

    def test_partial_journal_error_keeps_last_known_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            journal = root / "events.jsonl"
            journal.write_text("", encoding="utf-8")
            clock = FakeClock()
            project = ProjectConfig("alpha", "Alpha", journal=journal)
            app = ByteApp(
                Config(projects=(project,)),
                None,
                root / "state.json",
                monotonic=clock,
                sleep=lambda _: None,
            )

            self.assertTrue(app.collect_due())
            with journal.open("a", encoding="utf-8") as handle:
                handle.write(_session_record() + "\n")
            clock.advance(5)
            self.assertTrue(app.collect_due())
            good = app.current_snapshot
            assert good is not None
            self.assertEqual(len(good.sessions), 1)
            self.assertEqual(good.sessions[0].project_id, "alpha")

            journal.unlink()
            clock.advance(5)
            self.assertTrue(app.collect_due())
            failed = app.current_snapshot
            assert failed is not None
            self.assertEqual(len(failed.sessions), 1)
            health = {item.source_id: item for item in failed.source_health}
            self.assertEqual(health["journal-alpha"].status.value, "ERROR")
            self.assertTrue(any(error.source_id == "journal-alpha" for error in failed.errors))


class CachedReadIntegrationTests(unittest.TestCase):
    def test_status_reads_cache_when_runner_owns_writer_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_file = root / "state.json"
            cfg_file = root / "config.json"
            cfg_file.write_text(
                json.dumps(
                    {
                        "schema": 1,
                        "projects": [
                            {
                                "id": "alpha",
                                "name": "Alpha",
                                "status_command": [
                                    sys.executable,
                                    "-c",
                                    "print('cached-value')",
                                ],
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            app = ByteApp(
                Config(projects=(_status_project("alpha", "cached-value"),)),
                None,
                state_file,
                monotonic=FakeClock(),
                sleep=lambda _: None,
            )
            self.assertTrue(app.collect_due())

            with (
                acquire_state_lock(state_file),
                patch.object(cli, "bootstrap_config", return_value=cfg_file),
                patch.object(cli, "state_path", return_value=state_file),
                patch.object(
                    cli,
                    "render_status",
                    side_effect=AssertionError("source execution attempted"),
                ),
            ):
                rendered = cli._render_local_status("alpha")
            self.assertNotIn("cached-value", rendered)
            self.assertIn("Alpha", rendered)
            self.assertIn("cached", rendered)

    def test_cli_run_works_without_telegram_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_file = root / "state.json"
            cfg_file = root / "config.json"
            token_file = root / "missing-token"
            cfg_file.write_text('{"schema":1,"projects":[]}', encoding="utf-8")
            seen: list[object] = []

            class FakeApp:
                def __init__(self, config, client, state_path) -> None:
                    seen.append(client)

                def run_forever(self) -> None:
                    return

            with (
                patch.object(cli, "state_path", return_value=state_file),
                patch.object(cli, "bootstrap_config", return_value=cfg_file),
                patch.object(cli, "token_path", return_value=token_file),
                patch.object(cli, "ByteApp", FakeApp),
                redirect_stdout(io.StringIO()) as stdout,
            ):
                self.assertEqual(cli._run(), 0)

            self.assertEqual(seen, [None])
            self.assertIn("local-only", stdout.getvalue())

    def test_doctor_accepts_missing_token_for_local_only_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_file = root / "state.json"
            cfg_file = root / "config.json"
            cfg_file.write_text(
                '{"schema":2,"projects":[],"sources":[],"transports":[]}',
                encoding="utf-8",
            )

            with (
                patch.object(cli, "state_path", return_value=state_file),
                patch.object(cli, "config_path", return_value=cfg_file),
                redirect_stdout(io.StringIO()) as stdout,
            ):
                self.assertEqual(cli._doctor(False), 0)

            self.assertIn("OK TELEGRAM_DISABLED", stdout.getvalue())
            self.assertIn("overall: OK", stdout.getvalue())


if __name__ == "__main__":
    unittest.main()
