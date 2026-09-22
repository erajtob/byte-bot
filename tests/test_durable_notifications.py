"""B17 durable notification enqueue/ack and crash-restart contract tests."""

from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import byte_bot.app as app_module
from byte_bot.app import ByteApp
from byte_bot.config import Config, ProjectConfig
from byte_bot.model import Lifecycle
from byte_bot.notifications import (
    COALESCE_WINDOW_SECONDS,
    DEFAULT_RETRY_SECONDS,
    MAX_OUTBOX_ENTRIES,
    SAFE_NOTIFICATION_FIELDS,
    TELEGRAM_DESTINATION_ID,
    DeliveryAuthorization,
    DeliveryState,
    NotificationCategory,
    NotificationState,
    ReauthorizationAction,
    acknowledge_notification,
    enqueue_transitions,
    mark_notification_attempt,
    reauthorize_notification,
)
from byte_bot.state import Transition, TransitionKind
from byte_bot.storage import load_json, write_private_json
from byte_bot.telegram import TelegramUncertainError

T0 = datetime(2026, 9, 18, 12, 0, 0, tzinfo=UTC)


class FakeClock:
    def __init__(self, value: float = 0.0) -> None:
        self.value = value

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds

    def utcnow(self) -> datetime:
        return T0 + timedelta(seconds=self.value)


class FakeTelegram:
    def __init__(self, send_errors: list[Exception] | None = None) -> None:
        self.messages: list[tuple[int, str]] = []
        self.send_errors = list(send_errors or [])
        self.polls: list[tuple[int, int, int | None]] = []

    def send_message(self, chat_id: int, text: str) -> None:
        if self.send_errors:
            error = self.send_errors.pop(0)
            if isinstance(error, TelegramUncertainError):
                self.messages.append((chat_id, text))
            raise error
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


def transition(
    sequence: int,
    *,
    kind: TransitionKind = TransitionKind.LIFECYCLE_CHANGED,
    entity_id: str | None = None,
    project_id: str | None = "alpha",
    before: str | None = Lifecycle.RUNNING.value,
    after: str | None = Lifecycle.READY.value,
) -> Transition:
    return Transition(
        sequence=sequence,
        kind=kind,
        entity_id=entity_id or f"entity-{sequence}",
        project_id=project_id,
        source_id="journal-alpha",
        before=before,
        after=after,
    )


def queued_state(count: int, *, generation: int = 1) -> NotificationState:
    state = NotificationState()
    transitions = tuple(
        Transition(
            sequence=index + 1,
            kind=TransitionKind.LIFECYCLE_CHANGED,
            entity_id=f"worker-{index}",
            project_id="alpha",
            source_id="journal-alpha",
            before=Lifecycle.RUNNING.value,
            after=Lifecycle.READY.value,
        )
        for index in range(count)
    )
    return enqueue_transitions(
        state,
        transitions,
        destination_id=TELEGRAM_DESTINATION_ID,
        pairing_generation=generation,
        disclosure_revision=0,
        created_at=T0,
    ).state


def full_outbox_state(count: int) -> NotificationState:
    transitions = tuple(
        Transition(
            sequence=index + 1,
            kind=TransitionKind.BLOCKER_OPENED,
            entity_id=f"blocker-{index}",
            project_id="alpha",
            source_id="journal-alpha",
            after="open",
        )
        for index in range(count)
    )
    return enqueue_transitions(
        NotificationState(),
        transitions,
        destination_id=TELEGRAM_DESTINATION_ID,
        pairing_generation=1,
        disclosure_revision=0,
        created_at=T0,
    ).state


def initial_state(*, notifications: NotificationState | None = None) -> dict[str, object]:
    raw: dict[str, object] = {
        "schema": 1,
        "chat_id": 42,
        "user_id": 7,
        "pairing_generation": 1,
        "disclosure_revision": 0,
        "telegram_offset": 0,
        "journal_positions": {},
    }
    if notifications is not None:
        raw["notifications"] = notifications.to_dict()
    return raw


def project_for(journal: Path) -> ProjectConfig:
    return ProjectConfig("alpha", "Alpha", journal=journal)


def write_blocker_event(
    journal: Path,
    *,
    sequence: int,
    resolved: bool = False,
) -> None:
    record = {
        "schema": 1,
        "producer_id": "synthetic-producer",
        "stream_id": "stream-1",
        "sequence": sequence,
        "occurred_at": (
            T0 + timedelta(seconds=sequence)
        ).isoformat().replace("+00:00", "Z"),
        "kind": "blocker",
        "data": {
            "id": "blocker-1",
            "summary": "fixture needs attention",
            "resolved": resolved,
        },
    }
    with journal.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, separators=(",", ":")) + "\n")


def make_app(
    state_file: Path,
    journal: Path,
    client: FakeTelegram,
    clock: FakeClock,
    *,
    config: Config | None = None,
) -> ByteApp:
    return ByteApp(
        config or Config(projects=(project_for(journal),)),
        client,  # type: ignore[arg-type]
        state_file,
        clock=clock,
        monotonic=clock,
        sleep=lambda _: None,
        utcnow=clock.utcnow,
    )


def baseline(app: ByteApp) -> None:
    if not app.collect_due():
        raise AssertionError("expected baseline collection")


def queue_attention_notification(
    app: ByteApp,
    journal: Path,
    clock: FakeClock,
) -> None:
    write_blocker_event(journal, sequence=1)
    clock.advance(5.0)
    if not app.collect_due():
        raise AssertionError("expected structured event collection")


class DurableNotificationPureTests(unittest.TestCase):
    def test_enqueue_roundtrip_and_destination_scoped_ack(self) -> None:
        item_transition = transition(1)
        result = enqueue_transitions(
            NotificationState(),
            (item_transition,),
            destination_id=TELEGRAM_DESTINATION_ID,
            pairing_generation=3,
            disclosure_revision=4,
            created_at=T0,
            event_ids_by_entity={item_transition.entity_id: ("event-1",)},
        )
        self.assertEqual(result.enqueued, 1)
        self.assertEqual(result.lost, 0)
        restored = NotificationState.from_dict(result.state.to_dict())
        self.assertEqual(restored, result.state)
        item = restored.items[0]
        self.assertEqual(item.event_ids, ("event-1",))
        self.assertEqual(item.pairing_generation, 3)
        self.assertEqual(item.disclosure_revision, 4)

        acked = acknowledge_notification(restored, item, acknowledged_at=T0)
        self.assertEqual(acked.items, ())
        self.assertTrue(
            acked.is_acknowledged(TELEGRAM_DESTINATION_ID, item.id)
        )
        duplicate = enqueue_transitions(
            acked,
            (item_transition,),
            destination_id=TELEGRAM_DESTINATION_ID,
            pairing_generation=3,
            disclosure_revision=4,
            created_at=T0,
        )
        self.assertEqual(duplicate.enqueued, 0)
        self.assertEqual(duplicate.state.items, ())

    def test_outbox_cap_records_loss_without_false_ack(self) -> None:
        full = full_outbox_state(MAX_OUTBOX_ENTRIES)
        extra_transition = Transition(
            sequence=MAX_OUTBOX_ENTRIES + 1,
            kind=TransitionKind.LIFECYCLE_CHANGED,
            entity_id="overflow-worker",
            project_id="alpha",
            source_id="journal-alpha",
            before=Lifecycle.RUNNING.value,
            after=Lifecycle.READY.value,
        )
        extra = enqueue_transitions(
            full,
            (extra_transition,),
            destination_id=TELEGRAM_DESTINATION_ID,
            pairing_generation=1,
            disclosure_revision=0,
            created_at=T0,
        )
        self.assertEqual(len(extra.state.items), MAX_OUTBOX_ENTRIES)
        self.assertEqual(extra.lost, 1)
        self.assertEqual(extra.state.loss_count, 1)
        self.assertFalse(
            extra.state.is_acknowledged(
                TELEGRAM_DESTINATION_ID,
                extra_transition.replay_key,
            )
        )

    def test_reauthorization_blocks_repair_and_revoked_project(self) -> None:
        item = queued_state(1).items[0]
        generation_changed = reauthorize_notification(
            item,
            DeliveryAuthorization(
                destination_id=TELEGRAM_DESTINATION_ID,
                pairing_generation=2,
                disclosure_revision=0,
                active=True,
                allowed_projects=frozenset({"alpha"}),
            ),
        )
        self.assertEqual(
            generation_changed.action,
            ReauthorizationAction.SUPPRESS,
        )
        self.assertEqual(generation_changed.reason, "pairing_generation_changed")

        project_revoked = reauthorize_notification(
            item,
            DeliveryAuthorization(
                destination_id=TELEGRAM_DESTINATION_ID,
                pairing_generation=1,
                disclosure_revision=0,
                active=True,
                allowed_projects=frozenset(),
            ),
        )
        self.assertEqual(project_revoked.action, ReauthorizationAction.SUPPRESS)
        self.assertEqual(project_revoked.reason, "project_revoked")

    def test_reauthorization_suppresses_routine_items_from_old_policy(self) -> None:
        authorization = DeliveryAuthorization(
            destination_id=TELEGRAM_DESTINATION_ID,
            pairing_generation=1,
            disclosure_revision=0,
            active=True,
            allowed_projects=frozenset({"alpha"}),
        )
        base = queued_state(1).items[0]
        old_worker = replace(
            base,
            category=NotificationCategory.WORKER,
            payload=(("after", "RUNNING"), ("kind", "worker_started")),
        )
        old_pass = replace(
            base,
            category=NotificationCategory.VERIFICATION,
            payload=(("after", "PASS"), ("kind", "verification_changed")),
        )
        current_fail = replace(
            base,
            category=NotificationCategory.VERIFICATION,
            payload=(("after", "FAIL"), ("kind", "verification_changed")),
        )

        for item in (old_worker, old_pass):
            result = reauthorize_notification(item, authorization)
            self.assertEqual(result.action, ReauthorizationAction.SUPPRESS)
            self.assertEqual(result.reason, "notification_policy_changed")

        failure = reauthorize_notification(current_fail, authorization)
        self.assertEqual(failure.action, ReauthorizationAction.SEND)

    def test_disclosure_revision_only_removes_fields_never_retro_enriches(self) -> None:
        state = enqueue_transitions(
            NotificationState(),
            (transition(1),),
            destination_id=TELEGRAM_DESTINATION_ID,
            pairing_generation=1,
            disclosure_revision=0,
            created_at=T0,
        ).state
        original = state.items[0]
        narrowed = reauthorize_notification(
            original,
            DeliveryAuthorization(
                destination_id=TELEGRAM_DESTINATION_ID,
                pairing_generation=1,
                disclosure_revision=1,
                active=True,
                allowed_projects=frozenset({"alpha"}),
                allowed_fields=frozenset({"kind"}),
            ),
        )
        self.assertEqual(narrowed.action, ReauthorizationAction.SEND)
        assert narrowed.item is not None
        self.assertEqual(narrowed.item.payload_dict, {"kind": "lifecycle_changed"})
        self.assertEqual(narrowed.item.disclosure_revision, 1)

        expanded = reauthorize_notification(
            narrowed.item,
            DeliveryAuthorization(
                destination_id=TELEGRAM_DESTINATION_ID,
                pairing_generation=1,
                disclosure_revision=2,
                active=True,
                allowed_projects=frozenset({"alpha"}),
                allowed_fields=SAFE_NOTIFICATION_FIELDS,
            ),
        )
        assert expanded.item is not None
        self.assertEqual(expanded.item.payload_dict, {"kind": "lifecycle_changed"})
        self.assertEqual(expanded.item.disclosure_revision, 2)

    def test_uncertain_attempt_persists_same_identity_and_retry_deadline(self) -> None:
        state = queued_state(1)
        item = state.items[0]
        attempted = mark_notification_attempt(
            state,
            item,
            attempted_at=T0,
            uncertain=True,
        )
        updated = attempted.items[0]
        self.assertEqual(updated.id, item.id)
        self.assertEqual(updated.attempts, 1)
        self.assertEqual(updated.delivery_state, DeliveryState.UNCERTAIN)
        self.assertEqual(
            updated.next_attempt_at,
            T0 + timedelta(seconds=DEFAULT_RETRY_SECONDS),
        )

    def test_valid_long_namespaced_event_id_is_retained_boundedly(self) -> None:
        item_transition = transition(1)
        long_event_id = "source/" + ("s" * 128) + "/" + ("e" * 128) + "/123"
        result = enqueue_transitions(
            NotificationState(),
            (item_transition,),
            destination_id=TELEGRAM_DESTINATION_ID,
            pairing_generation=1,
            disclosure_revision=0,
            created_at=T0,
            event_ids_by_entity={item_transition.entity_id: (long_event_id,)},
        )
        self.assertEqual(result.state.items[0].event_ids, (long_event_id,))
        self.assertLessEqual(len(long_event_id), 512)


class DurableNotificationIntegrationTests(unittest.TestCase):
    def test_collection_commits_cursor_reducer_event_id_and_outbox_before_send(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            journal = root / "events.jsonl"
            journal.write_text("", encoding="utf-8")
            state_file = root / "state.json"
            write_private_json(state_file, initial_state())
            clock = FakeClock()
            client = FakeTelegram()
            app = make_app(state_file, journal, client, clock)

            baseline(app)
            queue_attention_notification(app, journal, clock)

            self.assertEqual(client.messages, [])
            saved = load_json(state_file)
            source = saved["normalized_journals"]["journal-alpha"]
            self.assertGreater(source["cursor"]["offset"], 0)
            self.assertEqual(saved["semantic_reducer"]["sequence"], 1)
            self.assertEqual(len(saved["accepted_event_ids"]), 1)
            queued = NotificationState.from_dict(saved["notifications"])
            self.assertEqual(len(queued.items), 1)
            self.assertEqual(queued.items[0].event_ids, tuple(saved["accepted_event_ids"]))

    def test_crash_before_atomic_state_write_replays_without_loss(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            journal = root / "events.jsonl"
            journal.write_text("", encoding="utf-8")
            state_file = root / "state.json"
            write_private_json(state_file, initial_state())
            clock = FakeClock()
            app = make_app(state_file, journal, FakeTelegram(), clock)
            baseline(app)
            before = load_json(state_file)

            write_blocker_event(journal, sequence=1)
            clock.advance(5.0)
            original_write = app_module.write_private_json

            def crash_on_state(path: Path, value: dict) -> None:
                if Path(path) == state_file:
                    raise RuntimeError("synthetic crash before state commit")
                original_write(path, value)

            with patch.object(
                app_module,
                "write_private_json",
                side_effect=crash_on_state,
            ), self.assertRaises(RuntimeError):
                app.collect_due()

            self.assertEqual(load_json(state_file), before)
            restarted = make_app(state_file, journal, FakeTelegram(), clock)
            self.assertTrue(restarted.collect_due())
            saved = load_json(state_file)
            self.assertEqual(len(NotificationState.from_dict(saved["notifications"]).items), 1)
            self.assertEqual(saved["semantic_reducer"]["sequence"], 1)

    def test_restart_after_enqueue_before_send_delivers_and_acks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            journal = root / "events.jsonl"
            journal.write_text("", encoding="utf-8")
            state_file = root / "state.json"
            write_private_json(state_file, initial_state())
            clock = FakeClock()
            first = make_app(state_file, journal, FakeTelegram(), clock)
            baseline(first)
            queue_attention_notification(first, journal, clock)
            clock.advance(COALESCE_WINDOW_SECONDS)

            client = FakeTelegram()
            restarted = make_app(state_file, journal, client, clock)
            self.assertTrue(restarted.deliver_pending_notification())
            self.assertEqual(len(client.messages), 1)
            saved = NotificationState.from_dict(load_json(state_file)["notifications"])
            self.assertEqual(saved.items, ())
            self.assertEqual(len(saved.acknowledgements), 1)

            after_ack = FakeTelegram()
            restarted_again = make_app(state_file, journal, after_ack, clock)
            self.assertFalse(restarted_again.deliver_pending_notification())
            self.assertEqual(after_ack.messages, [])

    def test_crash_after_send_before_ack_can_duplicate_but_never_false_ack(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            journal = root / "events.jsonl"
            journal.write_text("", encoding="utf-8")
            state_file = root / "state.json"
            write_private_json(state_file, initial_state())
            clock = FakeClock()
            client = FakeTelegram()
            app = make_app(state_file, journal, client, clock)
            baseline(app)
            queue_attention_notification(app, journal, clock)
            clock.advance(COALESCE_WINDOW_SECONDS)

            with patch.object(
                app,
                "_commit_notification_ack",
                side_effect=RuntimeError("synthetic crash after send"),
            ), self.assertRaises(RuntimeError):
                app.deliver_pending_notification()

            self.assertEqual(len(client.messages), 1)
            saved = NotificationState.from_dict(load_json(state_file)["notifications"])
            self.assertEqual(len(saved.items), 1)
            self.assertEqual(saved.acknowledgements, ())

            retry_client = FakeTelegram()
            restarted = make_app(state_file, journal, retry_client, clock)
            self.assertTrue(restarted.deliver_pending_notification())
            self.assertEqual(len(retry_client.messages), 1)
            saved = NotificationState.from_dict(load_json(state_file)["notifications"])
            self.assertEqual(saved.items, ())
            self.assertEqual(len(saved.acknowledgements), 1)

    def test_uncertain_delivery_survives_restart_and_observation_continues(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            journal = root / "events.jsonl"
            journal.write_text("", encoding="utf-8")
            state_file = root / "state.json"
            write_private_json(state_file, initial_state())
            clock = FakeClock()
            client = FakeTelegram(
                [TelegramUncertainError(method="sendMessage")]
            )
            app = make_app(state_file, journal, client, clock)
            baseline(app)
            queue_attention_notification(app, journal, clock)
            clock.advance(COALESCE_WINDOW_SECONDS)

            self.assertTrue(app.deliver_pending_notification())
            uncertain = NotificationState.from_dict(
                load_json(state_file)["notifications"]
            )
            self.assertEqual(uncertain.items[0].delivery_state, DeliveryState.UNCERTAIN)
            self.assertEqual(uncertain.items[0].attempts, 1)
            self.assertEqual(uncertain.acknowledgements, ())

            write_blocker_event(journal, sequence=2, resolved=True)
            clock.advance(5.0)
            app.run_once()
            saved = load_json(state_file)
            self.assertEqual(saved["semantic_reducer"]["sequence"], 2)
            self.assertEqual(
                len(NotificationState.from_dict(saved["notifications"]).items),
                2,
            )

            clock.advance(DEFAULT_RETRY_SECONDS)
            retry_client = FakeTelegram()
            restarted = make_app(state_file, journal, retry_client, clock)
            self.assertTrue(restarted.deliver_pending_notification())
            self.assertEqual(len(retry_client.messages), 1)

    def test_revoked_project_suppresses_queued_item_without_send_or_ack(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            journal = root / "events.jsonl"
            journal.write_text("", encoding="utf-8")
            state_file = root / "state.json"
            write_private_json(state_file, initial_state(notifications=queued_state(1)))
            clock = FakeClock()
            client = FakeTelegram()
            app = make_app(
                state_file,
                journal,
                client,
                clock,
                config=Config(projects=()),
            )
            clock.advance(COALESCE_WINDOW_SECONDS)

            self.assertTrue(app.deliver_pending_notification())
            self.assertEqual(client.messages, [])
            saved = NotificationState.from_dict(load_json(state_file)["notifications"])
            self.assertEqual(saved.items, ())
            self.assertEqual(saved.acknowledgements, ())
            self.assertEqual(saved.suppressed_count, 1)

    def test_repaired_pairing_generation_suppresses_old_recipient_queue(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            journal = root / "events.jsonl"
            journal.write_text("", encoding="utf-8")
            state_file = root / "state.json"
            raw = initial_state(notifications=queued_state(1, generation=1))
            raw["pairing_generation"] = 2
            raw["chat_id"] = 99
            raw["user_id"] = 88
            write_private_json(state_file, raw)
            clock = FakeClock()
            client = FakeTelegram()
            app = make_app(state_file, journal, client, clock)
            clock.advance(COALESCE_WINDOW_SECONDS)

            self.assertTrue(app.deliver_pending_notification())
            self.assertEqual(client.messages, [])
            saved = NotificationState.from_dict(load_json(state_file)["notifications"])
            self.assertEqual(saved.items, ())
            self.assertEqual(saved.suppressed_count, 1)

    def test_revoked_project_label_field_is_stripped_before_send(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            journal = root / "events.jsonl"
            journal.write_text("", encoding="utf-8")
            state_file = root / "state.json"
            raw = initial_state(notifications=queued_state(1))
            raw["disclosure_revision"] = 1
            raw["notification_allowed_fields"] = ["kind", "after"]
            write_private_json(state_file, raw)
            clock = FakeClock()
            client = FakeTelegram()
            app = make_app(state_file, journal, client, clock)
            clock.advance(COALESCE_WINDOW_SECONDS)

            self.assertTrue(app.deliver_pending_notification())
            self.assertEqual(len(client.messages), 1)
            message = client.messages[0][1]
            self.assertNotIn("Alpha", message)
            self.assertIn("This machine", message)

    def test_outbox_overflow_sets_loss_and_unhealthy_snapshot_marker(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            journal = root / "events.jsonl"
            journal.write_text("", encoding="utf-8")
            state_file = root / "state.json"
            write_private_json(
                state_file,
                initial_state(notifications=full_outbox_state(MAX_OUTBOX_ENTRIES)),
            )
            clock = FakeClock()
            app = make_app(state_file, journal, FakeTelegram(), clock)
            baseline(app)
            queue_attention_notification(app, journal, clock)

            saved = NotificationState.from_dict(load_json(state_file)["notifications"])
            self.assertEqual(len(saved.items), MAX_OUTBOX_ENTRIES)
            self.assertEqual(saved.loss_count, 1)
            snapshot = app.current_snapshot
            assert snapshot is not None
            health = {
                item.source_id: item.status for item in snapshot.source_health
            }
            self.assertIn("notifications:outbox", health)
            self.assertEqual(health["notifications:outbox"].value, "DEGRADED")
            self.assertIn(
                "notification_outbox_overflow",
                {error.code for error in snapshot.errors},
            )


if __name__ == "__main__":
    unittest.main()
