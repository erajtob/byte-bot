"""B29 Codex 0.155.1 passive capture adapter tests."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from byte_bot.adapters.codex_exec_jsonl import (
    ADAPTER_NAME,
    MAX_CAPTURE_BYTES,
    MAX_RECORDS,
    SUPPORTED_VERSION,
    CodexObservation,
    observe_codex_capture,
)
from byte_bot.app import ByteApp
from byte_bot.config import Config, ProjectConfig, SourceConfig, parse_config
from byte_bot.mobile import CachedQueryVerb, route_cached_query
from byte_bot.model import (
    Lifecycle,
    SourceStatus,
    snapshot_to_dict,
)

T0 = datetime(2026, 9, 19, 6, 0, 0, tzinfo=UTC)
FIXTURE = (
    Path(__file__).resolve().parents[1] / "docs" / "fixtures" / "codex-0.155.1-exec-minimal.jsonl"
)


class FakeClock:
    def __init__(self) -> None:
        self.seconds = 0.0

    def monotonic(self) -> float:
        return self.seconds

    def utcnow(self) -> datetime:
        return T0 + timedelta(seconds=self.seconds)


def write_records(path: Path, records: list[dict[str, object]]) -> None:
    path.write_text(
        "".join(json.dumps(record, separators=(",", ":")) + "\n" for record in records),
        encoding="utf-8",
    )


class CodexAdapterTests(unittest.TestCase):
    def test_minimal_pinned_fixture_maps_done_without_usage(self) -> None:
        result = observe_codex_capture(
            source_id="codex-main",
            path=FIXTURE,
            source_version=SUPPORTED_VERSION,
            now=T0,
        )
        self.assertTrue(result.complete)
        self.assertEqual(result.version, SUPPORTED_VERSION)
        self.assertEqual(result.health.status, SourceStatus.OK)
        self.assertFalse(result.errors)
        self.assertEqual(len(result.sessions), 1)
        session = result.sessions[0]
        self.assertEqual(session.native_id, "thread_synthetic_0001")
        self.assertEqual(session.lifecycle, Lifecycle.DONE)
        self.assertIsNone(session.model)
        self.assertIsNone(session.provider)
        self.assertIsNone(session.usage)

    def test_failed_turn_maps_failed_without_retaining_error_body(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            capture = Path(tmp) / "codex.jsonl"
            write_records(
                capture,
                [
                    {"type": "thread.started", "thread_id": "thread-fail"},
                    {"type": "turn.started"},
                    {
                        "type": "turn.failed",
                        "error": {"message": "PRIVATE FAILURE BODY"},
                    },
                ],
            )
            result = observe_codex_capture(
                source_id="codex-main",
                path=capture,
                source_version=SUPPORTED_VERSION,
                now=T0,
            )

        self.assertEqual(result.sessions[0].lifecycle, Lifecycle.FAILED)
        self.assertNotIn(
            "PRIVATE FAILURE BODY",
            json.dumps(snapshot_to_dict(_snapshot(result))),
        )

    def test_started_without_terminal_is_unknown_not_running(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            capture = Path(tmp) / "codex.jsonl"
            write_records(
                capture,
                [
                    {"type": "thread.started", "thread_id": "thread-open"},
                    {"type": "turn.started"},
                ],
            )
            result = observe_codex_capture(
                source_id="codex-main",
                path=capture,
                source_version=SUPPORTED_VERSION,
                now=T0,
            )

        self.assertEqual(result.sessions[0].lifecycle, Lifecycle.UNKNOWN)
        self.assertNotEqual(result.sessions[0].lifecycle, Lifecycle.RUNNING)

    def test_partial_terminal_record_stays_unknown_and_degraded(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            capture = Path(tmp) / "codex.jsonl"
            capture.write_text(
                '{"type":"thread.started","thread_id":"thread-partial"}\n'
                '{"type":"turn.started"}\n'
                '{"type":"turn.completed","usage":',
                encoding="utf-8",
            )
            result = observe_codex_capture(
                source_id="codex-main",
                path=capture,
                source_version=SUPPORTED_VERSION,
                now=T0,
            )

        self.assertFalse(result.complete)
        self.assertEqual(result.health.status, SourceStatus.DEGRADED)
        self.assertEqual(result.errors[0].code, "partial_record")
        self.assertEqual(result.sessions[0].lifecycle, Lifecycle.UNKNOWN)

    def test_private_item_content_is_discarded(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            capture = Path(tmp) / "codex.jsonl"
            private = "PRIVATE PROMPT TOOL OUTPUT"
            write_records(
                capture,
                [
                    {"type": "thread.started", "thread_id": "thread-private"},
                    {"type": "turn.started"},
                    {
                        "type": "item.completed",
                        "item": {
                            "type": "agent_message",
                            "text": private,
                            "arguments": {"secret": private},
                        },
                    },
                    {
                        "type": "turn.completed",
                        "usage": {
                            "input_tokens": 1,
                            "cached_input_tokens": 0,
                            "cache_write_input_tokens": 0,
                            "output_tokens": 1,
                            "reasoning_output_tokens": 0,
                        },
                    },
                ],
            )
            result = observe_codex_capture(
                source_id="codex-main",
                path=capture,
                source_version=SUPPORTED_VERSION,
                now=T0,
            )

        serialized = json.dumps(snapshot_to_dict(_snapshot(result)))
        self.assertNotIn(private, serialized)
        self.assertNotIn("agent_message", serialized)
        self.assertIsNone(result.sessions[0].usage)

    def test_wrong_version_fails_before_file_read(self) -> None:
        with patch("byte_bot.adapters.codex_exec_jsonl._read_capture") as read:
            result = observe_codex_capture(
                source_id="codex-main",
                path=Path("/does/not/matter"),
                source_version="0.155.2",
                now=T0,
            )

        read.assert_not_called()
        self.assertFalse(result.sessions)
        self.assertEqual(result.errors[0].code, "unsupported_version")
        self.assertEqual(result.health.status, SourceStatus.ERROR)

    def test_large_capture_and_record_count_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            large = root / "large.jsonl"
            large.write_bytes(b"x" * (MAX_CAPTURE_BYTES + 1))
            too_large = observe_codex_capture(
                source_id="codex-main",
                path=large,
                source_version=SUPPORTED_VERSION,
                now=T0,
            )

            many = root / "many.jsonl"
            write_records(
                many,
                [
                    {"type": "thread.started", "thread_id": "thread-many"},
                    *[
                        {"type": "item.updated", "item": {"n": index}}
                        for index in range(MAX_RECORDS)
                    ],
                ],
            )
            too_many = observe_codex_capture(
                source_id="codex-main",
                path=many,
                source_version=SUPPORTED_VERSION,
                now=T0,
            )

        self.assertEqual(too_large.errors[0].code, "capture_too_large")
        self.assertEqual(too_many.errors[0].code, "too_many_records")

    @unittest.skipUnless(os.name == "posix", "POSIX symlink gate")
    def test_runtime_symlink_is_not_followed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "private.jsonl"
            write_records(
                target,
                [{"type": "thread.started", "thread_id": "private-thread"}],
            )
            capture = root / "codex.jsonl"
            capture.symlink_to(target)

            result = observe_codex_capture(
                source_id="codex-main",
                path=capture,
                source_version=SUPPORTED_VERSION,
                now=T0,
            )

        self.assertFalse(result.sessions)
        self.assertIn(
            result.errors[0].code,
            {"capture_unavailable", "unsafe_path"},
        )


class CodexConfigTests(unittest.TestCase):
    def _raw(self, path: Path, *, version: str = SUPPORTED_VERSION):
        return {
            "schema": 2,
            "machine_name": "Fixture",
            "collection_seconds": 5,
            "projects": [{"id": "alpha", "name": "Alpha"}],
            "sources": [
                {
                    "id": "codex-main",
                    "adapter": "codex-exec-jsonl",
                    "project_id": "alpha",
                    "path": str(path),
                    "version": version,
                    "interval_seconds": 5,
                }
            ],
            "transports": [],
        }

    def test_config_requires_project_path_and_pinned_version(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            capture = Path(tmp) / "codex.jsonl"
            capture.write_text("", encoding="utf-8")
            config = parse_config(self._raw(capture))
            source = config.sources[0]

            self.assertEqual(source.adapter, "codex-exec-jsonl")
            self.assertEqual(source.project_id, "alpha")
            self.assertEqual(source.path, capture.resolve())
            self.assertEqual(source.source_version, SUPPORTED_VERSION)

            raw = self._raw(capture, version="0.155.2")
            with self.assertRaises(ValueError):
                parse_config(raw)

            raw = self._raw(capture)
            del raw["sources"][0]["project_id"]
            with self.assertRaises(ValueError):
                parse_config(raw)

    def test_config_rejects_unknown_codex_fields(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            capture = Path(tmp) / "codex.jsonl"
            capture.write_text("", encoding="utf-8")
            raw = self._raw(capture)
            raw["sources"][0]["command"] = ["codex", "exec"]
            with self.assertRaises(ValueError):
                parse_config(raw)


class CodexRuntimeTests(unittest.TestCase):
    def test_runtime_projects_capture_and_renders_done(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            capture = root / "codex.jsonl"
            write_records(
                capture,
                [
                    {"type": "thread.started", "thread_id": "thread-runtime"},
                    {"type": "turn.started"},
                    {"type": "turn.completed", "usage": {}},
                ],
            )
            config = Config(
                projects=(ProjectConfig("alpha", "Alpha"),),
                schema=2,
                collection_seconds=5,
                sources=(
                    SourceConfig(
                        source_id="codex-main",
                        adapter="codex-exec-jsonl",
                        project_id="alpha",
                        interval_seconds=5,
                        stale_after_seconds=15,
                        path=capture,
                        source_version=SUPPORTED_VERSION,
                    ),
                ),
                transports=(),
            )
            clock = FakeClock()
            app = ByteApp(
                config,
                None,
                root / "state.json",
                monotonic=clock.monotonic,
                utcnow=clock.utcnow,
                sleep=lambda _: None,
            )

            self.assertTrue(app.collect_due())
            snapshot = app.current_snapshot
            self.assertIsNotNone(snapshot)
            assert snapshot is not None
            self.assertEqual(snapshot.sessions[0].project_id, "alpha")
            self.assertEqual(snapshot.sessions[0].lifecycle, Lifecycle.DONE)
            self.assertIn(
                f"{ADAPTER_NAME}:codex-main",
                snapshot.projects[0].adapter_instance_ids,
            )
            rendered = route_cached_query(
                snapshot,
                verb=CachedQueryVerb.STATUS,
                configured_project_ids=("alpha",),
                project_id="alpha",
                now=clock.utcnow(),
            ).text
            self.assertIn("Alpha · status", rendered)
            self.assertIn("Workers: DONE 1", rendered)
            self.assertIn("Source health: OK", rendered)


def _snapshot(result: CodexObservation):
    from byte_bot.model import Machine, Snapshot

    return Snapshot(
        machine=Machine(id="machine-test", display_name="Test"),
        generated_at=T0,
        adapters=(),
        sessions=result.sessions,
        source_health=(() if result.health is None else (result.health,)),
        errors=result.errors,
    )


if __name__ == "__main__":
    unittest.main()
