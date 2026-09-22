from __future__ import annotations

import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from byte_bot.demo import select_demo_scenarios
from byte_bot.model import Event, Freshness, SessionRole, Usage
from byte_bot.presentation import ByteMood, build_byte_state, build_dashboard_model


class PresentationTests(unittest.TestCase):
    def test_demo_storyboard_maps_to_deterministic_byte_moods(self) -> None:
        expected = {
            "healthy": ByteMood.RESTING,
            "running": ByteMood.WORKING,
            "ready": ByteMood.NEEDS_YOU,
            "blocked": ByteMood.ALERT,
            "completed": ByteMood.COMPLETE,
            "stale": ByteMood.STALE,
            "unknown": ByteMood.UNKNOWN,
        }
        for scenario_id, mood in expected.items():
            with self.subTest(scenario=scenario_id):
                scenario = select_demo_scenarios(scenario_id)[0]
                self.assertEqual(build_byte_state(scenario.snapshot).mood, mood)

    def test_stale_running_never_makes_byte_working(self) -> None:
        scenario = select_demo_scenarios("stale")[0]
        byte = build_byte_state(scenario.snapshot)
        self.assertEqual(byte.mood, ByteMood.STALE)
        self.assertIn("STALE", byte.line)

    def test_running_demo_projects_to_dashboard_model(self) -> None:
        scenario = select_demo_scenarios("running")[0]
        model = build_dashboard_model(
            scenario.snapshot,
            now=scenario.viewed_at,
        )

        self.assertTrue(model.available)
        self.assertEqual(model.machine_name, "Demo workstation")
        self.assertEqual(model.age_seconds, 2)
        self.assertEqual(model.project_count, 1)
        project = model.projects[0]
        self.assertEqual(project.label, "Project Atlas")
        self.assertEqual(project.lifecycle_counts, (("RUNNING", 1),))
        self.assertEqual(project.check_counts, (("PENDING", 1),))
        self.assertEqual(project.unresolved_blockers, 0)
        self.assertEqual(model.source_health_counts, (("OK", 1),))
        self.assertEqual(project.source_health_counts, (("OK", 1),))
        self.assertEqual(project.agents[0].label, "Worker Cedar")
        self.assertEqual(project.agents[0].state, "RUNNING · FRESH")
        self.assertEqual(project.agents[0].model, "example-code-model")
        self.assertIsNone(project.agents[0].usage)
        self.assertEqual(project.worktrees[0].label, "atlas")
        self.assertEqual(project.worktrees[0].branch, "feat/byte-dashboard")
        self.assertEqual(project.worktrees[0].commit, "01234567")
        self.assertEqual(project.checks[0].result, "PENDING")
        self.assertEqual(project.recent_activity[0].kind, "worker started")

    def test_unnamed_opencode_session_gets_neutral_label(self) -> None:
        scenario = select_demo_scenarios("running")[0]
        session = scenario.snapshot.sessions[0]
        opencode = replace(
            session,
            adapter_instance_id="opencode-http:demo-opencode",
            native_id="ses_alpha",
            title=None,
            role=SessionRole.UNKNOWN,
        )
        snapshot = replace(scenario.snapshot, sessions=(opencode,))

        model = build_dashboard_model(snapshot, now=scenario.viewed_at)

        self.assertEqual(model.projects[0].agents[0].label, "OpenCode session")

    def test_multiple_unnamed_opencode_sessions_are_stably_disambiguated(self) -> None:
        scenario = select_demo_scenarios("running")[0]
        session = scenario.snapshot.sessions[0]
        first = replace(
            session,
            id="opencode-http:demo-opencode/ses_alpha",
            adapter_instance_id="opencode-http:demo-opencode",
            native_id="ses_alpha",
            title=None,
            role=SessionRole.UNKNOWN,
        )
        second = replace(
            session,
            id="opencode-http:demo-opencode/ses_beta",
            adapter_instance_id="opencode-http:demo-opencode",
            native_id="ses_beta",
            title=None,
            role=SessionRole.UNKNOWN,
        )
        snapshot = replace(scenario.snapshot, sessions=(first, second))

        model = build_dashboard_model(snapshot, now=scenario.viewed_at)
        labels = {item.label for item in model.projects[0].agents}

        self.assertEqual(len(labels), 2)
        self.assertTrue(all(label.startswith("OpenCode session · ") for label in labels))
        self.assertTrue(all(len(label) <= 48 for label in labels))

    def test_generic_unknown_session_label_is_unchanged(self) -> None:
        scenario = select_demo_scenarios("running")[0]
        session = scenario.snapshot.sessions[0]
        generic = replace(
            session,
            adapter_instance_id="structured-file:demo",
            native_id="generic-session",
            title=None,
            role=SessionRole.UNKNOWN,
        )
        snapshot = replace(scenario.snapshot, sessions=(generic,))

        model = build_dashboard_model(snapshot, now=scenario.viewed_at)

        self.assertEqual(model.projects[0].agents[0].label, "Unknown")

    def test_current_typed_activity_is_bounded_and_freshness_aware(self) -> None:
        scenario = select_demo_scenarios("running")[0]
        session = scenario.snapshot.sessions[0]
        event = Event(
            id="activity-1",
            source_id="demo-opencode",
            kind="session.activity",
            observed_at=scenario.viewed_at - timedelta(seconds=8),
            occurred_at=scenario.viewed_at - timedelta(seconds=8),
            entity_id=session.id,
            payload={"kind": "tool", "label": "read", "state": "RUNNING"},
        )
        snapshot = replace(scenario.snapshot, events=(*scenario.snapshot.events, event))
        model = build_dashboard_model(snapshot, now=scenario.viewed_at)

        activity = model.projects[0].agents[0].activity
        self.assertIsNotNone(activity)
        assert activity is not None
        self.assertEqual(activity.kind, "tool")
        self.assertEqual(activity.label, "read")
        self.assertEqual(activity.state, "RUNNING")
        self.assertEqual(activity.freshness.value, "FRESH")

        stale_model = build_dashboard_model(
            snapshot,
            now=scenario.viewed_at + timedelta(minutes=3),
        )
        stale = stale_model.projects[0].agents[0].activity
        self.assertIsNotNone(stale)
        assert stale is not None
        self.assertEqual(stale.freshness.value, "STALE")

    def test_invalid_activity_payload_is_not_rendered(self) -> None:
        scenario = select_demo_scenarios("running")[0]
        session = scenario.snapshot.sessions[0]
        event = Event(
            id="activity-bad",
            source_id="demo-opencode",
            kind="session.activity",
            observed_at=datetime(2026, 1, 1, tzinfo=UTC),
            entity_id=session.id,
            payload={"kind": "tool", "label": "read /private/file", "state": "RUNNING"},
        )
        snapshot = replace(scenario.snapshot, events=(*scenario.snapshot.events, event))
        model = build_dashboard_model(snapshot, now=scenario.viewed_at)
        self.assertIsNone(model.projects[0].agents[0].activity)

    def test_usage_is_shown_only_when_source_provides_it(self) -> None:
        scenario = select_demo_scenarios("running")[0]
        session = scenario.snapshot.sessions[0]
        usage = Usage(
            scope="session",
            mode="cumulative",
            measured_at=session.observed_at,
            total_tokens=1234,
            context_used_tokens=2048,
            context_limit_tokens=4096,
        )
        snapshot = replace(
            scenario.snapshot,
            sessions=(replace(session, usage=usage),),
        )
        model = build_dashboard_model(snapshot, now=scenario.viewed_at)

        self.assertEqual(
            model.projects[0].agents[0].usage,
            "1,234 tokens · context 50.0%",
        )

    def test_typed_activity_appears_on_agent_and_recent_event(self) -> None:
        scenario = select_demo_scenarios("running")[0]
        session = scenario.snapshot.sessions[0]
        activity = Event(
            id="demo-activity",
            source_id="demo-opencode",
            kind="session.activity",
            entity_id=session.id,
            observed_at=scenario.viewed_at - timedelta(seconds=4),
            occurred_at=scenario.viewed_at - timedelta(seconds=4),
            payload={"kind": "tool", "label": "read", "state": "RUNNING"},
        )
        snapshot = replace(
            scenario.snapshot,
            events=(activity, *scenario.snapshot.events),
        )

        project = build_dashboard_model(snapshot, now=scenario.viewed_at).projects[0]
        summary = project.agents[0].activity
        self.assertIsNotNone(summary)
        assert summary is not None
        self.assertEqual(summary.kind, "tool")
        self.assertEqual(summary.label, "read")
        self.assertEqual(summary.state, "RUNNING")
        self.assertEqual(summary.age_seconds, 4)
        self.assertEqual(summary.freshness, Freshness.FRESH)
        self.assertTrue(
            any(item.kind == "tool: read · RUNNING" for item in project.recent_activity)
        )

    def test_future_activity_is_unknown_not_fresh(self) -> None:
        scenario = select_demo_scenarios("running")[0]
        session = scenario.snapshot.sessions[0]
        future = Event(
            id="future-activity",
            source_id="demo-opencode",
            kind="session.activity",
            entity_id=session.id,
            observed_at=scenario.viewed_at + timedelta(minutes=5),
            occurred_at=scenario.viewed_at + timedelta(minutes=5),
            payload={"kind": "tool", "label": "read", "state": "RUNNING"},
        )
        snapshot = replace(scenario.snapshot, events=(future, *scenario.snapshot.events))
        project = build_dashboard_model(snapshot, now=scenario.viewed_at).projects[0]
        summary = project.agents[0].activity
        self.assertIsNotNone(summary)
        assert summary is not None
        self.assertEqual(summary.freshness, Freshness.UNKNOWN)
        self.assertEqual(summary.age_seconds, 0)
        self.assertTrue(
            any(item.kind == "tool: read · UNKNOWN" for item in project.recent_activity)
        )

    def test_old_activity_is_marked_stale_and_invalid_payload_is_ignored(self) -> None:
        scenario = select_demo_scenarios("running")[0]
        session = scenario.snapshot.sessions[0]
        invalid = Event(
            id="bad-newer-activity",
            source_id="demo-opencode",
            kind="session.activity",
            entity_id=session.id,
            observed_at=scenario.viewed_at - timedelta(seconds=1),
            payload={"kind": "tool", "label": "read\nsecret", "state": "RUNNING"},
        )
        old = Event(
            id="old-safe-activity",
            source_id="demo-opencode",
            kind="session.activity",
            entity_id=session.id,
            observed_at=scenario.viewed_at - timedelta(seconds=180),
            payload={"kind": "tool", "label": "read", "state": "RUNNING"},
        )
        snapshot = replace(
            scenario.snapshot,
            events=(invalid, old, *scenario.snapshot.events),
        )

        summary = (
            build_dashboard_model(snapshot, now=scenario.viewed_at)
            .projects[0]
            .agents[0]
            .activity
        )
        self.assertIsNotNone(summary)
        assert summary is not None
        self.assertEqual(summary.label, "read")
        self.assertEqual(summary.freshness, Freshness.STALE)

    def test_blocked_demo_keeps_blocker_and_failed_check(self) -> None:
        scenario = select_demo_scenarios("blocked")[0]
        model = build_dashboard_model(
            scenario.snapshot,
            now=scenario.viewed_at,
        )
        project = model.projects[0]

        self.assertEqual(project.lifecycle_counts, (("BLOCKED", 1),))
        self.assertEqual(project.check_counts, (("FAIL", 1),))
        self.assertEqual(project.unresolved_blockers, 1)
        self.assertEqual(project.attention[0].level, "alert")
        self.assertIn("Waiting for local review", project.attention[0].text)

    def test_stale_demo_preserves_stale_count(self) -> None:
        scenario = select_demo_scenarios("stale")[0]
        model = build_dashboard_model(
            scenario.snapshot,
            now=scenario.viewed_at,
        )

        self.assertEqual(model.projects[0].stale_sessions, 1)
        self.assertEqual(model.projects[0].agents[0].state, "STALE · last RUNNING")
        self.assertEqual(model.source_health_counts, (("DEGRADED", 1),))
        self.assertEqual(model.projects[0].attention[0].level, "warn")

    def test_missing_snapshot_is_explicitly_unavailable(self) -> None:
        model = build_dashboard_model(None)
        self.assertFalse(model.available)
        self.assertEqual(model.projects, ())
        self.assertIsNone(model.generated_at)

    def test_naive_now_is_rejected(self) -> None:
        scenario = select_demo_scenarios("healthy")[0]
        with self.assertRaisesRegex(ValueError, "timezone-aware"):
            build_dashboard_model(
                scenario.snapshot,
                now=datetime(2026, 1, 1, 12, 0),
            )


if __name__ == "__main__":
    unittest.main()
