"""B30 honest usage semantics and local rendering tests."""

from __future__ import annotations

import dataclasses
import unittest
from datetime import UTC, datetime, timedelta

from byte_bot.cli import _render_local_usage, _usage_lines
from byte_bot.mobile import CachedQueryVerb, route_cached_query
from byte_bot.model import (
    Lifecycle,
    Machine,
    ModelError,
    Project,
    Session,
    Snapshot,
    Usage,
    normalize_usage_samples,
    snapshot_from_dict,
    snapshot_to_dict,
)

T0 = datetime(2026, 9, 19, 6, 0, tzinfo=UTC)


def usage(**changes: object) -> Usage:
    base: dict[str, object] = {
        "scope": "session",
        "mode": "cumulative",
        "measured_at": T0,
        "model": "model-a",
        "provider": "provider-a",
    }
    base.update(changes)
    return Usage(**base)  # type: ignore[arg-type]


def snapshot_with_usage(sample: Usage) -> Snapshot:
    return Snapshot(
        machine=Machine(id="machine-1", display_name="Dev"),
        generated_at=T0,
        projects=(Project(id="alpha", label="Alpha"),),
        sessions=(
            Session(
                id="session-alpha",
                adapter_instance_id="fixture:alpha",
                native_id="native-alpha",
                work_id="work-alpha",
                project_id="alpha",
                lifecycle=Lifecycle.RUNNING,
                observed_at=T0,
                usage=sample,
            ),
        ),
    )


class UsageValidationTests(unittest.TestCase):
    def test_null_and_explicit_zero_survive_round_trip(self) -> None:
        sample = usage(
            input_tokens=0,
            output_tokens=None,
            cost_amount=0.0,
            cost_currency="USD",
            cost_kind="reported",
        )
        raw = snapshot_to_dict(snapshot_with_usage(sample))
        encoded = raw["sessions"][0]["usage"]
        self.assertEqual(encoded["input_tokens"], 0)
        self.assertIsNone(encoded["output_tokens"])
        self.assertEqual(encoded["cost_amount"], 0.0)

        revived = snapshot_from_dict(raw)
        restored = revived.sessions[0].usage
        assert restored is not None
        self.assertEqual(restored.input_tokens, 0)
        self.assertIsNone(restored.output_tokens)
        self.assertEqual(restored.cost_amount, 0.0)

    def test_delta_requires_native_request_identity_and_measurement_time(self) -> None:
        with self.assertRaises(ModelError):
            Usage(scope="turn", mode="delta", measured_at=T0)
        with self.assertRaises(ModelError):
            Usage(scope="turn", mode="cumulative")
        sample = Usage(
            scope="turn",
            mode="delta",
            measured_at=T0,
            request_id="request-1",
            input_tokens=3,
        )
        self.assertEqual(sample.request_id, "request-1")

    def test_context_requires_current_pair_and_positive_denominator(self) -> None:
        with self.assertRaises(ModelError):
            usage(context_used_tokens=10)
        with self.assertRaises(ModelError):
            usage(context_used_tokens=10, context_limit_tokens=0)

        over = usage(context_used_tokens=40_000, context_limit_tokens=32_000)
        self.assertEqual(over.context_percent, 125.0)
        rendered = "\n".join(_usage_lines(over))
        self.assertIn("125.0%", rendered)
        self.assertIn("source reports over limit", rendered)

    def test_cost_requires_currency_kind_and_scope(self) -> None:
        with self.assertRaises(ModelError):
            usage(cost_amount=1.25)
        with self.assertRaises(ModelError):
            usage(cost_amount=1.25, cost_currency="USD")
        with self.assertRaises(ModelError):
            usage(cost_amount=1.25, cost_currency="usd", cost_kind="reported")

        sample = usage(
            cost_amount=1.25,
            cost_currency="USD",
            cost_kind="estimated",
        )
        rendered = "\n".join(_usage_lines(sample))
        self.assertIn("USD 1.25", rendered)
        self.assertIn("estimated", rendered)
        self.assertIn("session", rendered)

    def test_reasoning_count_is_allowed_but_reasoning_content_is_not(self) -> None:
        sample = usage(reasoning_tokens=12, reasoning_in_output=True)
        raw = snapshot_to_dict(snapshot_with_usage(sample))
        self.assertEqual(raw["sessions"][0]["usage"]["reasoning_tokens"], 12)
        raw["sessions"][0]["usage"]["reasoning_text"] = "private chain"
        with self.assertRaises(ModelError):
            snapshot_from_dict(raw)


class UsageNormalizationTests(unittest.TestCase):
    def test_exact_duplicate_delta_collapses_but_conflict_fails(self) -> None:
        first = Usage(
            scope="turn",
            mode="delta",
            measured_at=T0,
            request_id="req-1",
            model="model-a",
            provider="provider-a",
            input_tokens=10,
        )
        self.assertEqual(normalize_usage_samples([first, first]), (first,))

        conflicting = dataclasses.replace(first, input_tokens=11)
        with self.assertRaises(ModelError):
            normalize_usage_samples([first, conflicting])

        second = dataclasses.replace(
            first,
            request_id="req-2",
            measured_at=T0 + timedelta(seconds=1),
            input_tokens=7,
        )
        normalized = normalize_usage_samples([first, second])
        self.assertEqual(len(normalized), 2)
        self.assertEqual({item.request_id for item in normalized}, {"req-1", "req-2"})

    def test_newer_cumulative_replaces_old_without_summing_after_compaction(self) -> None:
        before = usage(
            input_tokens=100_000,
            context_used_tokens=30_000,
            context_limit_tokens=32_000,
        )
        after = dataclasses.replace(
            before,
            measured_at=T0 + timedelta(minutes=1),
            input_tokens=110_000,
            context_used_tokens=8_000,
        )
        normalized = normalize_usage_samples([before, after])
        self.assertEqual(normalized, (after,))
        self.assertEqual(normalized[0].input_tokens, 110_000)
        self.assertEqual(normalized[0].context_used_tokens, 8_000)

    def test_model_change_stays_separate(self) -> None:
        model_a = usage(input_tokens=100)
        model_b = dataclasses.replace(
            model_a,
            model="model-b",
            measured_at=T0 + timedelta(seconds=1),
            input_tokens=20,
        )
        normalized = normalize_usage_samples([model_a, model_b])
        self.assertEqual(len(normalized), 2)
        self.assertEqual({item.model for item in normalized}, {"model-a", "model-b"})


class UsageRenderingTests(unittest.TestCase):
    def test_overlap_metadata_is_shown_without_inferred_sum(self) -> None:
        sample = usage(
            input_tokens=100,
            output_tokens=50,
            cache_read_tokens=40,
            reasoning_tokens=20,
            cache_in_input=True,
            reasoning_in_output=None,
        )
        lines = _usage_lines(sample)
        rendered = "\n".join(lines)
        self.assertIn("100 input / 50 output", rendered)
        self.assertIn("40 read · included in input", rendered)
        self.assertIn("20 · output overlap unknown", rendered)
        self.assertNotIn("Total:", rendered)
        self.assertNotIn("210", rendered)

    def test_local_terminal_renders_usage_but_cached_transport_view_does_not(self) -> None:
        sample = usage(
            input_tokens=126_000,
            output_tokens=18_000,
            total_tokens=144_000,
        )
        snap = snapshot_with_usage(sample)
        local = _render_local_usage(snap, "alpha")
        self.assertIn("Local usage evidence", local)
        self.assertIn("126,000 input", local)
        self.assertIn("144,000 · source-reported", local)
        self.assertIn("Context: unavailable", local)
        self.assertIn("Cost: unavailable", local)

        remote = route_cached_query(
            snap,
            verb=CachedQueryVerb.AGENTS,
            configured_project_ids=("alpha",),
            project_id="alpha",
            now=T0,
        ).text
        self.assertNotIn("Tokens:", remote)
        self.assertNotIn("126,000", remote)


if __name__ == "__main__":
    unittest.main()
