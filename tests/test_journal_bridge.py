"""Synthetic tests for the generic journal/structured-event bridge (B14)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from byte_bot.journal_bridge import (
    JournalFeedState,
    baseline_feed_cursor,
    empty_feed_state,
    observe_journal,
    observe_lines,
    reset_feed_state,
)
from byte_bot.model import CheckResult, Lifecycle
from byte_bot.projects import JournalCursor


def _record(sequence, kind, data, **overrides):
    envelope = {
        "schema": 1,
        "producer_id": "demo-harness",
        "stream_id": "boot-001",
        "sequence": sequence,
        "occurred_at": "2026-09-18T00:00:05Z",
        "kind": kind,
        "data": data,
    }
    envelope.update(overrides)
    return json.dumps(envelope, separators=(",", ":"))


def _session_data(native="worker-1", work="task-7", lifecycle="DONE"):
    return {"native_id": native, "work_id": work, "lifecycle": lifecycle}


def _check_data(cid="unit-tests", name="unit tests", result="pass"):
    return {"id": cid, "name": name, "result": result}


def _blocker_data(bid="block-1", summary="waiting on input", resolved=False):
    return {"id": bid, "summary": summary, "resolved": resolved}


class ValidRecordsTests(unittest.TestCase):
    def test_session_check_blocker_create_typed_observations(self) -> None:
        lines = [
            _record(1, "session", _session_data()),
            _record(2, "check", _check_data()),
            _record(3, "blocker", _blocker_data()),
        ]
        result = observe_lines(lines, empty_feed_state(), "journal-1")
        self.assertEqual(len(result.sessions), 1)
        self.assertEqual(result.sessions[0].lifecycle, Lifecycle.DONE)
        self.assertEqual(result.sessions[0].native_id, "worker-1")
        self.assertEqual(
            result.sessions[0].id,
            "journal-1/boot-001/worker-1/task-7",
        )
        self.assertEqual(len(result.checks), 1)
        self.assertEqual(result.checks[0].result, CheckResult.PASS)
        self.assertEqual(
            result.checks[0].id,
            "journal-1/boot-001/unit-tests",
        )
        self.assertIsNone(result.checks[0].session_id)
        self.assertEqual(len(result.blockers), 1)
        self.assertEqual(
            result.blockers[0].id,
            "journal-1/boot-001/block-1",
        )
        self.assertIsNone(result.blockers[0].session_id)
        self.assertIsNone(result.blockers[0].resolved_at)
        self.assertEqual(len(result.events), 3)
        kinds = sorted(event.kind for event in result.events)
        self.assertEqual(kinds, ["journal.blocker", "journal.check", "journal.session"])
        for event in result.events:
            self.assertEqual(event.source_id, "journal-1")
            self.assertIn("boot-001", event.cursor)
            self.assertIn("demo-harness", event.source_version or "")
        for session in result.sessions:
            self.assertEqual(session.evidence[0].source_kind, "journal")
            self.assertEqual(session.evidence[0].source_id, "journal-1")
            self.assertEqual(session.evidence[0].field_version, "structured-source-v1")

    def test_explicit_blocker_resolution_sets_resolved_at(self) -> None:
        lines = [_record(1, "blocker", _blocker_data(resolved=True))]
        result = observe_lines(lines, empty_feed_state(), "journal-1")
        self.assertEqual(len(result.blockers), 1)
        self.assertIsNotNone(result.blockers[0].resolved_at)

    def test_activity_emits_bounded_semantic_event_without_changing_lifecycle(self) -> None:
        lines = [
            _record(1, "session", _session_data(lifecycle="RUNNING")),
            _record(
                2,
                "activity",
                {
                    "session_id": "worker-1",
                    "kind": "tool",
                    "label": "read",
                    "state": "done",
                },
            ),
            _record(
                3,
                "activity",
                {
                    "session_id": "worker-1",
                    "kind": "task",
                    "label": "implement_adapter_fixture",
                    "state": "running",
                },
            ),
        ]
        result = observe_lines(lines, empty_feed_state(), "journal-1")

        self.assertEqual(result.sessions[0].lifecycle, Lifecycle.RUNNING)
        activities = [event for event in result.events if event.kind == "session.activity"]
        self.assertEqual(len(activities), 2)
        self.assertTrue(all(item.entity_id == result.sessions[0].id for item in activities))
        self.assertEqual(
            activities[0].payload,
            {"kind": "tool", "label": "read", "state": "DONE"},
        )
        self.assertEqual(
            activities[1].payload,
            {"kind": "task", "label": "implement_adapter_fixture", "state": "RUNNING"},
        )

    def test_remove_session_emits_event_without_lifecycle(self) -> None:
        lines = [_record(1, "remove_session", {"native_id": "worker-1"})]
        result = observe_lines(lines, empty_feed_state(), "journal-1")
        self.assertEqual(result.sessions, ())
        self.assertEqual(len(result.events), 1)
        self.assertEqual(result.events[0].kind, "journal.remove_session")

    def test_future_lifecycle_maps_to_unknown_with_warning(self) -> None:
        lines = [_record(1, "session", _session_data(lifecycle="FUTURE-STATE"))]
        result = observe_lines(lines, empty_feed_state(), "journal-1")
        self.assertEqual(result.sessions[0].lifecycle, Lifecycle.UNKNOWN)
        warning = next(w for w in result.warnings if w.code == "unknown_enum")
        self.assertIsNone(warning.value)


class DuplicateOrderTests(unittest.TestCase):
    def test_duplicate_sequence_identical_payload_ignored(self) -> None:
        line = _record(1, "session", _session_data())
        first = observe_lines([line], empty_feed_state(), "journal-1")
        self.assertEqual(len(first.sessions), 1)
        second = observe_lines([line], first.feed_state, "journal-1")
        self.assertEqual(second.sessions, ())
        self.assertEqual(second.events, ())
        self.assertIn("duplicate", second.advisory[0].lower())

    def test_conflict_sequence_different_payload_rejected(self) -> None:
        first = observe_lines(
            [_record(1, "session", _session_data(lifecycle="RUNNING"))],
            empty_feed_state(),
            "journal-1",
        )
        second = observe_lines(
            [_record(1, "session", _session_data(lifecycle="DONE"))],
            first.feed_state,
            "journal-1",
        )
        self.assertEqual(second.sessions, ())
        self.assertEqual(second.events, ())
        self.assertTrue(any(e.code == "sequence_conflict" for e in second.errors))

    def test_lower_sequence_ignored_and_gap_noted(self) -> None:
        state = empty_feed_state()
        first = observe_lines(
            [_record(5, "session", _session_data())], state, "journal-1"
        )
        self.assertEqual(len(first.sessions), 1)
        old = observe_lines(
            [_record(2, "session", _session_data(native="worker-2"))],
            first.feed_state,
            "journal-1",
        )
        self.assertEqual(old.sessions, ())
        gap = observe_lines(
            [_record(8, "check", _check_data())], first.feed_state, "journal-1"
        )
        self.assertEqual(len(gap.checks), 1)
        self.assertTrue(any(w.code == "sequence_gap" for w in gap.warnings))

    def test_stream_change_rebaselines_and_retired_stream_is_stale(self) -> None:
        first = observe_lines(
            [_record(1, "session", _session_data())], empty_feed_state(), "journal-1"
        )
        changed_line = _record(1, "session", _session_data())
        changed = json.loads(changed_line)
        changed["stream_id"] = "boot-002"
        second = observe_lines([json.dumps(changed)], first.feed_state, "journal-1")
        self.assertTrue(second.reset)
        self.assertTrue(any(e.kind == "journal.reset" for e in second.events))
        stale = json.loads(_record(2, "session", _session_data()))
        stale["stream_id"] = "boot-001"
        third = observe_lines([json.dumps(stale)], second.feed_state, "journal-1")
        self.assertEqual(third.sessions, ())
        self.assertTrue(any(w.code == "stale_stream" for w in third.warnings))


class UnknownMalformedTests(unittest.TestCase):
    def test_unknown_kind_is_advisory_only(self) -> None:
        result = observe_lines(
            [_record(1, "teleport", {"native_id": "worker-1"})],
            empty_feed_state(),
            "journal-1",
        )
        self.assertEqual(result.sessions, ())
        self.assertEqual(result.checks, ())
        self.assertEqual(result.blockers, ())
        self.assertEqual(result.events, ())
        warning = next(w for w in result.warnings if w.code == "unknown_kind")
        self.assertIsNone(warning.value)

    def test_unknown_fields_rejected(self) -> None:
        envelope = json.loads(_record(1, "session", _session_data()))
        envelope["extra"] = "nope"
        result = observe_lines([json.dumps(envelope)], empty_feed_state(), "journal-1")
        self.assertEqual(result.sessions, ())
        self.assertTrue(any(w.code == "unknown_fields" for w in result.warnings))

    def test_activity_rejects_content_fields_control_text_and_unknown_kind(self) -> None:
        base = empty_feed_state()
        cases = (
            {
                "session_id": "worker-1",
                "kind": "tool",
                "label": "read",
                "state": "running",
                "arguments": {"path": "/private/file"},
            },
            {
                "session_id": "worker-1",
                "kind": "tool",
                "label": "read\nsecret",
                "state": "running",
            },
            {
                "session_id": "worker-1",
                "kind": "prompt",
                "label": "private-prompt",
                "state": "running",
            },
            {
                "session_id": "worker-1",
                "kind": "task",
                "label": "read /private/file",
                "state": "running",
            },
            {
                "session_id": "worker-1",
                "kind": "tool",
                "label": "x" * 65,
                "state": "running",
            },
        )
        for index, data in enumerate(cases, start=1):
            with self.subTest(index=index):
                result = observe_lines(
                    [_record(index, "activity", data)],
                    base,
                    "journal-1",
                )
                self.assertEqual(result.events, ())
                self.assertTrue(result.errors)

    def test_malformed_and_legacy_lines_stay_opaque(self) -> None:
        result = observe_lines(
            ["{not json", "plain legacy text line", ""],
            empty_feed_state(),
            "journal-1",
        )
        self.assertEqual(result.sessions, ())
        self.assertEqual(result.checks, ())
        self.assertEqual(result.blockers, ())
        self.assertEqual(result.events, ())
        self.assertGreaterEqual(len(result.advisory), 2)
        self.assertTrue(result.errors)

    def test_unsupported_schema_halts_without_cursor_advance(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            journal = Path(tmp) / "events.log"
            good = _record(1, "session", _session_data()) + "\n"
            bad_envelope = json.loads(_record(2, "session", _session_data()))
            bad_envelope["schema"] = 2
            bad = json.dumps(bad_envelope) + "\n"
            journal.write_text(good + bad, encoding="utf-8")
            start = JournalCursor()
            result = observe_journal(journal, start, empty_feed_state(), "journal-1")
            self.assertTrue(result.halted)
            self.assertTrue(any(e.code == "unsupported_schema" for e in result.errors))
            self.assertEqual(result.cursor, start)
            # Valid prefix was observed but cursor stays until rebaseline.
            self.assertEqual(len(result.sessions), 1)
            fresh_cursor = baseline_feed_cursor(journal)
            fresh_state = reset_feed_state()
            retried = observe_journal(journal, fresh_cursor, fresh_state, "journal-1")
            self.assertFalse(retried.halted)
            self.assertEqual(retried.sessions, ())


class LegacySuccessTextTests(unittest.TestCase):
    def test_ready_done_pass_text_creates_no_typed_success(self) -> None:
        lines = [
            "READY DONE PASS all tasks complete",
            "worker-1 DONE task-7 PASS 12 passed",
            "status: READY for review",
        ]
        result = observe_lines(lines, empty_feed_state(), "journal-1")
        self.assertEqual(result.sessions, ())
        self.assertEqual(result.checks, ())
        self.assertEqual(result.blockers, ())
        self.assertEqual(result.events, ())
        lifecycles = [s.lifecycle for s in result.sessions]
        self.assertNotIn(Lifecycle.READY, lifecycles)
        self.assertNotIn(Lifecycle.DONE, lifecycles)

    def test_content_cannot_select_commands_or_adapters(self) -> None:
        envelope = json.loads(_record(1, "session", _session_data()))
        envelope["command"] = ["rm", "-rf", "/"]
        envelope["adapter"] = "evil-adapter"
        result = observe_lines([json.dumps(envelope)], empty_feed_state(), "journal-1")
        self.assertEqual(result.sessions, ())
        self.assertEqual(result.events, ())
        self.assertTrue(any(w.code == "unknown_fields" for w in result.warnings))


class CursorResetTests(unittest.TestCase):
    def test_append_advances_cursor_and_restart_suppresses_duplicates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            journal = Path(tmp) / "events.log"
            journal.write_text("", encoding="utf-8")
            cursor = baseline_feed_cursor(journal)
            state: JournalFeedState = empty_feed_state()
            with journal.open("a", encoding="utf-8") as handle:
                handle.write(_record(1, "session", _session_data()) + "\n")
            first = observe_journal(journal, cursor, state, "journal-1")
            self.assertEqual(len(first.sessions), 1)
            self.assertFalse(first.reset)
            # Restart with persisted cursor/state replays no typed observations.
            replay_lines = journal.read_text(encoding="utf-8").splitlines()
            replay = observe_lines(replay_lines, first.feed_state, "journal-1")
            # Replaying old bytes from scratch is old evidence, not new success.
            self.assertEqual(replay.sessions, ())
            second = observe_journal(journal, first.cursor, first.feed_state, "journal-1")
            self.assertEqual(second.sessions, ())
            self.assertEqual(second.events, ())

    def test_rotation_rebaselines_without_replay(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            journal = Path(tmp) / "events.log"
            journal.write_text(_record(1, "session", _session_data()) + "\n",
                               encoding="utf-8")
            cursor = JournalCursor()
            state = empty_feed_state()
            first = observe_journal(journal, cursor, state, "journal-1")
            self.assertEqual(len(first.sessions), 1)
            rotated = Path(tmp) / "events.log.1"
            journal.rename(rotated)
            journal.write_text(_record(2, "check", _check_data()) + "\n",
                               encoding="utf-8")
            second = observe_journal(journal, first.cursor, first.feed_state, "journal-1")
            self.assertTrue(second.reset)
            self.assertEqual(len(second.checks), 1)
            self.assertEqual(second.sessions, ())

    def test_feed_state_roundtrip(self) -> None:
        first = observe_lines(
            [_record(1, "session", _session_data())], empty_feed_state(), "journal-1"
        )
        restored = JournalFeedState.from_dict(first.feed_state.to_dict())
        self.assertEqual(restored, first.feed_state)
        with self.assertRaises(ValueError):
            JournalFeedState.from_dict({"max_sequence": -5})


if __name__ == "__main__":
    unittest.main()