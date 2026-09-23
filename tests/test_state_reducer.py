"""B16 semantic reducer and notification policy contract tests."""

from __future__ import annotations

import unittest
from datetime import UTC, datetime, timedelta

from byte_bot.model import (
    Blocker,
    Check,
    CheckResult,
    CheckScope,
    Evidence,
    Freshness,
    Lifecycle,
    Session,
    SourceHealth,
    SourceStatus,
)
from byte_bot.notifications import (
    NotificationCategory,
    notification_eligibility,
    should_notify,
)
from byte_bot.state import (
    ReducerState,
    SourceObservation,
    Transition,
    TransitionKind,
    derive_freshness,
    reduce_observation,
)

SOURCE = "journal:demo"
ADAPTER = "journal:journal:demo"
PROJECT = "demo"
T0 = datetime(2026, 9, 18, 12, 0, 0, tzinfo=UTC)


def at(seconds: int) -> datetime:
    return T0 + timedelta(seconds=seconds)


def session(
    lifecycle: Lifecycle,
    seconds: int,
    *,
    entity_id: str = "session-1",
    native_id: str = "native-1",
    work_id: str = "work-1",
    replaces: str | None = None,
    freshness: Freshness = Freshness.FRESH,
) -> Session:
    moment = at(seconds)
    return Session(
        id=entity_id,
        adapter_instance_id=ADAPTER,
        native_id=native_id,
        work_id=work_id,
        project_id=PROJECT,
        replaces_session_id=replaces,
        lifecycle=lifecycle,
        observed_at=moment,
        freshness=freshness,
        evidence=(
            Evidence(
                source_kind="structured-journal",
                source_id=SOURCE,
                field_version="1",
                observed_at=moment,
            ),
        ),
    )


def blocker(*, resolved: bool, seconds: int, entity_id: str = "blocker-1") -> Blocker:
    moment = at(seconds)
    return Blocker(
        id=entity_id,
        reason="review",
        summary="sanitized summary that reducer must not persist",
        observed_at=moment,
        session_id="session-1",
        project_id=PROJECT,
        resolved_at=moment if resolved else None,
    )


def check(
    result: CheckResult,
    seconds: int,
    *,
    entity_id: str = "check-1",
) -> Check:
    moment = at(seconds)
    return Check(
        id=entity_id,
        name="unit tests",
        observed_at=moment,
        scope=CheckScope.SESSION,
        session_id="session-1",
        project_id=PROJECT,
        result=result,
        evidence=(
            Evidence(
                source_kind="structured-journal",
                source_id=SOURCE,
                field_version="1",
                observed_at=moment,
            ),
        ),
    )


def health(status: SourceStatus, seconds: int) -> SourceHealth:
    return SourceHealth(source_id=SOURCE, status=status, observed_at=at(seconds))


def reduce(
    state: ReducerState,
    *,
    sessions: tuple[Session, ...] = (),
    blockers: tuple[Blocker, ...] = (),
    checks: tuple[Check, ...] = (),
    source_health: SourceHealth | None = None,
    complete: bool | None = None,
    rebaseline: bool = False,
):
    return reduce_observation(
        state,
        SourceObservation(
            source_id=SOURCE,
            sessions=sessions,
            blockers=blockers,
            checks=checks,
            health=source_health,
            complete=complete,
            rebaseline=rebaseline,
        ),
    )


class ReducerSequenceTests(unittest.TestCase):
    def test_first_observation_baselines_without_historical_alerts(self) -> None:
        result = reduce(
            ReducerState(),
            sessions=(session(Lifecycle.RUNNING, 0),),
            blockers=(blocker(resolved=False, seconds=0),),
            checks=(check(CheckResult.PASS, 0),),
            source_health=health(SourceStatus.OK, 0),
        )
        self.assertEqual(result.transitions, ())
        self.assertEqual(result.state.sequence, 0)
        self.assertEqual(ReducerState.from_dict(result.state.to_dict()), result.state)
        self.assertNotIn("sanitized summary", str(result.state.to_dict()))

    def test_blocker_transition_correlates_to_session_without_summary(self) -> None:
        state = reduce(
            ReducerState(),
            sessions=(session(Lifecycle.RUNNING, 0),),
            blockers=(),
        ).state
        result = reduce(
            state,
            sessions=(session(Lifecycle.BLOCKED, 1),),
            blockers=(blocker(resolved=False, seconds=1),),
        )
        opened = next(
            item
            for item in result.transitions
            if item.kind is TransitionKind.BLOCKER_OPENED
        )
        self.assertEqual(opened.related_entity_id, "session-1")
        self.assertNotIn("sanitized summary", str(opened))

    def test_ordered_lifecycle_sequence_keeps_freshness_independent(self) -> None:
        state = reduce(
            ReducerState(),
            sessions=(session(Lifecycle.UNKNOWN, 0),),
        ).state
        sequence = (
            Lifecycle.RUNNING,
            Lifecycle.IDLE,
            Lifecycle.QUEUED,
            Lifecycle.READY,
            Lifecycle.BLOCKED,
            Lifecycle.DONE,
        )
        transitions = []
        for index, lifecycle in enumerate(sequence, start=1):
            result = reduce(
                state,
                sessions=(
                    session(
                        lifecycle,
                        index,
                        freshness=Freshness.STALE if index % 2 else Freshness.FRESH,
                    ),
                ),
            )
            self.assertEqual(len(result.transitions), 1)
            transitions.extend(result.transitions)
            state = result.state

        self.assertEqual(
            [item.after for item in transitions],
            [item.value for item in sequence],
        )
        self.assertEqual(
            {item.kind for item in transitions},
            {TransitionKind.LIFECYCLE_CHANGED},
        )
        self.assertEqual([item.sequence for item in transitions], list(range(1, 7)))

    def test_terminal_work_cannot_reopen_without_new_work_identity(self) -> None:
        state = reduce(
            ReducerState(),
            sessions=(session(Lifecycle.DONE, 0),),
        ).state
        reopened = reduce(
            state,
            sessions=(session(Lifecycle.RUNNING, 1),),
        )
        self.assertEqual(reopened.transitions, ())
        self.assertEqual(reopened.state.sessions[0].lifecycle, Lifecycle.DONE)
        self.assertIn(
            "terminal_lifecycle_conflict",
            {warning.code for warning in reopened.warnings},
        )

        new_work = reduce(
            reopened.state,
            sessions=(
                session(
                    Lifecycle.RUNNING,
                    2,
                    entity_id="session-2",
                    native_id="native-1",
                    work_id="work-2",
                ),
            ),
        )
        self.assertEqual(
            [item.kind for item in new_work.transitions],
            [TransitionKind.WORKER_STARTED],
        )

    def test_explicit_replacement_is_required_for_handoff(self) -> None:
        state = reduce(
            ReducerState(),
            sessions=(session(Lifecycle.RUNNING, 0),),
        ).state
        unrelated = reduce(
            state,
            sessions=(
                session(
                    Lifecycle.RUNNING,
                    1,
                    entity_id="session-2",
                    native_id="native-2",
                    work_id="work-2",
                ),
            ),
        )
        self.assertEqual(unrelated.transitions[0].kind, TransitionKind.WORKER_STARTED)

        replaced = reduce(
            unrelated.state,
            sessions=(
                session(
                    Lifecycle.RUNNING,
                    2,
                    entity_id="session-3",
                    native_id="native-3",
                    work_id="work-3",
                    replaces="session-1",
                ),
            ),
        )
        self.assertEqual(replaced.transitions[0].kind, TransitionKind.WORKER_REPLACED)
        self.assertEqual(replaced.transitions[0].related_entity_id, "session-1")
        old = {item.id: item for item in replaced.state.sessions}["session-1"]
        self.assertEqual(old.lifecycle, Lifecycle.SUPERSEDED)

    def test_repeated_blocker_cycle_gets_new_sequence_but_duplicates_do_not(self) -> None:
        state = reduce(
            ReducerState(),
            blockers=(blocker(resolved=False, seconds=0),),
        ).state

        resolved = reduce(
            state,
            blockers=(blocker(resolved=True, seconds=1),),
        )
        duplicate = reduce(
            resolved.state,
            blockers=(blocker(resolved=True, seconds=2),),
        )
        reopened = reduce(
            duplicate.state,
            blockers=(blocker(resolved=False, seconds=3),),
        )
        repeated_duplicate = reduce(
            reopened.state,
            blockers=(blocker(resolved=False, seconds=4),),
        )
        resolved_again = reduce(
            repeated_duplicate.state,
            blockers=(blocker(resolved=True, seconds=5),),
        )

        emitted = (
            resolved.transitions
            + duplicate.transitions
            + reopened.transitions
            + repeated_duplicate.transitions
            + resolved_again.transitions
        )
        self.assertEqual(
            [item.kind for item in emitted],
            [
                TransitionKind.BLOCKER_RESOLVED,
                TransitionKind.BLOCKER_OPENED,
                TransitionKind.BLOCKER_RESOLVED,
            ],
        )
        self.assertEqual([item.sequence for item in emitted], [1, 2, 3])
        self.assertEqual(len({item.replay_key for item in emitted}), 3)

    def test_out_of_order_and_equal_time_conflicts_do_not_change_state(self) -> None:
        state = reduce(
            ReducerState(),
            sessions=(session(Lifecycle.RUNNING, 5),),
        ).state
        old = reduce(
            state,
            sessions=(session(Lifecycle.DONE, 4),),
        )
        self.assertEqual(old.transitions, ())
        self.assertEqual(old.state.sessions[0].lifecycle, Lifecycle.RUNNING)
        self.assertIn("out_of_order_evidence", {w.code for w in old.warnings})

        conflict = reduce(
            old.state,
            sessions=(session(Lifecycle.DONE, 5),),
        )
        self.assertEqual(conflict.transitions, ())
        self.assertEqual(conflict.state.sessions[0].lifecycle, Lifecycle.RUNNING)
        self.assertIn("conflicting_evidence", {w.code for w in conflict.warnings})

    def test_unknown_later_evidence_cannot_replace_known_success_state(self) -> None:
        state = reduce(
            ReducerState(),
            sessions=(session(Lifecycle.READY, 0),),
            checks=(check(CheckResult.PASS, 0),),
        ).state
        result = reduce(
            state,
            sessions=(session(Lifecycle.UNKNOWN, 1),),
            checks=(check(CheckResult.UNKNOWN, 1),),
        )
        self.assertEqual(result.transitions, ())
        self.assertEqual(result.state.sessions[0].lifecycle, Lifecycle.READY)
        self.assertEqual(result.state.checks[0].result, CheckResult.PASS)
        self.assertEqual(
            {warning.code for warning in result.warnings},
            {"unknown_lifecycle_ignored", "unknown_check_result_ignored"},
        )

    def test_partial_enumeration_and_recovery_do_not_replay_history(self) -> None:
        first_partial = reduce(
            ReducerState(),
            sessions=(session(Lifecycle.RUNNING, 0),),
            complete=False,
        )
        self.assertEqual(first_partial.transitions, ())

        second_partial = reduce(
            first_partial.state,
            sessions=(
                session(
                    Lifecycle.RUNNING,
                    1,
                    entity_id="session-2",
                    native_id="native-2",
                    work_id="work-2",
                ),
            ),
            complete=False,
        )
        self.assertEqual(second_partial.transitions, ())

        recovered = reduce(
            second_partial.state,
            sessions=(
                session(Lifecycle.RUNNING, 2),
                session(
                    Lifecycle.RUNNING,
                    2,
                    entity_id="session-2",
                    native_id="native-2",
                    work_id="work-2",
                ),
            ),
            complete=True,
            source_health=health(SourceStatus.OK, 2),
        )
        self.assertEqual(recovered.transitions, ())
        self.assertTrue(recovered.state.sources[0].complete_baseline)

        new_after_baseline = reduce(
            recovered.state,
            sessions=(
                session(
                    Lifecycle.RUNNING,
                    3,
                    entity_id="session-3",
                    native_id="native-3",
                    work_id="work-3",
                ),
            ),
            complete=True,
        )
        self.assertEqual(
            [item.kind for item in new_after_baseline.transitions],
            [TransitionKind.WORKER_STARTED],
        )
        self.assertEqual(len(new_after_baseline.state.sessions), 3)

    def test_explicit_rebaseline_updates_state_without_transition_replay(self) -> None:
        state = reduce(
            ReducerState(),
            sessions=(session(Lifecycle.RUNNING, 0),),
        ).state
        reset = reduce(
            state,
            sessions=(session(Lifecycle.READY, 10),),
            rebaseline=True,
        )
        self.assertEqual(reset.transitions, ())
        self.assertEqual(reset.state.sessions[0].lifecycle, Lifecycle.READY)

        next_change = reduce(
            reset.state,
            sessions=(session(Lifecycle.DONE, 11),),
        )
        self.assertEqual(
            [item.kind for item in next_change.transitions],
            [TransitionKind.LIFECYCLE_CHANGED],
        )

    def test_source_recovery_is_visible_but_does_not_replay_entities(self) -> None:
        state = reduce(
            ReducerState(),
            sessions=(session(Lifecycle.RUNNING, 0),),
            source_health=health(SourceStatus.ERROR, 0),
        ).state
        recovery = reduce(
            state,
            sessions=(session(Lifecycle.RUNNING, 1),),
            source_health=health(SourceStatus.OK, 1),
        )
        self.assertEqual(
            [item.kind for item in recovery.transitions],
            [TransitionKind.SOURCE_HEALTH],
        )
        self.assertFalse(should_notify(recovery.transitions[0]))

    def test_rebaseline_new_generation_requires_fresh_complete_baseline(self) -> None:
        state = reduce(
            ReducerState(),
            sessions=(session(Lifecycle.RUNNING, 0),),
            complete=True,
        ).state
        reset = reduce(
            state,
            sessions=(session(Lifecycle.RUNNING, 10),),
            complete=False,
            rebaseline=True,
        )
        self.assertFalse(reset.state.sources[0].complete_baseline)
        self.assertEqual(reset.transitions, ())

        recovered = reduce(
            reset.state,
            sessions=(
                session(Lifecycle.RUNNING, 11),
                session(
                    Lifecycle.RUNNING,
                    11,
                    entity_id="session-2",
                    native_id="native-2",
                    work_id="work-2",
                ),
            ),
            complete=True,
        )
        self.assertEqual(recovered.transitions, ())
        self.assertTrue(recovered.state.sources[0].complete_baseline)

    def test_equal_timestamp_cannot_introduce_replacement_relation(self) -> None:
        state = reduce(
            ReducerState(),
            sessions=(
                session(Lifecycle.RUNNING, 0),
                session(
                    Lifecycle.RUNNING,
                    0,
                    entity_id="session-2",
                    native_id="native-2",
                    work_id="work-2",
                ),
            ),
        ).state
        conflict = reduce(
            state,
            sessions=(
                session(
                    Lifecycle.RUNNING,
                    0,
                    entity_id="session-2",
                    native_id="native-2",
                    work_id="work-2",
                    replaces="session-1",
                ),
            ),
        )
        self.assertEqual(conflict.transitions, ())
        states = {item.id: item for item in conflict.state.sessions}
        self.assertIsNone(states["session-2"].replaces_session_id)
        self.assertEqual(states["session-1"].lifecycle, Lifecycle.RUNNING)
        self.assertIn("conflicting_evidence", {w.code for w in conflict.warnings})

    def test_failed_and_explicit_superseded_are_terminal_states(self) -> None:
        for target in (Lifecycle.FAILED, Lifecycle.SUPERSEDED):
            with self.subTest(target=target):
                state = reduce(
                    ReducerState(),
                    sessions=(session(Lifecycle.RUNNING, 0),),
                ).state
                changed = reduce(
                    state,
                    sessions=(session(target, 1),),
                )
                self.assertEqual(changed.transitions[0].after, target.value)
                reopened = reduce(
                    changed.state,
                    sessions=(session(Lifecycle.RUNNING, 2),),
                )
                self.assertEqual(reopened.transitions, ())
                self.assertEqual(reopened.state.sessions[0].lifecycle, target)


class FreshnessTests(unittest.TestCase):
    def test_freshness_uses_success_age_not_worker_activity(self) -> None:
        self.assertEqual(
            derive_freshness(None, at(0), interval_seconds=10),
            Freshness.UNKNOWN,
        )
        self.assertEqual(
            derive_freshness(at(0), at(10), interval_seconds=10),
            Freshness.FRESH,
        )
        self.assertEqual(
            derive_freshness(at(0), at(11), interval_seconds=10),
            Freshness.RECENT,
        )
        self.assertEqual(
            derive_freshness(at(0), at(31), interval_seconds=10),
            Freshness.STALE,
        )
        self.assertEqual(
            derive_freshness(
                at(0),
                at(12),
                interval_seconds=30,
                expires_at=at(11),
            ),
            Freshness.STALE,
        )

    def test_bad_freshness_timing_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            derive_freshness(at(0), at(1), interval_seconds=0)
        with self.assertRaises(ValueError):
            derive_freshness(
                at(0),
                at(1),
                interval_seconds=10,
                ttl_seconds=5,
            )

    def test_freshness_only_change_is_not_a_lifecycle_transition(self) -> None:
        state = reduce(
            ReducerState(),
            sessions=(
                session(
                    Lifecycle.RUNNING,
                    0,
                    freshness=Freshness.FRESH,
                ),
            ),
        ).state
        stale = reduce(
            state,
            sessions=(
                session(
                    Lifecycle.RUNNING,
                    1,
                    freshness=Freshness.STALE,
                ),
            ),
        )
        self.assertEqual(stale.transitions, ())
        self.assertEqual(stale.state.sessions[0].lifecycle, Lifecycle.RUNNING)


class NotificationPolicyTests(unittest.TestCase):
    def transition(
        self,
        kind: TransitionKind,
        *,
        after: str | None = None,
    ) -> Transition:
        return Transition(
            sequence=1,
            kind=kind,
            entity_id="entity",
            project_id=PROJECT,
            source_id=SOURCE,
            after=after,
        )

    def test_ready_with_pending_check_remains_two_independent_semantics(self) -> None:
        state = reduce(
            ReducerState(),
            sessions=(session(Lifecycle.RUNNING, 0),),
            checks=(check(CheckResult.PASS, 0),),
        ).state
        result = reduce(
            state,
            sessions=(session(Lifecycle.READY, 1),),
            checks=(check(CheckResult.PENDING, 1),),
        )
        self.assertEqual(
            [item.kind for item in result.transitions],
            [
                TransitionKind.LIFECYCLE_CHANGED,
                TransitionKind.VERIFICATION_CHANGED,
            ],
        )
        decisions = [notification_eligibility(item) for item in result.transitions]
        self.assertTrue(decisions[0].eligible)
        self.assertFalse(decisions[1].eligible)
        self.assertEqual(result.state.sessions[0].lifecycle, Lifecycle.READY)
        self.assertEqual(result.state.checks[0].result, CheckResult.PENDING)

    def test_notification_policy_matches_documented_semantic_categories(self) -> None:
        for lifecycle in (
            Lifecycle.BLOCKED,
            Lifecycle.FAILED,
            Lifecycle.READY,
            Lifecycle.DONE,
        ):
            decision = notification_eligibility(
                self.transition(
                    TransitionKind.LIFECYCLE_CHANGED,
                    after=lifecycle.value,
                )
            )
            self.assertEqual(
                decision,
                decision.__class__(
                    True,
                    NotificationCategory.LIFECYCLE,
                    False,
                ),
            )

        for lifecycle in (
            Lifecycle.UNKNOWN,
            Lifecycle.RUNNING,
            Lifecycle.IDLE,
            Lifecycle.QUEUED,
            Lifecycle.SUPERSEDED,
        ):
            self.assertFalse(
                should_notify(
                    self.transition(
                        TransitionKind.LIFECYCLE_CHANGED,
                        after=lifecycle.value,
                    )
                )
            )

        opened = notification_eligibility(
            self.transition(TransitionKind.BLOCKER_OPENED, after="open")
        )
        self.assertTrue(opened.eligible)
        self.assertTrue(opened.critical)
        self.assertEqual(opened.category, NotificationCategory.BLOCKER)

        for quiet_result in (
            CheckResult.PENDING,
            CheckResult.PASS,
            CheckResult.UNKNOWN,
        ):
            self.assertFalse(
                should_notify(
                    self.transition(
                        TransitionKind.VERIFICATION_CHANGED,
                        after=quiet_result.value,
                    )
                )
            )
        self.assertTrue(
            should_notify(
                self.transition(
                    TransitionKind.VERIFICATION_CHANGED,
                    after=CheckResult.FAIL.value,
                )
            )
        )
        for quiet_worker_kind in (
            TransitionKind.WORKER_STARTED,
            TransitionKind.WORKER_REPLACED,
        ):
            self.assertFalse(should_notify(self.transition(quiet_worker_kind)))
        self.assertTrue(
            should_notify(
                self.transition(
                    TransitionKind.SOURCE_HEALTH,
                    after=SourceStatus.ERROR.value,
                )
            )
        )
        self.assertFalse(
            should_notify(
                self.transition(
                    TransitionKind.SOURCE_HEALTH,
                    after=SourceStatus.OK.value,
                )
            )
        )


class PersistenceTests(unittest.TestCase):
    def test_state_roundtrip_preserves_transition_sequence(self) -> None:
        state = reduce(
            ReducerState(),
            blockers=(blocker(resolved=False, seconds=0),),
        ).state
        state = reduce(
            state,
            blockers=(blocker(resolved=True, seconds=1),),
        ).state
        restored = ReducerState.from_dict(state.to_dict())
        self.assertEqual(restored, state)

        reopened = reduce(
            restored,
            blockers=(blocker(resolved=False, seconds=2),),
        )
        self.assertEqual(reopened.transitions[0].sequence, 2)

    def test_malformed_persisted_state_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            ReducerState.from_dict({"schema": 1, "sequence": -1})


if __name__ == "__main__":
    unittest.main()
