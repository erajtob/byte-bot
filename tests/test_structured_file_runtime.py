"""B25 structured-file runner integration tests."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from byte_bot.app import ByteApp
from byte_bot.config import Config, ProjectConfig, SourceConfig
from byte_bot.mobile import CachedQueryVerb, route_cached_query
from byte_bot.model import Lifecycle, SourceStatus
from byte_bot.projects import JOURNAL_MAX_RECORD_BYTES
from byte_bot.storage import load_json

T0 = datetime(2026, 9, 18, 20, 0, 0, tzinfo=UTC)


class FakeClock:
    def __init__(self) -> None:
        self.seconds = 0.0

    def monotonic(self) -> float:
        return self.seconds

    def utcnow(self) -> datetime:
        return T0 + timedelta(seconds=self.seconds)

    def advance(self, seconds: float) -> None:
        self.seconds += seconds


def snapshot_payload(
    revision: int,
    *,
    complete: bool = True,
    sessions: list[dict[str, object]] | None = None,
    blockers: list[dict[str, object]] | None = None,
    checks: list[dict[str, object]] | None = None,
    schema: int = 1,
) -> dict[str, object]:
    return {
        "schema": schema,
        "producer_id": "snapshot-producer",
        "stream_id": "snapshot-stream",
        "revision": revision,
        "observed_at": "2026-09-18T20:00:00Z",
        "complete": complete,
        "sessions": sessions or [],
        "blockers": blockers or [],
        "checks": checks or [],
    }


def session(
    native_id: str,
    *,
    work_id: str = "work-1",
    lifecycle: str = "RUNNING",
) -> dict[str, object]:
    return {
        "native_id": native_id,
        "work_id": work_id,
        "lifecycle": lifecycle,
    }


def check(
    check_id: str,
    *,
    session_id: str | None = None,
    result: str = "pending",
) -> dict[str, object]:
    payload: dict[str, object] = {
        "id": check_id,
        "name": check_id,
        "result": result,
    }
    if session_id is not None:
        payload["session_id"] = session_id
    return payload


def blocker(
    blocker_id: str,
    *,
    session_id: str | None = None,
    resolved: bool = False,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "id": blocker_id,
        "summary": "needs human review",
        "resolved": resolved,
    }
    if session_id is not None:
        payload["session_id"] = session_id
    return payload


def event(
    sequence: int,
    kind: str,
    data: dict[str, object],
    *,
    stream: str = "events-stream",
    producer: str = "events-producer",
) -> str:
    return json.dumps(
        {
            "schema": 1,
            "producer_id": producer,
            "stream_id": stream,
            "sequence": sequence,
            "occurred_at": "2026-09-18T20:00:00Z",
            "kind": kind,
            "data": data,
        },
        separators=(",", ":"),
    )


def structured_config(
    sources: tuple[SourceConfig, ...],
    *,
    projects: tuple[ProjectConfig, ...] | None = None,
) -> Config:
    return Config(
        projects=projects
        or (
            ProjectConfig("alpha", "Alpha"),
            ProjectConfig("beta", "Beta"),
        ),
        schema=2,
        collection_seconds=2,
        sources=sources,
        transports=(),
    )


def source(
    source_id: str,
    project_id: str | None,
    path: Path,
    source_format: str,
) -> SourceConfig:
    return SourceConfig(
        source_id=source_id,
        adapter="structured-file",
        project_id=project_id,
        interval_seconds=2,
        stale_after_seconds=6,
        path=path,
        format=source_format,
    )


class StructuredRuntimeAcceptanceTests(unittest.TestCase):
    def _app(
        self,
        config: Config,
        state: Path,
        clock: FakeClock,
    ) -> ByteApp:
        return ByteApp(
            config,
            None,
            state,
            monotonic=clock.monotonic,
            utcnow=clock.utcnow,
            sleep=lambda _: None,
        )

    def test_two_unrelated_projects_render_snapshot_and_events_without_plugins(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            alpha_file = root / "alpha-status.json"
            beta_file = root / "beta-events.jsonl"
            alpha_file.write_text(
                json.dumps(
                    snapshot_payload(
                        1,
                        sessions=[
                            session(
                                "alpha-worker",
                                lifecycle="READY",
                            )
                        ],
                        checks=[
                            check(
                                "alpha-tests",
                                session_id="alpha-worker",
                                result="pass",
                            )
                        ],
                    )
                ),
                encoding="utf-8",
            )
            beta_file.write_text(
                "\n".join(
                    (
                        event(
                            4,
                            "session",
                            session(
                                "beta-worker",
                                lifecycle="RUNNING",
                            ),
                        ),
                        event(
                            5,
                            "check",
                            check(
                                "beta-tests",
                                session_id="beta-worker",
                                result="pending",
                            ),
                        ),
                    )
                )
                + "\n",
                encoding="utf-8",
            )
            config = structured_config(
                (
                    source(
                        "alpha-structured",
                        "alpha",
                        alpha_file,
                        "snapshot-v1",
                    ),
                    source(
                        "beta-structured",
                        "beta",
                        beta_file,
                        "events-v1",
                    ),
                )
            )
            clock = FakeClock()
            state = root / "state" / "state.json"

            with patch(
                "byte_bot.app.run_command",
                side_effect=AssertionError(
                    "structured-file observation executed a command"
                ),
            ):
                app = self._app(config, state, clock)
                self.assertTrue(app.collect_due())
                self.assertTrue(app.collect_due())

            snapshot = app.current_snapshot
            self.assertIsNotNone(snapshot)
            assert snapshot is not None
            sessions = {item.project_id: item for item in snapshot.sessions}
            self.assertEqual(
                sessions["alpha"].native_id,
                "alpha-worker",
            )
            self.assertEqual(
                sessions["beta"].native_id,
                "beta-worker",
            )
            checks = {item.project_id: item for item in snapshot.checks}
            self.assertEqual(checks["alpha"].result.value, "PASS")
            self.assertEqual(checks["beta"].result.value, "PENDING")
            adapters = {item.instance_id for item in snapshot.adapters}
            self.assertIn(
                "structured-file:alpha-structured",
                adapters,
            )
            self.assertIn(
                "structured-file:beta-structured",
                adapters,
            )

            alpha_status = route_cached_query(
                snapshot,
                verb=CachedQueryVerb.STATUS,
                configured_project_ids=("alpha", "beta"),
                project_id="alpha",
                now=clock.utcnow(),
            ).text
            beta_status = route_cached_query(
                snapshot,
                verb=CachedQueryVerb.STATUS,
                configured_project_ids=("alpha", "beta"),
                project_id="beta",
                now=clock.utcnow(),
            ).text
            self.assertIn("Alpha · status", alpha_status)
            self.assertIn("Workers: READY 1", alpha_status)
            self.assertIn("Checks: PASS 1", alpha_status)
            self.assertIn("Beta · status", beta_status)
            self.assertIn("Workers: RUNNING 1", beta_status)
            self.assertIn("Checks: PENDING 1", beta_status)
            self.assertIn("Source health: OK", alpha_status)
            self.assertIn("Source health: OK", beta_status)

    def test_complete_snapshot_removes_missing_session_and_check_not_blocker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            status_file = root / "status.json"
            status_file.write_text(
                json.dumps(
                    snapshot_payload(
                        1,
                        sessions=[session("worker-1")],
                        checks=[
                            check(
                                "tests",
                                session_id="worker-1",
                                result="pass",
                            )
                        ],
                        blockers=[
                            blocker(
                                "human",
                                session_id="worker-1",
                            )
                        ],
                    )
                ),
                encoding="utf-8",
            )
            config = structured_config(
                (
                    source(
                        "alpha-structured",
                        "alpha",
                        status_file,
                        "snapshot-v1",
                    ),
                ),
                projects=(ProjectConfig("alpha", "Alpha"),),
            )
            clock = FakeClock()
            app = self._app(config, root / "state.json", clock)
            self.assertTrue(app.collect_due())
            self.assertEqual(len(app.current_snapshot.sessions), 1)  # type: ignore[union-attr]
            self.assertEqual(len(app.current_snapshot.checks), 1)  # type: ignore[union-attr]
            self.assertEqual(len(app.current_snapshot.blockers), 1)  # type: ignore[union-attr]

            status_file.write_text(
                json.dumps(snapshot_payload(2)),
                encoding="utf-8",
            )
            clock.advance(2)
            self.assertTrue(app.collect_due())
            snapshot = app.current_snapshot
            assert snapshot is not None
            self.assertEqual(snapshot.sessions, ())
            self.assertEqual(snapshot.checks, ())
            self.assertEqual(len(snapshot.blockers), 1)
            self.assertIsNone(snapshot.blockers[0].resolved_at)

    def test_incomplete_snapshot_only_upserts_and_never_clears_absence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            status_file = root / "status.json"
            status_file.write_text(
                json.dumps(
                    snapshot_payload(
                        1,
                        sessions=[session("worker-a")],
                        checks=[check("check-a")],
                    )
                ),
                encoding="utf-8",
            )
            config = structured_config(
                (
                    source(
                        "alpha-structured",
                        "alpha",
                        status_file,
                        "snapshot-v1",
                    ),
                ),
                projects=(ProjectConfig("alpha", "Alpha"),),
            )
            clock = FakeClock()
            app = self._app(config, root / "state.json", clock)
            self.assertTrue(app.collect_due())

            status_file.write_text(
                json.dumps(
                    snapshot_payload(
                        2,
                        complete=False,
                        sessions=[
                            session(
                                "worker-b",
                                work_id="work-b",
                            )
                        ],
                    )
                ),
                encoding="utf-8",
            )
            clock.advance(2)
            self.assertTrue(app.collect_due())
            snapshot = app.current_snapshot
            assert snapshot is not None
            self.assertEqual(
                {item.native_id for item in snapshot.sessions},
                {"worker-a", "worker-b"},
            )
            self.assertEqual(
                {item.name for item in snapshot.checks},
                {"check-a"},
            )

    def test_malformed_or_future_snapshot_preserves_last_known_entities(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            status_file = root / "status.json"
            status_file.write_text(
                json.dumps(
                    snapshot_payload(
                        1,
                        sessions=[session("worker-a")],
                    )
                ),
                encoding="utf-8",
            )
            config = structured_config(
                (
                    source(
                        "alpha-structured",
                        "alpha",
                        status_file,
                        "snapshot-v1",
                    ),
                ),
                projects=(ProjectConfig("alpha", "Alpha"),),
            )
            clock = FakeClock()
            app = self._app(config, root / "state.json", clock)
            self.assertTrue(app.collect_due())

            status_file.write_text(
                json.dumps(
                    snapshot_payload(
                        2,
                        schema=2,
                        sessions=[
                            session(
                                "fabricated",
                                lifecycle="DONE",
                            )
                        ],
                    )
                ),
                encoding="utf-8",
            )
            clock.advance(2)
            self.assertTrue(app.collect_due())
            snapshot = app.current_snapshot
            assert snapshot is not None
            self.assertEqual(
                [item.native_id for item in snapshot.sessions],
                ["worker-a"],
            )
            health = {
                item.source_id: item.status
                for item in snapshot.source_health
            }
            self.assertEqual(
                health["alpha-structured"],
                SourceStatus.ERROR,
            )
            self.assertTrue(
                any(
                    error.code == "unsupported_schema"
                    for error in snapshot.errors
                )
            )
            self.assertNotIn(
                "fabricated",
                json.dumps(
                    load_json(
                        root / "state.json",
                    ),
                    sort_keys=True,
                ),
            )

    def test_events_remove_session_changes_membership_without_done(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            events_file = root / "events.jsonl"
            events_file.write_text(
                "\n".join(
                    (
                        event(
                            1,
                            "session",
                            session(
                                "worker-1",
                                lifecycle="RUNNING",
                            ),
                        ),
                        event(
                            2,
                            "remove_session",
                            {"native_id": "worker-1"},
                        ),
                    )
                )
                + "\n",
                encoding="utf-8",
            )
            config = structured_config(
                (
                    source(
                        "alpha-events",
                        "alpha",
                        events_file,
                        "events-v1",
                    ),
                ),
                projects=(ProjectConfig("alpha", "Alpha"),),
            )
            clock = FakeClock()
            app = self._app(config, root / "state.json", clock)
            self.assertTrue(app.collect_due())
            snapshot = app.current_snapshot
            assert snapshot is not None
            self.assertEqual(snapshot.sessions, ())
            self.assertEqual(len(snapshot.events), 2)
            self.assertEqual(
                snapshot.events[-1].kind,
                "journal.session",
            )
            self.assertFalse(
                any(
                    value in {"DONE", "FAILED"}
                    for event_item in snapshot.events
                    for value in event_item.payload.values()
                )
            )

    def test_events_cursor_survives_restart_without_replaying_existing_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            events_file = root / "events.jsonl"
            events_file.write_text(
                event(
                    1,
                    "session",
                    session("worker-1"),
                )
                + "\n",
                encoding="utf-8",
            )
            config = structured_config(
                (
                    source(
                        "alpha-events",
                        "alpha",
                        events_file,
                        "events-v1",
                    ),
                ),
                projects=(ProjectConfig("alpha", "Alpha"),),
            )
            state = root / "state" / "state.json"
            clock = FakeClock()
            first = self._app(config, state, clock)
            self.assertTrue(first.collect_due())
            first_state = load_json(state)
            accepted_before = tuple(first_state["accepted_event_ids"])

            restarted = self._app(config, state, clock)
            self.assertTrue(restarted.collect_due())
            snapshot = restarted.current_snapshot
            assert snapshot is not None
            self.assertEqual(len(snapshot.sessions), 1)
            second_state = load_json(state)
            self.assertEqual(
                tuple(second_state["accepted_event_ids"]),
                accepted_before,
            )

    def test_complete_snapshot_work_id_change_replaces_current_work(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            status_file = root / "status.json"
            status_file.write_text(
                json.dumps(
                    snapshot_payload(
                        1,
                        sessions=[
                            session(
                                "worker-1",
                                work_id="work-old",
                                lifecycle="DONE",
                            )
                        ],
                    )
                ),
                encoding="utf-8",
            )
            config = structured_config(
                (
                    source(
                        "alpha-structured",
                        "alpha",
                        status_file,
                        "snapshot-v1",
                    ),
                ),
                projects=(ProjectConfig("alpha", "Alpha"),),
            )
            clock = FakeClock()
            app = self._app(config, root / "state.json", clock)
            self.assertTrue(app.collect_due())
            first = app.current_snapshot
            assert first is not None
            self.assertEqual(first.sessions[0].lifecycle, Lifecycle.DONE)

            status_file.write_text(
                json.dumps(
                    snapshot_payload(
                        2,
                        sessions=[
                            session(
                                "worker-1",
                                work_id="work-new",
                                lifecycle="RUNNING",
                            )
                        ],
                    )
                ),
                encoding="utf-8",
            )
            clock.advance(2)
            self.assertTrue(app.collect_due())
            second = app.current_snapshot
            assert second is not None
            self.assertEqual(len(second.sessions), 1)
            self.assertEqual(second.sessions[0].work_id, "work-new")
            self.assertEqual(second.sessions[0].lifecycle, Lifecycle.RUNNING)
            self.assertNotIn(
                "work-old",
                {item.work_id for item in second.sessions},
            )

    def test_explicit_blocker_resolution_updates_same_blocker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            status_file = root / "status.json"
            status_file.write_text(
                json.dumps(
                    snapshot_payload(
                        1,
                        blockers=[blocker("human")],
                    )
                ),
                encoding="utf-8",
            )
            config = structured_config(
                (
                    source(
                        "alpha-structured",
                        "alpha",
                        status_file,
                        "snapshot-v1",
                    ),
                ),
                projects=(ProjectConfig("alpha", "Alpha"),),
            )
            clock = FakeClock()
            app = self._app(config, root / "state.json", clock)
            self.assertTrue(app.collect_due())
            first = app.current_snapshot
            assert first is not None
            self.assertIsNone(first.blockers[0].resolved_at)

            status_file.write_text(
                json.dumps(
                    snapshot_payload(
                        2,
                        blockers=[blocker("human", resolved=True)],
                    )
                ),
                encoding="utf-8",
            )
            clock.advance(2)
            self.assertTrue(app.collect_due())
            second = app.current_snapshot
            assert second is not None
            self.assertEqual(len(second.blockers), 1)
            self.assertIsNotNone(second.blockers[0].resolved_at)

    def test_events_invalid_and_oversize_records_do_not_fabricate_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            events_file = root / "events.jsonl"
            private_text = "PRIVATE_REASONING_MUST_NOT_PERSIST"
            events_file.write_bytes(
                b"\xff\xfe invalid utf8\n"
                + (
                    ("{" + private_text + ("x" * JOURNAL_MAX_RECORD_BYTES))
                    .encode("utf-8")
                    + b"\n"
                )
                + event(
                    3,
                    "session",
                    session("worker-good", lifecycle="RUNNING"),
                ).encode("utf-8")
                + b"\n"
            )
            config = structured_config(
                (
                    source(
                        "alpha-events",
                        "alpha",
                        events_file,
                        "events-v1",
                    ),
                ),
                projects=(ProjectConfig("alpha", "Alpha"),),
            )
            clock = FakeClock()
            state_file = root / "state" / "state.json"
            app = self._app(config, state_file, clock)
            self.assertTrue(app.collect_due())
            snapshot = app.current_snapshot
            assert snapshot is not None
            self.assertEqual(
                [item.native_id for item in snapshot.sessions],
                ["worker-good"],
            )
            self.assertTrue(snapshot.errors)
            serialized = json.dumps(load_json(state_file), sort_keys=True)
            self.assertNotIn(private_text, serialized)

    def test_events_file_replacement_rebaselines_without_old_replay(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            events_file = root / "events.jsonl"
            events_file.write_text(
                event(
                    1,
                    "session",
                    session("worker-1", lifecycle="RUNNING"),
                    stream="stream-a",
                )
                + "\n",
                encoding="utf-8",
            )
            config = structured_config(
                (
                    source(
                        "alpha-events",
                        "alpha",
                        events_file,
                        "events-v1",
                    ),
                ),
                projects=(ProjectConfig("alpha", "Alpha"),),
            )
            clock = FakeClock()
            app = self._app(config, root / "state.json", clock)
            self.assertTrue(app.collect_due())
            first = app.current_snapshot
            assert first is not None
            self.assertEqual(len(first.sessions), 1)
            first_id = first.sessions[0].id

            rotated = root / "events.old"
            events_file.rename(rotated)
            events_file.write_text(
                event(
                    1,
                    "session",
                    session("worker-1", lifecycle="READY"),
                    stream="stream-b",
                )
                + "\n",
                encoding="utf-8",
            )
            clock.advance(2)
            self.assertTrue(app.collect_due())
            second = app.current_snapshot
            assert second is not None
            self.assertEqual(len(second.sessions), 1)
            self.assertEqual(second.sessions[0].id, first_id)
            self.assertEqual(second.sessions[0].lifecycle, Lifecycle.READY)
            self.assertTrue(
                any(
                    warning.code in {"byte_reset", "stream_reset"}
                    for warning in second.warnings
                )
            )


    def test_events_file_replacement_cannot_silently_change_producer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            events_file = root / "events.jsonl"
            events_file.write_text(
                event(
                    1,
                    "session",
                    session("worker-1", lifecycle="RUNNING"),
                    stream="stream-a",
                )
                + "\n",
                encoding="utf-8",
            )
            config = structured_config(
                (
                    source(
                        "alpha-events",
                        "alpha",
                        events_file,
                        "events-v1",
                    ),
                ),
                projects=(ProjectConfig("alpha", "Alpha"),),
            )
            clock = FakeClock()
            app = self._app(config, root / "state.json", clock)
            self.assertTrue(app.collect_due())
            first = app.current_snapshot
            assert first is not None
            self.assertEqual([item.native_id for item in first.sessions], ["worker-1"])

            rotated = root / "events.old"
            events_file.rename(rotated)
            events_file.write_text(
                event(
                    1,
                    "session",
                    session("attacker-worker", lifecycle="DONE"),
                    stream="stream-b",
                    producer="different-producer",
                )
                + "\n",
                encoding="utf-8",
            )
            clock.advance(2)
            self.assertTrue(app.collect_due())

            second = app.current_snapshot
            assert second is not None
            self.assertEqual([item.native_id for item in second.sessions], ["worker-1"])
            self.assertTrue(
                any(error.code == "producer_mismatch" for error in second.errors)
            )
            state = load_json(root / "state.json")
            feed = state["normalized_journals"]["alpha-events"]["feed"]
            self.assertEqual(feed["active_producer"], "events-producer")

    def test_unassociated_structured_source_keeps_project_null(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            status_file = root / "machine.json"
            status_file.write_text(
                json.dumps(
                    snapshot_payload(
                        1,
                        sessions=[session("machine-worker")],
                    )
                ),
                encoding="utf-8",
            )
            config = structured_config(
                (
                    source(
                        "machine-source",
                        None,
                        status_file,
                        "snapshot-v1",
                    ),
                ),
                projects=(),
            )
            clock = FakeClock()
            app = self._app(config, root / "state.json", clock)
            self.assertTrue(app.collect_due())
            snapshot = app.current_snapshot
            assert snapshot is not None
            self.assertEqual(len(snapshot.sessions), 1)
            self.assertIsNone(snapshot.sessions[0].project_id)


if __name__ == "__main__":
    unittest.main()
