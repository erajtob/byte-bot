"""B17B notification scheduling, coalescing, retry, and retention tests."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from byte_bot.app import ByteApp
from byte_bot.cli import _doctor
from byte_bot.config import Config, ProjectConfig
from byte_bot.model import Lifecycle
from byte_bot.notifications import (
    COALESCE_WINDOW_SECONDS,
    FAILURE_RETENTION_SECONDS,
    MAX_DELIVERY_ATTEMPTS,
    MAX_EVENT_IDS_PER_ITEM,
    MAX_FAILURE_ENTRIES,
    MAX_ITEM_AGE_SECONDS,
    MAX_OUTBOX_ENTRIES,
    MAX_RATE_LIMIT_RETRY_SECONDS,
    MAX_TRANSIENT_RETRY_SECONDS,
    MIN_SEND_INTERVAL_SECONDS,
    TELEGRAM_DESTINATION_ID,
    NotificationFailureReason,
    NotificationState,
    enqueue_transitions,
    fail_notification,
    next_due_notification,
    project_notification_transitions,
    prune_notification_state,
    rate_limit_retry_seconds,
    render_notification,
    schedule_notification_retry,
    transient_retry_seconds,
)
from byte_bot.state import Transition, TransitionKind
from byte_bot.storage import load_json, write_private_json
from byte_bot.telegram import (
    TelegramPermanentError,
    TelegramRateLimitedError,
    TelegramTransientError,
)

T0 = datetime(2026, 9, 18, 18, 0, 0, tzinfo=UTC)


class FakeClock:
    def __init__(self, seconds: float = 0.0) -> None:
        self.seconds = seconds

    def __call__(self) -> float:
        return self.seconds

    def utcnow(self) -> datetime:
        return T0 + timedelta(seconds=self.seconds)

    def advance(self, seconds: float) -> None:
        self.seconds += seconds


class FakeTelegram:
    def __init__(self, errors: list[Exception] | None = None) -> None:
        self.errors = list(errors or [])
        self.messages: list[tuple[int, str]] = []
        self.polls: list[tuple[int, int, int | None]] = []

    def send_message(self, chat_id: int, text: str) -> None:
        if self.errors:
            raise self.errors.pop(0)
        self.messages.append((chat_id, text))

    def get_updates(
        self,
        offset: int,
        timeout: int,
        *,
        request_timeout: int | None = None,
    ) -> list[dict]:
        self.polls.append((offset, timeout, request_timeout))
        return []


def semantic_transition(
    sequence: int,
    *,
    project_id: str = "alpha",
    kind: TransitionKind = TransitionKind.LIFECYCLE_CHANGED,
    after: str = Lifecycle.READY.value,
    entity_id: str | None = None,
) -> Transition:
    return Transition(
        sequence=sequence,
        kind=kind,
        entity_id=entity_id or f"entity-{sequence}",
        project_id=project_id,
        source_id=f"journal-{project_id}",
        before=Lifecycle.RUNNING.value,
        after=after,
    )


def blocker_transition(
    sequence: int,
    *,
    project_id: str = "alpha",
) -> Transition:
    return semantic_transition(
        sequence,
        project_id=project_id,
        kind=TransitionKind.BLOCKER_OPENED,
        after="open",
        entity_id=f"blocker-{sequence}",
    )


def enqueue(
    state: NotificationState,
    transitions: tuple[Transition, ...],
    *,
    at: datetime = T0,
    generation: int = 1,
    event_map: dict[str, tuple[str, ...]] | None = None,
) -> NotificationState:
    return enqueue_transitions(
        state,
        transitions,
        destination_id=TELEGRAM_DESTINATION_ID,
        pairing_generation=generation,
        disclosure_revision=0,
        created_at=at,
        event_ids_by_entity=event_map,
    ).state


def paired_state(notifications: NotificationState) -> dict[str, object]:
    return {
        "schema": 1,
        "chat_id": 42,
        "user_id": 7,
        "pairing_generation": 1,
        "disclosure_revision": 0,
        "telegram_offset": 0,
        "journal_positions": {},
        "notifications": notifications.to_dict(),
    }


def make_app(
    state_file: Path,
    client: FakeTelegram,
    clock: FakeClock,
    *,
    config: Config | None = None,
) -> ByteApp:
    return ByteApp(
        config or Config(projects=(ProjectConfig("alpha", "Alpha"),)),
        client,  # type: ignore[arg-type]
        state_file,
        clock=clock,
        monotonic=clock,
        sleep=lambda _: None,
        utcnow=clock.utcnow,
    )


def write_session_event(journal: Path, sequence: int, lifecycle: Lifecycle) -> None:
    record = {
        "schema": 1,
        "producer_id": "schedule-test",
        "stream_id": "main",
        "sequence": sequence,
        "occurred_at": (
            T0 + timedelta(seconds=sequence)
        ).isoformat().replace("+00:00", "Z"),
        "kind": "session",
        "data": {
            "native_id": "worker-1",
            "work_id": "work-1",
            "lifecycle": lifecycle.value,
        },
    }
    with journal.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, separators=(",", ":")) + "\n")


class NotificationProjectionTests(unittest.TestCase):
    def test_correlated_blocked_and_blocker_opened_become_one_notification(self) -> None:
        lifecycle = Transition(
            sequence=1,
            kind=TransitionKind.LIFECYCLE_CHANGED,
            entity_id="session-1",
            project_id="alpha",
            source_id="opencode-http:machine",
            before=Lifecycle.RUNNING.value,
            after=Lifecycle.BLOCKED.value,
        )
        blocker = Transition(
            sequence=2,
            kind=TransitionKind.BLOCKER_OPENED,
            entity_id="blocker-1",
            project_id="alpha",
            source_id="opencode-http:machine",
            after="open",
            related_entity_id="session-1",
        )

        projected = project_notification_transitions(
            (lifecycle, blocker),
            allowed_projects=frozenset({"alpha"}),
            unassigned_project_id="__byte_unassigned__",
        )

        self.assertEqual(projected, (blocker,))
        queued = enqueue(NotificationState(), projected, at=T0)
        self.assertEqual(len(queued.items), 1)
        self.assertEqual(queued.items[0].category.value, "blocker")

    def test_blocked_lifecycle_remains_fallback_without_explicit_blocker(self) -> None:
        lifecycle = Transition(
            sequence=1,
            kind=TransitionKind.LIFECYCLE_CHANGED,
            entity_id="session-1",
            project_id="alpha",
            source_id="opencode-http:machine",
            before=Lifecycle.RUNNING.value,
            after=Lifecycle.BLOCKED.value,
        )
        self.assertEqual(
            project_notification_transitions(
                (lifecycle,),
                allowed_projects=frozenset({"alpha"}),
                unassigned_project_id="__byte_unassigned__",
            ),
            (lifecycle,),
        )

    def test_unassigned_blocker_is_machine_scoped_without_project_identity(self) -> None:
        blocker = Transition(
            sequence=1,
            kind=TransitionKind.BLOCKER_OPENED,
            entity_id="blocker-1",
            project_id="__byte_unassigned__",
            source_id="opencode-http:machine",
            after="open",
            related_entity_id="session-1",
        )
        projected = project_notification_transitions(
            (blocker,),
            allowed_projects=frozenset({"alpha"}),
            unassigned_project_id="__byte_unassigned__",
        )

        self.assertEqual(len(projected), 1)
        self.assertIsNone(projected[0].project_id)
        queued = enqueue(NotificationState(), projected, at=T0)
        message = render_notification(queued.items[0], None)
        self.assertIn("Byte · This machine", message)
        self.assertIn("Unassigned agent needs you", message)
        self.assertNotIn("__byte_unassigned__", message)

    def test_unassigned_done_is_not_exported(self) -> None:
        done = Transition(
            sequence=1,
            kind=TransitionKind.LIFECYCLE_CHANGED,
            entity_id="session-1",
            project_id="__byte_unassigned__",
            source_id="opencode-http:machine",
            before=Lifecycle.RUNNING.value,
            after=Lifecycle.DONE.value,
        )
        self.assertEqual(
            project_notification_transitions(
                (done,),
                allowed_projects=frozenset({"alpha"}),
                unassigned_project_id="__byte_unassigned__",
            ),
            (),
        )


class CoalescingPolicyTests(unittest.TestCase):
    def test_quiet_default_skips_worker_heartbeats_and_nonfailing_checks(self) -> None:
        routine = (
            Transition(
                sequence=1,
                kind=TransitionKind.WORKER_STARTED,
                entity_id="worker-1",
                project_id="alpha",
                source_id="journal-alpha",
                after=Lifecycle.RUNNING.value,
            ),
            semantic_transition(
                2,
                kind=TransitionKind.VERIFICATION_CHANGED,
                after="PENDING",
                entity_id="check-pending",
            ),
            semantic_transition(
                3,
                kind=TransitionKind.VERIFICATION_CHANGED,
                after="PASS",
                entity_id="check-pass",
            ),
        )
        quiet = enqueue_transitions(
            NotificationState(),
            routine,
            destination_id=TELEGRAM_DESTINATION_ID,
            pairing_generation=1,
            disclosure_revision=0,
            created_at=T0,
        )
        self.assertEqual(quiet.enqueued, 0)
        self.assertEqual(quiet.state.items, ())

        failure = enqueue_transitions(
            quiet.state,
            (
                semantic_transition(
                    4,
                    kind=TransitionKind.VERIFICATION_CHANGED,
                    after="FAIL",
                    entity_id="check-fail",
                ),
            ),
            destination_id=TELEGRAM_DESTINATION_ID,
            pairing_generation=1,
            disclosure_revision=0,
            created_at=T0,
        )
        self.assertEqual(failure.enqueued, 1)

    def test_single_notification_is_human_facing_and_hides_internal_event_id(self) -> None:
        state = enqueue(
            NotificationState(),
            (semantic_transition(1),),
            at=T0,
        )
        item = state.items[0]
        text = render_notification(item, "Alpha")
        self.assertTrue(text.startswith("🐾 Byte · Alpha"))
        self.assertIn("🟣 Byte needs you", text)
        self.assertIn("State: READY", text)
        self.assertNotIn("Event ", text)
        self.assertNotIn(item.id[:12], text)

    def test_noncritical_changes_coalesce_for_fixed_project_window(self) -> None:
        first = semantic_transition(1, entity_id="session-1")
        second = semantic_transition(
            2,
            kind=TransitionKind.VERIFICATION_CHANGED,
            after="FAIL",
            entity_id="check-1",
        )
        state = enqueue(
            NotificationState(),
            (first,),
            at=T0,
            event_map={"session-1": ("event-1",)},
        )
        state = enqueue(
            state,
            (second,),
            at=T0 + timedelta(seconds=5),
            event_map={"check-1": ("event-2",)},
        )

        self.assertEqual(len(state.items), 1)
        item = state.items[0]
        self.assertEqual(item.coalesced_count, 2)
        self.assertEqual(item.event_ids, ("event-1", "event-2"))
        self.assertEqual(
            item.transition_ids,
            (first.replay_key, second.replay_key),
        )
        self.assertEqual(
            item.next_attempt_at,
            T0 + timedelta(seconds=COALESCE_WINDOW_SECONDS),
        )
        self.assertIn("2 semantic changes", render_notification(item, "Alpha"))

        duplicate = enqueue(
            state,
            (second,),
            at=T0 + timedelta(seconds=6),
            event_map={"check-1": ("event-2",)},
        )
        self.assertEqual(duplicate, state)

    def test_change_after_window_creates_new_item(self) -> None:
        state = enqueue(
            NotificationState(),
            (semantic_transition(1),),
            at=T0,
        )
        state = enqueue(
            state,
            (semantic_transition(2),),
            at=T0 + timedelta(seconds=COALESCE_WINDOW_SECONDS + 0.1),
        )
        self.assertEqual(len(state.items), 2)

    def test_critical_alert_is_immediate_separate_and_prioritized(self) -> None:
        state = enqueue(
            NotificationState(),
            (semantic_transition(1),),
            at=T0,
        )
        state = enqueue(
            state,
            (blocker_transition(2),),
            at=T0 + timedelta(seconds=1),
        )
        self.assertEqual(len(state.items), 2)
        critical = [item for item in state.items if item.critical]
        self.assertEqual(len(critical), 1)
        self.assertEqual(critical[0].next_attempt_at, T0 + timedelta(seconds=1))
        self.assertEqual(
            next_due_notification(state, T0 + timedelta(seconds=1)),
            critical[0],
        )

    def test_full_queue_coalesces_matching_noncritical_before_loss(self) -> None:
        critical = tuple(
            blocker_transition(index + 1)
            for index in range(MAX_OUTBOX_ENTRIES - 1)
        )
        state = enqueue(NotificationState(), critical, at=T0)
        first = semantic_transition(10_000, entity_id="session-a")
        state = enqueue(state, (first,), at=T0)
        self.assertEqual(len(state.items), MAX_OUTBOX_ENTRIES)

        second = semantic_transition(
            10_001,
            kind=TransitionKind.VERIFICATION_CHANGED,
            after="FAIL",
            entity_id="check-a",
        )
        result = enqueue_transitions(
            state,
            (second,),
            destination_id=TELEGRAM_DESTINATION_ID,
            pairing_generation=1,
            disclosure_revision=0,
            created_at=T0 + timedelta(seconds=5),
        )
        self.assertEqual(len(result.state.items), MAX_OUTBOX_ENTRIES)
        self.assertEqual(result.lost, 0)
        coalesced = [item for item in result.state.items if not item.critical]
        self.assertEqual(len(coalesced), 1)
        self.assertEqual(coalesced[0].coalesced_count, 2)

    def test_event_id_bound_records_explicit_loss(self) -> None:
        item_transition = semantic_transition(1)
        event_ids = tuple(
            f"event-{index}" for index in range(MAX_EVENT_IDS_PER_ITEM + 3)
        )
        result = enqueue_transitions(
            NotificationState(),
            (item_transition,),
            destination_id=TELEGRAM_DESTINATION_ID,
            pairing_generation=1,
            disclosure_revision=0,
            created_at=T0,
            event_ids_by_entity={item_transition.entity_id: event_ids},
        )
        self.assertEqual(
            len(result.state.items[0].event_ids),
            MAX_EVENT_IDS_PER_ITEM,
        )
        self.assertEqual(result.lost, 3)
        self.assertEqual(result.state.loss_count, 3)


class RetryPolicyTests(unittest.TestCase):
    def test_transient_backoff_is_deterministic_exponential_and_bounded(self) -> None:
        state = enqueue(NotificationState(), (blocker_transition(1),))
        item = state.items[0]
        delays = [
            transient_retry_seconds(replace(item, attempts=attempts))
            for attempts in range(8)
        ]
        self.assertEqual(delays, sorted(delays))
        self.assertGreater(delays[1], delays[0])
        self.assertLessEqual(max(delays), MAX_TRANSIENT_RETRY_SECONDS)
        self.assertEqual(
            transient_retry_seconds(replace(item, attempts=16)),
            MAX_TRANSIENT_RETRY_SECONDS,
        )

    def test_rate_limit_retry_after_is_honored_and_bounded(self) -> None:
        self.assertEqual(rate_limit_retry_seconds(42), 42.0)
        self.assertEqual(rate_limit_retry_seconds(None), 5.0)
        self.assertEqual(
            rate_limit_retry_seconds(int(MAX_RATE_LIMIT_RETRY_SECONDS * 2)),
            MAX_RATE_LIMIT_RETRY_SECONDS,
        )

    def test_tenth_failed_attempt_becomes_failure_without_ack(self) -> None:
        state = enqueue(NotificationState(), (blocker_transition(1),))
        for attempt in range(MAX_DELIVERY_ATTEMPTS):
            if not state.items:
                break
            item = state.items[0]
            state = schedule_notification_retry(
                state,
                item,
                attempted_at=T0 + timedelta(seconds=attempt + 1),
                uncertain=False,
            )

        self.assertEqual(state.items, ())
        self.assertEqual(state.acknowledgements, ())
        self.assertEqual(len(state.failures), 1)
        self.assertEqual(
            state.failures[0].reason,
            NotificationFailureReason.ATTEMPT_LIMIT,
        )

    def test_pending_item_expires_at_24_hours_and_failure_summary_expires(self) -> None:
        state = enqueue(NotificationState(), (blocker_transition(1),))
        state = prune_notification_state(
            state,
            T0 + timedelta(seconds=MAX_ITEM_AGE_SECONDS),
        )
        self.assertEqual(state.items, ())
        self.assertEqual(state.failures[0].reason, NotificationFailureReason.AGE_EXPIRED)

        state = prune_notification_state(
            state,
            T0
            + timedelta(
                seconds=MAX_ITEM_AGE_SECONDS + FAILURE_RETENTION_SECONDS
            ),
        )
        self.assertEqual(state.failures, ())

    def test_failure_summary_retention_is_count_bounded(self) -> None:
        transitions = tuple(
            blocker_transition(index + 1)
            for index in range(MAX_FAILURE_ENTRIES + 10)
        )
        state = enqueue(NotificationState(), transitions)
        for item in tuple(state.items):
            state = fail_notification(
                state,
                item,
                failed_at=T0,
                reason=NotificationFailureReason.PERMANENT,
            )
        self.assertEqual(len(state.failures), MAX_FAILURE_ENTRIES)


class DeliveryIntegrationTests(unittest.TestCase):
    def test_successful_sends_obey_persistent_steady_rate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.json"
            notifications = enqueue(
                NotificationState(),
                (blocker_transition(1), blocker_transition(2)),
            )
            write_private_json(state_file, paired_state(notifications))
            clock = FakeClock()
            client = FakeTelegram()
            app = make_app(state_file, client, clock)

            self.assertTrue(app.deliver_pending_notification())
            self.assertEqual(len(client.messages), 1)
            self.assertFalse(app.deliver_pending_notification())
            clock.advance(MIN_SEND_INTERVAL_SECONDS - 0.1)
            self.assertFalse(app.deliver_pending_notification())
            clock.advance(0.1)
            self.assertTrue(app.deliver_pending_notification())
            self.assertEqual(len(client.messages), 2)

    def test_429_retry_after_survives_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.json"
            notifications = enqueue(
                NotificationState(),
                (blocker_transition(1),),
            )
            write_private_json(state_file, paired_state(notifications))
            clock = FakeClock()
            first = make_app(
                state_file,
                FakeTelegram(
                    [TelegramRateLimitedError(method="sendMessage", retry_after=42)]
                ),
                clock,
            )

            self.assertTrue(first.deliver_pending_notification())
            saved = NotificationState.from_dict(load_json(state_file)["notifications"])
            self.assertEqual(saved.items[0].attempts, 1)
            self.assertEqual(saved.items[0].next_attempt_at, T0 + timedelta(seconds=42))
            self.assertEqual(saved.next_send_at, T0 + timedelta(seconds=42))

            retry_client = FakeTelegram()
            restarted = make_app(state_file, retry_client, clock)
            self.assertFalse(restarted.deliver_pending_notification())
            clock.advance(41)
            self.assertFalse(restarted.deliver_pending_notification())
            clock.advance(1)
            self.assertTrue(restarted.deliver_pending_notification())
            self.assertEqual(len(retry_client.messages), 1)

    def test_permanent_failure_is_not_retried_or_acknowledged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.json"
            notifications = enqueue(
                NotificationState(),
                (blocker_transition(1),),
            )
            write_private_json(state_file, paired_state(notifications))
            clock = FakeClock()
            app = make_app(
                state_file,
                FakeTelegram(
                    [TelegramPermanentError(method="sendMessage", status=401)]
                ),
                clock,
            )

            self.assertTrue(app.deliver_pending_notification())
            saved = NotificationState.from_dict(load_json(state_file)["notifications"])
            self.assertEqual(saved.items, ())
            self.assertEqual(saved.acknowledgements, ())
            self.assertEqual(len(saved.failures), 1)
            self.assertEqual(
                saved.failures[0].reason,
                NotificationFailureReason.PERMANENT,
            )

    def test_retry_reauthorizes_generation_before_send(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.json"
            notifications = enqueue(
                NotificationState(),
                (blocker_transition(1),),
            )
            write_private_json(state_file, paired_state(notifications))
            clock = FakeClock()
            client = FakeTelegram(
                [TelegramTransientError(method="sendMessage")]
            )
            app = make_app(state_file, client, clock)

            self.assertTrue(app.deliver_pending_notification())
            queued = NotificationState.from_dict(load_json(state_file)["notifications"])
            retry_at = queued.items[0].next_attempt_at
            ready_at = max(
                retry_at,
                queued.next_send_at or retry_at,
            )
            app.state["pairing_generation"] = 2
            app.state["chat_id"] = 99
            app.state["user_id"] = 88
            clock.advance((ready_at - T0).total_seconds())

            self.assertTrue(app.deliver_pending_notification())
            self.assertEqual(client.messages, [])
            saved = NotificationState.from_dict(load_json(state_file)["notifications"])
            self.assertEqual(saved.items, ())
            self.assertEqual(saved.suppressed_count, 1)

    def test_rate_limit_does_not_starve_observation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_file = root / "state.json"
            journal = root / "events.jsonl"
            journal.write_text("", encoding="utf-8")
            notifications = enqueue(
                NotificationState(),
                (blocker_transition(1),),
            )
            write_private_json(state_file, paired_state(notifications))
            clock = FakeClock()
            client = FakeTelegram(
                [TelegramRateLimitedError(method="sendMessage", retry_after=42)]
            )
            config = Config(
                projects=(ProjectConfig("alpha", "Alpha", journal=journal),)
            )
            app = make_app(state_file, client, clock, config=config)

            self.assertTrue(app.collect_due())
            self.assertTrue(app.deliver_pending_notification())

            write_session_event(journal, 1, Lifecycle.RUNNING)
            clock.advance(5)
            app.run_once()

            saved = load_json(state_file)
            self.assertEqual(saved["semantic_reducer"]["sequence"], 1)
            self.assertEqual(len(app.current_snapshot.sessions), 1)  # type: ignore[union-attr]
            queued = NotificationState.from_dict(saved["notifications"])
            self.assertEqual(queued.items[0].attempts, 1)


class DoctorVisibilityTests(unittest.TestCase):
    def test_doctor_reports_degraded_notification_counts_without_payload_ids(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_file = root / "config.json"
            config_file.write_text(
                '{"schema":2,"projects":[],"sources":[],"transports":[]}',
                encoding="utf-8",
            )
            state_file = root / "state.json"

            state = enqueue(NotificationState(), (blocker_transition(1),))
            item = state.items[0]
            state = fail_notification(
                state,
                item,
                failed_at=T0,
                reason=NotificationFailureReason.PERMANENT,
            )
            write_private_json(
                state_file,
                {
                    "schema": 1,
                    "telegram_offset": 0,
                    "journal_positions": {},
                    "notifications": state.to_dict(),
                },
            )

            stdout = io.StringIO()
            stderr = io.StringIO()
            with (
                patch("byte_bot.cli.config_path", return_value=config_file),
                patch("byte_bot.cli.state_path", return_value=state_file),
                redirect_stdout(stdout),
                redirect_stderr(stderr),
            ):
                self.assertEqual(_doctor(False), 0)

            output = stdout.getvalue()
            self.assertIn("DEGRADED NOTIFICATIONS_DEGRADED", output)
            self.assertIn("failures=1", output)
            self.assertNotIn(item.id, output)
            self.assertEqual(stderr.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
