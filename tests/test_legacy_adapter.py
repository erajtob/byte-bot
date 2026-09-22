"""Deterministic B12 legacy bridge tests. Synthetic fixtures only."""

from __future__ import annotations

import dataclasses
import sys
import unittest
from datetime import UTC, datetime
from unittest import mock

from byte_bot.adapters.legacy import (
    ADAPTER_NAME,
    COMPAT_ENTRY_MAX_BYTES,
    CompatibilityCache,
    LegacyDisclosurePolicy,
    LegacySource,
    build_legacy_source,
    build_runtime_settings,
    is_external_opaque_allowed,
    legacy_source_id,
    observe_legacy,
)
from byte_bot.config import Config, ProjectConfig
from byte_bot.model import SourceStatus

T0 = datetime(2026, 9, 18, 0, 0, 0, tzinfo=UTC)


def _source(argv: tuple[str, ...], timeout: int = 5) -> LegacySource:
    return LegacySource(
        source_id="legacy:demo",
        project_id="demo",
        status_argv=argv,
        agents_argv=(),
        timeout_seconds=timeout,
    )


class NormalTextTests(unittest.TestCase):
    def test_normal_text_is_legacy_only(self) -> None:
        source = _source((sys.executable, "-c", "print('hello world')"))
        batch = observe_legacy(source, "status", now=T0)
        self.assertTrue(batch.complete)
        self.assertEqual(batch.health.status, SourceStatus.OK)
        self.assertIsNone(batch.error)
        self.assertEqual(batch.legacy_text, "hello world")
        self.assertEqual(batch.sessions, ())
        self.assertEqual(batch.checks, ())
        self.assertEqual(batch.blockers, ())
        self.assertEqual(batch.events, ())
        self.assertFalse(batch.legacy_truncated)
        self.assertEqual(batch.argv, source.status_argv)

    def test_marker_text_produces_zero_typed_success_entities(self) -> None:
        argv = (sys.executable, "-c", "print('READY DONE FAILED BLOCKED PASS')")
        batch = observe_legacy(_source(argv), "status", now=T0)
        self.assertTrue(batch.complete)
        self.assertIn("READY", batch.legacy_text or "")
        self.assertEqual(batch.sessions, ())
        self.assertEqual(batch.checks, ())
        self.assertEqual(batch.blockers, ())
        self.assertEqual(batch.events, ())
        self.assertIsNone(batch.error)

    def test_batch_metadata_is_explicit(self) -> None:
        source = _source((sys.executable, "-c", "print('ok')"))
        batch = observe_legacy(source, "status", now=T0)
        self.assertEqual(batch.source_id, "legacy:demo")
        self.assertEqual(batch.adapter_name, ADAPTER_NAME)
        self.assertTrue(batch.adapter_version)
        names = {c.name for c in batch.capabilities}
        self.assertTrue(
            {"sessions", "checks", "blockers", "legacy-text", "source-health"}
            <= names
        )
        for cap in batch.capabilities:
            self.assertIn(
                cap.availability, ("available", "unavailable", "unsupported", "error")
            )
            self.assertTrue(cap.reason)
        self.assertIsNotNone(batch.health)
        self.assertEqual(batch.observed_at, T0)


class FailureMappingTests(unittest.TestCase):
    def test_timeout_is_partial_error(self) -> None:
        argv = (sys.executable, "-c", "import time; time.sleep(30)")
        batch = observe_legacy(_source(argv, timeout=1), "status", now=T0)
        self.assertFalse(batch.complete)
        self.assertEqual(batch.health.status, SourceStatus.ERROR)
        self.assertIsNotNone(batch.error)
        self.assertEqual(batch.error.code, "timeout")
        self.assertIsNone(batch.legacy_text)
        self.assertEqual(batch.sessions, ())

    def test_nonzero_exit_is_partial_error(self) -> None:
        argv = (sys.executable, "-c", "raise SystemExit(7)")
        batch = observe_legacy(_source(argv), "status", now=T0)
        self.assertFalse(batch.complete)
        self.assertEqual(batch.error.code, "command_failed")
        self.assertIn("7", batch.error.message)
        self.assertIsNone(batch.legacy_text)

    def test_missing_executable_is_partial_error(self) -> None:
        batch = observe_legacy(
            _source(("byte_bot-definitely-missing-binary-xyz",)), "status", now=T0
        )
        self.assertFalse(batch.complete)
        self.assertEqual(batch.error.code, "not_found")
        self.assertIsNone(batch.legacy_text)

    def test_missing_command_is_partial_error(self) -> None:
        batch = observe_legacy(_source(()), "status", now=T0)
        self.assertFalse(batch.complete)
        self.assertEqual(batch.error.code, "not_configured")
        self.assertIsNone(batch.legacy_text)

    def test_overflow_is_partial_error(self) -> None:
        code = "import sys; sys.stdout.buffer.write(b'y' * 524288)"
        batch = observe_legacy(
            _source((sys.executable, "-c", code), timeout=10), "status", now=T0
        )
        self.assertFalse(batch.complete)
        self.assertEqual(batch.error.code, "overflow")
        self.assertTrue(batch.legacy_truncated)
        self.assertIsNone(batch.legacy_text)


class TimeoutOverrideTests(unittest.TestCase):
    def test_per_project_timeout_preserved(self) -> None:
        project = ProjectConfig(
            "Demo",
            "Demo",
            status_command=(sys.executable, "-c", "print('x')"),
            command_timeout_seconds=12,
        )
        source = build_legacy_source(project, default_timeout=6)
        self.assertEqual(source.timeout_seconds, 12)
        self.assertEqual(source.status_argv, project.status_command)
        self.assertEqual(source.source_id, legacy_source_id("Demo"))

    def test_default_timeout_used_without_override(self) -> None:
        project = ProjectConfig(
            "demo", "Demo", status_command=(sys.executable, "-c", "print('x')")
        )
        source = build_legacy_source(project, default_timeout=6)
        self.assertEqual(source.timeout_seconds, 6)

    def test_observe_uses_override_timeout(self) -> None:
        project = ProjectConfig(
            "demo",
            "Demo",
            status_command=("prog", "exact", "a;$(evil)"),
            command_timeout_seconds=9,
        )
        source = build_legacy_source(project, default_timeout=6)
        with mock.patch(
            "byte_bot.adapters.legacy.run_command",
            return_value=mock.Mock(ok=True, text="ok"),
        ) as fake:
            batch = observe_legacy(source, "status", now=T0)
        (_, timeout), _ = fake.call_args
        self.assertEqual(timeout, 9)
        self.assertEqual(batch.argv, ("prog", "exact", "a;$(evil)"))
        self.assertEqual(batch.timeout_seconds, 9)

    def test_runtime_settings_ids_and_disclosure(self) -> None:
        config = Config(
            projects=(
                ProjectConfig("Alpha", "Alpha", status_command=("echo", "ok")),
            ),
            command_timeout_seconds=6,
        )
        settings = build_runtime_settings(config)
        self.assertEqual(len(settings.sources), 1)
        self.assertEqual(settings.sources[0].source_id, "legacy:alpha")
        self.assertEqual(settings.sources[0].project_id, "Alpha")
        self.assertEqual(settings.destination.destination_id, "telegram:default")
        self.assertFalse(
            is_external_opaque_allowed(
                settings.disclosure, settings.sources[0].source_id
            )
        )


class DisclosureTests(unittest.TestCase):
    def test_external_disclosure_deny_by_default(self) -> None:
        cache = CompatibilityCache()
        batch = observe_legacy(
            _source((sys.executable, "-c", "print('secret-opaque')")),
            "status",
            now=T0,
        )
        cache.update(batch, now=1000.0, ttl_seconds=1000.0)
        self.assertEqual(
            cache.get_local("legacy:demo", "status", now=1100.0), "secret-opaque"
        )
        policy = LegacyDisclosurePolicy()
        self.assertFalse(is_external_opaque_allowed(policy, "legacy:demo"))
        self.assertIsNone(
            cache.get_external("legacy:demo", "status", policy, now=1100.0)
        )

    def test_expired_local_entry_reports_unavailable(self) -> None:
        cache = CompatibilityCache()
        batch = observe_legacy(
            _source((sys.executable, "-c", "print('stale')")), "status", now=T0
        )
        cache.update(batch, now=1000.0, ttl_seconds=10.0)
        self.assertEqual(cache.get_local("legacy:demo", "status", now=1005.0), "stale")
        self.assertIsNone(cache.get_local("legacy:demo", "status", now=2000.0))

    def test_compat_entry_bound(self) -> None:
        cache = CompatibilityCache()
        batch = observe_legacy(
            _source((sys.executable, "-c", "print('seed')")), "status", now=T0
        )
        # Directly exercise the truncation path with oversized legacy text.
        large = dataclasses.replace(
            batch, legacy_text="z" * (COMPAT_ENTRY_MAX_BYTES + 5)
        )
        cache.update(large, now=1000.0, ttl_seconds=1000.0)
        stored = cache.get_local("legacy:demo", "status", now=1001.0)
        self.assertIsNotNone(stored)
        self.assertLessEqual(len((stored or "").encode("utf-8")), COMPAT_ENTRY_MAX_BYTES)


if __name__ == "__main__":
    unittest.main()