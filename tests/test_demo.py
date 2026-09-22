from __future__ import annotations

import contextlib
import io
import json
import unittest
from unittest.mock import patch

import byte_bot.cli as cli
from byte_bot.demo import dashboard_demo_scenario, demo_scenarios
from byte_bot.model import (
    CheckResult,
    Freshness,
    Lifecycle,
    SourceStatus,
    snapshot_from_dict,
    snapshot_to_dict,
)

EXPECTED_IDS = (
    "healthy",
    "running",
    "ready",
    "blocked",
    "completed",
    "stale",
    "unknown",
)


class DemoTests(unittest.TestCase):
    def test_storyboard_covers_approved_states(self) -> None:
        scenarios = {item.scenario_id: item for item in demo_scenarios()}
        self.assertEqual(tuple(scenarios), EXPECTED_IDS)

        self.assertEqual(scenarios["running"].snapshot.sessions[0].lifecycle, Lifecycle.RUNNING)
        self.assertEqual(scenarios["ready"].snapshot.sessions[0].lifecycle, Lifecycle.READY)
        self.assertEqual(scenarios["blocked"].snapshot.sessions[0].lifecycle, Lifecycle.BLOCKED)
        self.assertEqual(scenarios["completed"].snapshot.sessions[0].lifecycle, Lifecycle.DONE)
        self.assertEqual(scenarios["stale"].snapshot.sessions[0].freshness, Freshness.STALE)
        self.assertEqual(
            scenarios["stale"].snapshot.source_health[0].status,
            SourceStatus.DEGRADED,
        )
        self.assertEqual(
            scenarios["unknown"].snapshot.sessions[0].lifecycle,
            Lifecycle.UNKNOWN,
        )
        self.assertEqual(
            scenarios["unknown"].snapshot.source_health[0].status,
            SourceStatus.UNKNOWN,
        )
        self.assertEqual(
            scenarios["blocked"].snapshot.checks[0].result,
            CheckResult.FAIL,
        )

    def test_dashboard_demo_is_rich_but_still_synthetic(self) -> None:
        scenario = dashboard_demo_scenario()
        snapshot = scenario.snapshot

        self.assertEqual(scenario.scenario_id, "dashboard")
        self.assertEqual(len(snapshot.projects), 2)
        self.assertEqual(len(snapshot.sessions), 3)
        self.assertEqual(len(snapshot.checks), 3)
        self.assertEqual(len(snapshot.source_health), 2)
        self.assertTrue(any(item.lifecycle is Lifecycle.READY for item in snapshot.sessions))
        self.assertTrue(any(item.usage is not None for item in snapshot.sessions))
        activity = [item for item in snapshot.events if item.kind == "session.activity"]
        self.assertEqual(len(activity), 1)
        self.assertEqual(activity[0].payload["kind"], "tool")
        self.assertEqual(snapshot_from_dict(snapshot_to_dict(snapshot)), snapshot)

    def test_every_demo_snapshot_round_trips_through_public_model(self) -> None:
        for scenario in demo_scenarios():
            with self.subTest(scenario=scenario.scenario_id):
                payload = snapshot_to_dict(scenario.snapshot)
                self.assertEqual(snapshot_from_dict(payload), scenario.snapshot)

    def test_demo_cli_uses_no_real_cached_snapshot(self) -> None:
        stdout = io.StringIO()
        with (
            patch.object(
                cli,
                "_load_local_snapshot",
                side_effect=AssertionError("real state must not be read"),
            ),
            contextlib.redirect_stdout(stdout),
        ):
            code = cli.main(["demo", "--scenario", "running"])

        self.assertEqual(code, 0)
        text = stdout.getvalue()
        self.assertIn("synthetic demo", text.lower())
        self.assertIn("Synthetic data only", text)
        self.assertIn("Project Atlas", text)
        self.assertIn("RUNNING", text)
        self.assertNotIn("/home/", text)

    def test_demo_json_is_deterministic_and_labeled_synthetic(self) -> None:
        outputs: list[str] = []
        for _ in range(2):
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                self.assertEqual(cli.main(["demo", "--json"]), 0)
            outputs.append(stdout.getvalue())

        self.assertEqual(outputs[0], outputs[1])
        payload = json.loads(outputs[0])
        self.assertIs(payload["synthetic"], True)
        self.assertEqual(
            [item["id"] for item in payload["scenarios"]],
            list(EXPECTED_IDS),
        )
        self.assertNotIn("/home/", outputs[0])
        self.assertNotIn("telegram.token", outputs[0])


if __name__ == "__main__":
    unittest.main()
