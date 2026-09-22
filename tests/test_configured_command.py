"""Synthetic B13 configured-command normalization tests.

Generic exact-argv command sources bridge into normalized Snapshot
source health with zero typed entities. Opaque status/agents text stays
opaque even when it is marker-rich. No network, no external directories.
"""

from __future__ import annotations

import sys
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

from byte_bot.adapters.legacy import (
    SNAPSHOT_CAPABILITIES,
    LegacySource,
    batches_to_snapshot,
    observe_legacy,
)
from byte_bot.model import (
    Machine,
    SourceStatus,
    snapshot_to_json,
)

T0 = datetime(2026, 9, 18, 0, 0, 0, tzinfo=UTC)

MARKER_TEXT = (
    "READY DONE FAILED BLOCKED RUNNING IDLE QUEUED SUPERSEDED "
    "PASS FAIL PENDING session lifecycle check blocker ticket-123 "
    "panel:layout owner.decision workflow:done"
)


def _source(argv: tuple[str, ...], timeout: int = 5) -> LegacySource:
    return LegacySource(
        source_id="legacy:demo",
        project_id="demo",
        status_argv=argv,
        agents_argv=(),
        timeout_seconds=timeout,
    )


def _machine() -> Machine:
    return Machine(id="machine-1", display_name="Test box")


class AvailableOpaqueTests(unittest.TestCase):
    def test_available_output_stays_opaque(self) -> None:
        argv = (sys.executable, "-c", "print('hello world')")
        batch = observe_legacy(_source(argv), "status", now=T0)
        self.assertTrue(batch.complete)
        self.assertEqual(batch.health.status, SourceStatus.OK)
        self.assertIsNone(batch.error)
        self.assertEqual(batch.legacy_text, "hello world")
        self.assertEqual(batch.sessions, ())
        self.assertEqual(batch.checks, ())
        self.assertEqual(batch.blockers, ())
        self.assertEqual(batch.events, ())
        self.assertEqual(batch.argv, argv)
        snap = batches_to_snapshot(_machine(), [batch], generated_at=T0)
        self.assertEqual(snap.sessions, ())
        self.assertEqual(snap.checks, ())
        self.assertEqual(snap.blockers, ())
        self.assertEqual(snap.events, ())
        self.assertEqual(len(snap.source_health), 1)
        self.assertEqual(snap.source_health[0].status, SourceStatus.OK)
        self.assertEqual(snap.errors, ())
        # Opaque text never enters snapshot JSON.
        self.assertNotIn("hello world", snapshot_to_json(snap))

    def test_marker_rich_text_produces_zero_typed_entities(self) -> None:
        argv = (sys.executable, "-c", f"print({MARKER_TEXT!r})")
        batch = observe_legacy(_source(argv), "status", now=T0)
        self.assertTrue(batch.complete)
        self.assertIsNotNone(batch.legacy_text)
        self.assertIn("READY", batch.legacy_text or "")
        self.assertEqual(batch.sessions, ())
        self.assertEqual(batch.checks, ())
        self.assertEqual(batch.blockers, ())
        self.assertEqual(batch.events, ())
        self.assertIsNone(batch.error)
        snap = batches_to_snapshot(_machine(), [batch], generated_at=T0)
        self.assertEqual(snap.sessions, ())
        self.assertEqual(snap.checks, ())
        self.assertEqual(snap.blockers, ())
        self.assertEqual(snap.events, ())
        self.assertEqual(snap.omitted_sessions, 0)
        self.assertEqual(snap.omitted_events, 0)
        raw = snapshot_to_json(snap)
        self.assertNotIn("READY", raw)
        self.assertNotIn("ticket-123", raw)
        self.assertNotIn("panel:layout", raw)


class FailureProjectionTests(unittest.TestCase):
    def test_error_output_projects_health_and_error(self) -> None:
        argv = (sys.executable, "-c", "raise SystemExit(7)")
        batch = observe_legacy(_source(argv), "status", now=T0)
        self.assertFalse(batch.complete)
        self.assertEqual(batch.health.status, SourceStatus.ERROR)
        self.assertIsNotNone(batch.error)
        self.assertEqual(batch.error.code, "command_failed")
        self.assertIsNone(batch.legacy_text)
        self.assertEqual(batch.sessions, ())
        snap = batches_to_snapshot(_machine(), [batch], generated_at=T0)
        self.assertEqual(snap.sessions, ())
        self.assertEqual(snap.checks, ())
        self.assertEqual(snap.blockers, ())
        self.assertEqual(len(snap.source_health), 1)
        self.assertEqual(snap.source_health[0].status, SourceStatus.ERROR)
        self.assertEqual(len(snap.errors), 1)
        self.assertEqual(snap.errors[0].code, "command_failed")

    def test_timeout_projects_partial_error(self) -> None:
        argv = (sys.executable, "-c", "import time; time.sleep(30)")
        batch = observe_legacy(_source(argv, timeout=1), "status", now=T0)
        self.assertFalse(batch.complete)
        self.assertEqual(batch.error.code, "timeout")
        self.assertEqual(batch.health.status, SourceStatus.ERROR)
        self.assertIsNone(batch.legacy_text)
        snap = batches_to_snapshot(_machine(), [batch], generated_at=T0)
        self.assertEqual(snap.source_health[0].status, SourceStatus.ERROR)
        self.assertEqual(snap.errors[0].code, "timeout")
        self.assertEqual(snap.sessions, ())

    def test_truncated_overflow_projects_error_flag(self) -> None:
        code = "import sys; sys.stdout.buffer.write(b'y' * 524288)"
        batch = observe_legacy(
            _source((sys.executable, "-c", code), timeout=10), "status", now=T0
        )
        self.assertFalse(batch.complete)
        self.assertEqual(batch.error.code, "overflow")
        self.assertTrue(batch.legacy_truncated)
        self.assertIsNone(batch.legacy_text)
        snap = batches_to_snapshot(_machine(), [batch], generated_at=T0)
        self.assertEqual(snap.errors[0].code, "overflow")
        self.assertEqual(snap.sessions, ())

    def test_not_configured_projects_error(self) -> None:
        batch = observe_legacy(_source(()), "status", now=T0)
        self.assertFalse(batch.complete)
        self.assertEqual(batch.error.code, "not_configured")
        snap = batches_to_snapshot(_machine(), [batch], generated_at=T0)
        self.assertEqual(snap.errors[0].code, "not_configured")


class HealthCapabilityProjectionTests(unittest.TestCase):
    def test_capabilities_are_explicit_per_batch(self) -> None:
        batch = observe_legacy(
            _source((sys.executable, "-c", "print('ok')")), "status", now=T0
        )
        by_name = {c.name: c for c in batch.capabilities}
        self.assertEqual(by_name["sessions"].availability, "unsupported")
        self.assertEqual(by_name["checks"].availability, "unsupported")
        self.assertEqual(by_name["blockers"].availability, "unsupported")
        self.assertEqual(by_name["legacy-text"].availability, "available")
        self.assertEqual(by_name["source-health"].availability, "available")
        for cap in batch.capabilities:
            self.assertIn(
                cap.availability, ("available", "unavailable", "unsupported", "error")
            )
            self.assertTrue(cap.reason)

    def test_failed_batch_marks_legacy_text_unavailable(self) -> None:
        batch = observe_legacy(
            _source((sys.executable, "-c", "raise SystemExit(1)")), "status", now=T0
        )
        by_name = {c.name: c for c in batch.capabilities}
        self.assertEqual(by_name["legacy-text"].availability, "unavailable")
        self.assertEqual(by_name["source-health"].availability, "available")

    def test_snapshot_adapter_and_health_projection(self) -> None:
        good = observe_legacy(
            LegacySource(
                source_id="legacy:a",
                project_id="a",
                status_argv=(sys.executable, "-c", "print('a-ok')"),
                timeout_seconds=5,
            ),
            "status",
            now=T0,
        )
        bad = observe_legacy(
            LegacySource(
                source_id="legacy:b",
                project_id="b",
                status_argv=(sys.executable, "-c", "raise SystemExit(3)"),
                timeout_seconds=5,
            ),
            "status",
            now=T0,
        )
        snap = batches_to_snapshot(_machine(), [bad, good], generated_at=T0)
        self.assertEqual(
            [a.instance_id for a in snap.adapters], ["legacy:a", "legacy:b"]
        )
        for adapter in snap.adapters:
            self.assertEqual(adapter.name, "legacy-command")
            self.assertEqual(tuple(adapter.capabilities), SNAPSHOT_CAPABILITIES)
            self.assertNotIn("sessions", adapter.capabilities)
            self.assertNotIn("checks", adapter.capabilities)
            self.assertNotIn("blockers", adapter.capabilities)
        self.assertEqual(
            [h.source_id for h in snap.source_health], ["legacy:a", "legacy:b"]
        )
        health_by_id = {h.source_id: h for h in snap.source_health}
        self.assertEqual(health_by_id["legacy:a"].status, SourceStatus.OK)
        self.assertEqual(health_by_id["legacy:b"].status, SourceStatus.ERROR)
        self.assertEqual(len(snap.errors), 1)
        self.assertEqual(snap.errors[0].source_id, "legacy:b")

    def test_exact_argv_and_timeout_preserved(self) -> None:
        argv = ("prog", "exact", "a;$(evil)")
        source = LegacySource(
            source_id="legacy:x",
            project_id="x",
            status_argv=argv,
            timeout_seconds=9,
        )
        with mock.patch(
            "byte_bot.adapters.legacy.run_command",
            return_value=mock.Mock(ok=True, text="ok"),
        ) as fake:
            batch = observe_legacy(source, "status", now=T0)
        (_, timeout), _ = fake.call_args
        self.assertEqual(timeout, 9)
        self.assertEqual(batch.argv, argv)
        self.assertEqual(batch.timeout_seconds, 9)


class NoProjectSpecificParsingTests(unittest.TestCase):
    def test_adapter_source_has_no_project_vocabulary(self) -> None:
        path = Path(__file__).resolve().parent.parent / "src" / "byte_bot"
        text = (path / "adapters" / "legacy.py").read_text(encoding="utf-8")
        for token in ("ticket", "panel", "READY", "DONE", "BLOCKED", "PASS", "FAIL"):
            self.assertNotIn(token, text, f"project vocabulary leaked: {token}")


if __name__ == "__main__":
    unittest.main()
