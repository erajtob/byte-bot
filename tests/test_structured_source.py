"""B25 strict snapshot-v1 structured source tests."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from byte_bot.model import CheckResult, Lifecycle, SessionRole, SourceStatus
from byte_bot.structured_source import (
    SNAPSHOT_MAX_BYTES,
    SnapshotFeedState,
    observe_snapshot,
)


def snapshot_payload(
    *,
    revision: int = 1,
    producer: str = "demo-harness",
    stream: str = "boot-001",
    complete: bool = True,
    sessions: list[dict[str, object]] | None = None,
    blockers: list[dict[str, object]] | None = None,
    checks: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    return {
        "schema": 1,
        "producer_id": producer,
        "stream_id": stream,
        "revision": revision,
        "observed_at": "2026-09-18T00:00:00Z",
        "complete": complete,
        "sessions": sessions or [],
        "blockers": blockers or [],
        "checks": checks or [],
    }


def session(
    native_id: str = "worker-1",
    *,
    work_id: str = "task-7",
    lifecycle: str = "READY",
    **extra: object,
) -> dict[str, object]:
    return {
        "native_id": native_id,
        "work_id": work_id,
        "lifecycle": lifecycle,
        **extra,
    }


def check(
    check_id: str = "unit-tests",
    *,
    result: str = "pass",
    **extra: object,
) -> dict[str, object]:
    return {
        "id": check_id,
        "name": "unit tests",
        "result": result,
        **extra,
    }


class SnapshotV1Tests(unittest.TestCase):
    def _write(self, root: Path, payload: object) -> Path:
        path = root / "status.json"
        path.write_text(
            json.dumps(payload, separators=(",", ":"), ensure_ascii=False),
            encoding="utf-8",
        )
        return path

    def test_documented_snapshot_maps_typed_entities_and_usage(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            payload = snapshot_payload(
                sessions=[
                    session(
                        role="worker",
                        model="model-a",
                        provider="provider-a",
                        title="Review task 7",
                        usage={
                            "scope": "session",
                            "mode": "cumulative",
                            "measured_at": "2026-09-18T00:00:00Z",
                            "request_id": None,
                            "model": "model-a",
                            "provider": "provider-a",
                            "input_tokens": 1200,
                            "output_tokens": 200,
                            "cache_read_tokens": 100,
                            "cache_write_tokens": 20,
                            "reasoning_tokens": 50,
                            "total_tokens": 1400,
                            "request_count": 3,
                            "message_count": 5,
                            "context_used_tokens": 8000,
                            "context_limit_tokens": 32000,
                            "duration_seconds": 12.5,
                            "reported_cost": 0.25,
                            "currency": "USD",
                            "cost_kind": "reported",
                            "cache_in_input": True,
                            "reasoning_in_output": False,
                        },
                    )
                ],
                blockers=[
                    {
                        "id": "block-1",
                        "summary": "Waiting for review",
                        "resolved": False,
                        "session_id": "worker-1",
                        "reason": "human-review",
                    }
                ],
                checks=[
                    check(
                        session_id="worker-1",
                        commit="abc123",
                        summary="12 passed",
                    )
                ],
            )
            result = observe_snapshot(
                self._write(root, payload),
                SnapshotFeedState(),
                "source-alpha",
                identity_scope="machine-1",
            )

            self.assertEqual(result.errors, ())
            self.assertTrue(result.complete)
            self.assertEqual(result.health.status, SourceStatus.OK)  # type: ignore[union-attr]
            self.assertEqual(len(result.sessions), 1)
            worker = result.sessions[0]
            self.assertEqual(
                worker.id,
                "machine-1/source-alpha/demo-harness/worker-1/task-7",
            )
            self.assertEqual(
                worker.adapter_instance_id,
                "structured-file:source-alpha",
            )
            self.assertEqual(worker.lifecycle, Lifecycle.READY)
            self.assertEqual(worker.role, SessionRole.WORKER)
            self.assertIsNotNone(worker.usage)
            assert worker.usage is not None
            self.assertEqual(worker.usage.input_tokens, 1200)
            self.assertEqual(worker.usage.context_limit_tokens, 32000)
            self.assertEqual(worker.usage.cost_amount, 0.25)
            self.assertEqual(worker.usage.cost_currency, "USD")
            self.assertEqual(result.checks[0].result, CheckResult.PASS)
            self.assertEqual(result.checks[0].session_id, worker.id)
            self.assertEqual(result.blockers[0].session_id, worker.id)
            self.assertEqual(
                worker.evidence[0].source_kind,
                "structured-file",
            )

    def test_entity_identity_is_stable_across_stream_reset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = self._write(
                root,
                snapshot_payload(sessions=[session()], stream="boot-a"),
            )
            first = observe_snapshot(path, SnapshotFeedState(), "source-alpha")
            path.write_text(
                json.dumps(
                    snapshot_payload(
                        revision=0,
                        stream="boot-b",
                        sessions=[session()],
                    )
                ),
                encoding="utf-8",
            )
            second = observe_snapshot(
                path,
                first.feed_state,
                "source-alpha",
            )
            self.assertTrue(second.reset)
            self.assertEqual(
                first.sessions[0].id,
                second.sessions[0].id,
            )
            self.assertEqual(second.feed_state.stream_id, "boot-b")
            self.assertIn("boot-a", second.feed_state.retired_streams)

    def test_same_revision_same_content_is_duplicate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = self._write(
                root,
                snapshot_payload(sessions=[session()]),
            )
            first = observe_snapshot(path, SnapshotFeedState(), "source-alpha")
            second = observe_snapshot(path, first.feed_state, "source-alpha")
            self.assertTrue(second.duplicate)
            self.assertEqual(second.sessions, ())
            self.assertEqual(second.errors, ())

    def test_same_revision_different_content_conflicts_without_update(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = self._write(
                root,
                snapshot_payload(sessions=[session(lifecycle="RUNNING")]),
            )
            first = observe_snapshot(path, SnapshotFeedState(), "source-alpha")
            self._write(
                root,
                snapshot_payload(sessions=[session(lifecycle="DONE")]),
            )
            second = observe_snapshot(path, first.feed_state, "source-alpha")
            self.assertEqual(second.sessions, ())
            self.assertEqual(second.feed_state, first.feed_state)
            self.assertTrue(
                any(error.code == "revision_conflict" for error in second.errors)
            )

    def test_lower_revision_is_old_evidence_not_state_change(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = self._write(
                root,
                snapshot_payload(
                    revision=7,
                    sessions=[session(lifecycle="RUNNING")],
                ),
            )
            first = observe_snapshot(path, SnapshotFeedState(), "source-alpha")
            self._write(
                root,
                snapshot_payload(
                    revision=6,
                    sessions=[session(lifecycle="DONE")],
                ),
            )
            old = observe_snapshot(path, first.feed_state, "source-alpha")
            self.assertEqual(old.sessions, ())
            self.assertEqual(old.feed_state, first.feed_state)
            self.assertTrue(any(w.code == "old_revision" for w in old.warnings))

    def test_producer_change_is_mismatch_and_preserves_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = self._write(
                root,
                snapshot_payload(producer="producer-a", sessions=[session()]),
            )
            first = observe_snapshot(path, SnapshotFeedState(), "source-alpha")
            self._write(
                root,
                snapshot_payload(
                    revision=2,
                    producer="producer-b",
                    sessions=[session()],
                ),
            )
            changed = observe_snapshot(path, first.feed_state, "source-alpha")
            self.assertEqual(changed.sessions, ())
            self.assertEqual(changed.feed_state, first.feed_state)
            self.assertTrue(
                any(error.code == "producer_mismatch" for error in changed.errors)
            )

    def test_retired_stream_cannot_replay(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = self._write(
                root,
                snapshot_payload(stream="a", sessions=[session()]),
            )
            first = observe_snapshot(path, SnapshotFeedState(), "source-alpha")
            self._write(
                root,
                snapshot_payload(
                    revision=0,
                    stream="b",
                    sessions=[session()],
                ),
            )
            second = observe_snapshot(path, first.feed_state, "source-alpha")
            self._write(
                root,
                snapshot_payload(
                    revision=99,
                    stream="a",
                    sessions=[session(lifecycle="DONE")],
                ),
            )
            stale = observe_snapshot(path, second.feed_state, "source-alpha")
            self.assertEqual(stale.sessions, ())
            self.assertTrue(any(w.code == "stale_stream" for w in stale.warnings))

    def test_malformed_one_entity_rejects_entire_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            payload = snapshot_payload(
                sessions=[
                    session("good-worker"),
                    {
                        "native_id": "bad-worker",
                        "work_id": "task-bad",
                        "lifecycle": 7,
                    },
                ],
                checks=[check()],
            )
            result = observe_snapshot(
                self._write(root, payload),
                SnapshotFeedState(),
                "source-alpha",
            )
            self.assertEqual(result.sessions, ())
            self.assertEqual(result.checks, ())
            self.assertEqual(result.feed_state, SnapshotFeedState())
            self.assertTrue(result.errors)

    def test_future_lifecycle_maps_unknown_but_future_schema_rejects(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            future_state = observe_snapshot(
                self._write(
                    root,
                    snapshot_payload(
                        sessions=[session(lifecycle="FUTURE_STATE")],
                    ),
                ),
                SnapshotFeedState(),
                "source-alpha",
            )
            self.assertEqual(
                future_state.sessions[0].lifecycle,
                Lifecycle.UNKNOWN,
            )
            self.assertTrue(any(w.code == "unknown_enum" for w in future_state.warnings))

            payload = snapshot_payload(sessions=[session()])
            payload["schema"] = 2
            unsupported = observe_snapshot(
                self._write(root, payload),
                SnapshotFeedState(),
                "source-alpha",
            )
            self.assertEqual(unsupported.sessions, ())
            self.assertTrue(
                any(error.code == "unsupported_schema" for error in unsupported.errors)
            )

    def test_duplicate_ids_unknown_keys_and_invalid_usage_reject_whole_snapshot(self) -> None:
        cases = [
            snapshot_payload(sessions=[session(), session()]),
            snapshot_payload(
                sessions=[session(extra_private_text="must reject")]
            ),
            snapshot_payload(
                sessions=[
                    session(
                        usage={
                            "scope": "session",
                            "mode": "cumulative",
                            "measured_at": "2026-09-18T00:00:00Z",
                            "reasoning_text": "must reject",
                        }
                    )
                ]
            ),
        ]
        for payload in cases:
            with self.subTest(payload=payload), tempfile.TemporaryDirectory() as tmp:
                result = observe_snapshot(
                    self._write(Path(tmp), payload),
                    SnapshotFeedState(),
                    "source-alpha",
                )
                self.assertEqual(result.sessions, ())
                self.assertTrue(result.errors)



    def test_structured_identity_escapes_separator_and_percent_collisions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            payload = snapshot_payload(
                sessions=[
                    session("a/b", work_id="c"),
                    session("a", work_id="b/c"),
                    session("a%2Fb", work_id="c"),
                ],
            )
            result = observe_snapshot(
                self._write(root, payload),
                SnapshotFeedState(),
                "source/alpha",
            )

            self.assertEqual(result.errors, ())
            self.assertEqual(len(result.sessions), 3)
            self.assertEqual(
                {item.native_id for item in result.sessions},
                {"a/b", "a", "a%2Fb"},
            )
            self.assertEqual(
                len({item.id for item in result.sessions}),
                3,
            )

    def test_snapshot_references_resolve_regardless_of_session_array_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            payload = snapshot_payload(
                sessions=[
                    session(
                        "child",
                        work_id="child-work",
                        parent_id="parent",
                        replaces_id="parent",
                    ),
                    session(
                        "parent",
                        work_id="parent-work",
                    ),
                ],
            )
            result = observe_snapshot(
                self._write(root, payload),
                SnapshotFeedState(),
                "source-alpha",
            )

            self.assertEqual(result.errors, ())
            by_native = {item.native_id: item for item in result.sessions}
            self.assertEqual(
                by_native["child"].parent_session_id,
                by_native["parent"].id,
            )
            self.assertEqual(
                by_native["child"].replaces_session_id,
                by_native["parent"].id,
            )
            self.assertFalse(
                any(
                    warning.code == "unresolved_reference"
                    for warning in result.warnings
                )
            )

    def test_unresolved_reference_is_preserved_with_warning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            result = observe_snapshot(
                self._write(
                    root,
                    snapshot_payload(
                        sessions=[
                            session(parent_id="missing-parent")
                        ],
                        checks=[
                            check(session_id="missing-worker")
                        ],
                    ),
                ),
                SnapshotFeedState(),
                "source-alpha",
            )
            self.assertEqual(result.errors, ())
            self.assertTrue(
                any(w.code == "unresolved_reference" for w in result.warnings)
            )
            self.assertEqual(
                result.sessions[0].parent_session_id,
                "source-alpha/demo-harness/missing-parent",
            )

    def test_partial_and_complete_flag_are_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            partial = observe_snapshot(
                self._write(
                    root,
                    snapshot_payload(
                        complete=False,
                        sessions=[session()],
                    ),
                ),
                SnapshotFeedState(),
                "source-alpha",
            )
            self.assertFalse(partial.complete)
            self.assertEqual(len(partial.sessions), 1)

    def test_bom_invalid_utf8_oversize_and_incomplete_json_reject(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "status.json"
            cases = [
                b"\xef\xbb\xbf" + json.dumps(snapshot_payload()).encode(),
                b"\xff\xfe",
                b'{"schema":1',
                b"x" * (SNAPSHOT_MAX_BYTES + 1),
            ]
            expected = {
                "invalid_encoding",
                "malformed_json",
                "source_too_large",
            }
            seen: set[str] = set()
            for raw in cases:
                path.write_bytes(raw)
                result = observe_snapshot(
                    path,
                    SnapshotFeedState(),
                    "source-alpha",
                )
                self.assertEqual(result.sessions, ())
                self.assertTrue(result.errors)
                seen.add(result.errors[0].code)
            self.assertTrue(expected <= seen)


    def test_runtime_symlink_snapshot_path_is_rejected_without_reading_target(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = self._write(
                root,
                snapshot_payload(sessions=[session()]),
            )
            original = root / "status.original"
            path.rename(original)
            other = root / "other.json"
            private_text = "PRIVATE OTHER SNAPSHOT CONTENT"
            other.write_text(private_text, encoding="utf-8")
            try:
                path.symlink_to(other)
            except OSError as exc:
                self.skipTest(f"symlink unavailable: {exc}")

            result = observe_snapshot(
                path,
                SnapshotFeedState(),
                "source-alpha",
            )

            self.assertEqual(result.sessions, ())
            self.assertTrue(result.errors)
            self.assertIn(
                result.errors[0].code,
                {"read_error", "unsafe_path"},
            )
            self.assertEqual(other.read_text(encoding="utf-8"), private_text)

    def test_source_is_read_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = self._write(
                root,
                snapshot_payload(sessions=[session()]),
            )
            before = (path.read_bytes(), path.stat().st_mtime_ns)
            observe_snapshot(path, SnapshotFeedState(), "source-alpha")
            after = (path.read_bytes(), path.stat().st_mtime_ns)
            self.assertEqual(after, before)

    def test_feed_state_roundtrip(self) -> None:
        original = SnapshotFeedState(
            producer_id="producer",
            stream_id="stream",
            revision=7,
            digest="a" * 64,
            retired_streams=("old-1", "old-2"),
        )
        self.assertEqual(
            SnapshotFeedState.from_dict(original.to_dict()),
            original,
        )
        with self.assertRaises(ValueError):
            SnapshotFeedState.from_dict({"revision": -2})


if __name__ == "__main__":
    unittest.main()
