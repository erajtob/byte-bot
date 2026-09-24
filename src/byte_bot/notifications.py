"""Semantic notification eligibility plus bounded durable outbox state.

This module is deliberately pure: no filesystem, network, Telegram, source
parsing, or command execution. It stores only structured semantic transition
metadata suitable for later rendering and delivery.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any

from byte_bot.model import CheckResult, Lifecycle, SourceStatus
from byte_bot.state import Transition, TransitionKind

OUTBOX_SCHEMA = 1
MAX_OUTBOX_ENTRIES = 256
MAX_ACK_ENTRIES = 1000
MAX_FAILURE_ENTRIES = 64
MAX_EVENT_IDS_PER_ITEM = 64
COALESCE_WINDOW_SECONDS = 10.0
MIN_SEND_INTERVAL_SECONDS = 10.0
TRANSIENT_BASE_RETRY_SECONDS = 5.0
MAX_TRANSIENT_RETRY_SECONDS = 300.0
MAX_RATE_LIMIT_RETRY_SECONDS = 86_400.0
MAX_DELIVERY_ATTEMPTS = 10
MAX_ITEM_AGE_SECONDS = 86_400.0
FAILURE_RETENTION_SECONDS = 7 * 86_400.0
DEFAULT_RETRY_SECONDS = 30.0
TELEGRAM_DESTINATION_ID = "telegram:default"
SAFE_NOTIFICATION_FIELDS = frozenset(
    {"kind", "before", "after", "project_label"}
)


class NotificationCategory(StrEnum):
    WORKER = "worker"
    LIFECYCLE = "lifecycle"
    BLOCKER = "blocker"
    VERIFICATION = "verification"
    SOURCE_HEALTH = "source_health"


@dataclass(frozen=True)
class NotificationEligibility:
    eligible: bool
    category: NotificationCategory | None = None
    critical: bool = False


_NOTIFY_LIFECYCLES = frozenset(
    {Lifecycle.BLOCKED, Lifecycle.FAILED, Lifecycle.READY, Lifecycle.DONE}
)
_NOTIFY_CHECK_RESULTS = frozenset({CheckResult.FAIL})
_NOTIFY_SOURCE_HEALTH = frozenset({SourceStatus.DEGRADED, SourceStatus.ERROR})


def notification_eligibility(transition: Transition) -> NotificationEligibility:
    """Return policy eligibility without formatting, storage, or delivery."""

    if transition.kind in {
        TransitionKind.WORKER_STARTED,
        TransitionKind.WORKER_REPLACED,
    }:
        return NotificationEligibility(False)

    if transition.kind is TransitionKind.LIFECYCLE_CHANGED:
        try:
            lifecycle = Lifecycle(transition.after)
        except (TypeError, ValueError):
            return NotificationEligibility(False)
        if lifecycle in _NOTIFY_LIFECYCLES:
            return NotificationEligibility(True, NotificationCategory.LIFECYCLE)
        return NotificationEligibility(False)

    if transition.kind in {
        TransitionKind.BLOCKER_OPENED,
        TransitionKind.BLOCKER_RESOLVED,
    }:
        return NotificationEligibility(
            True,
            NotificationCategory.BLOCKER,
            critical=transition.kind is TransitionKind.BLOCKER_OPENED,
        )

    if transition.kind is TransitionKind.VERIFICATION_CHANGED:
        try:
            result = CheckResult(transition.after)
        except (TypeError, ValueError):
            return NotificationEligibility(False)
        if result in _NOTIFY_CHECK_RESULTS:
            return NotificationEligibility(True, NotificationCategory.VERIFICATION)
        return NotificationEligibility(False)

    if transition.kind is TransitionKind.SOURCE_HEALTH:
        try:
            status = SourceStatus(transition.after)
        except (TypeError, ValueError):
            return NotificationEligibility(False)
        if status in _NOTIFY_SOURCE_HEALTH:
            return NotificationEligibility(True, NotificationCategory.SOURCE_HEALTH)
        return NotificationEligibility(False)

    return NotificationEligibility(False)


def should_notify(transition: Transition) -> bool:
    return notification_eligibility(transition).eligible


def project_notification_transitions(
    transitions: tuple[Transition, ...],
    *,
    allowed_projects: frozenset[str],
    unassigned_project_id: str,
) -> tuple[Transition, ...]:
    """Project semantic transitions into the safe Telegram notification scope.

    Configured/allowlisted projects retain their project id. The synthetic local
    unassigned project is never remotely selectable; only intervention-worthy
    transitions are admitted and their project id is erased before queueing.

    If one observation reports both a session entering BLOCKED and an explicit
    blocker for that same session, keep the explicit blocker only. This avoids
    two pushes for one human intervention while preserving BLOCKED as a fallback
    for sources that do not emit blocker objects.
    """

    blocker_sessions = {
        transition.related_entity_id
        for transition in transitions
        if transition.kind is TransitionKind.BLOCKER_OPENED
        and transition.related_entity_id is not None
    }

    projected: list[Transition] = []
    for transition in transitions:
        if (
            transition.kind is TransitionKind.LIFECYCLE_CHANGED
            and transition.after == Lifecycle.BLOCKED.value
            and transition.entity_id in blocker_sessions
        ):
            continue

        if transition.project_id is None or transition.project_id in allowed_projects:
            projected.append(transition)
            continue

        if transition.project_id != unassigned_project_id:
            continue

        unassigned_intervention = (
            transition.kind
            in {
                TransitionKind.BLOCKER_OPENED,
                TransitionKind.BLOCKER_RESOLVED,
            }
            or (
                transition.kind is TransitionKind.LIFECYCLE_CHANGED
                and transition.after
                in {
                    Lifecycle.BLOCKED.value,
                    Lifecycle.FAILED.value,
                    Lifecycle.READY.value,
                }
            )
        )
        if unassigned_intervention:
            projected.append(replace(transition, project_id=None))

    return tuple(projected)


class DeliveryState(StrEnum):
    PENDING = "pending"
    UNCERTAIN = "uncertain"


@dataclass(frozen=True)
class NotificationItem:
    """One bounded, safe queued semantic transition."""

    id: str
    event_ids: tuple[str, ...]
    destination_id: str
    category: NotificationCategory
    created_at: datetime
    attempts: int
    next_attempt_at: datetime
    delivery_state: DeliveryState
    pairing_generation: int
    disclosure_revision: int
    project_id: str | None
    critical: bool
    payload: tuple[tuple[str, str], ...]
    coalesced_count: int = 1
    transition_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _check_text(self.id, "notification.id", max_len=128)
        _check_text(self.destination_id, "notification.destination_id", max_len=128)
        _check_time(self.created_at, "notification.created_at")
        _check_time(self.next_attempt_at, "notification.next_attempt_at")
        _check_nonnegative_int(self.attempts, "notification.attempts")
        _check_nonnegative_int(
            self.pairing_generation, "notification.pairing_generation"
        )
        _check_nonnegative_int(
            self.disclosure_revision, "notification.disclosure_revision"
        )
        if self.project_id is not None:
            _check_text(self.project_id, "notification.project_id", max_len=128)
        if not isinstance(self.critical, bool):
            raise ValueError("notification.critical must be boolean")
        _check_nonnegative_int(
            self.coalesced_count, "notification.coalesced_count"
        )
        if self.coalesced_count < 1:
            raise ValueError("notification.coalesced_count must be positive")
        if len(self.event_ids) > MAX_EVENT_IDS_PER_ITEM:
            raise ValueError("notification.event_ids exceeds bound")
        if len(self.transition_ids) > MAX_EVENT_IDS_PER_ITEM:
            raise ValueError("notification.transition_ids exceeds bound")
        for event_id in self.event_ids:
            _check_text(event_id, "notification.event_ids[]", max_len=512)
        for transition_id in self.transition_ids:
            _check_text(
                transition_id, "notification.transition_ids[]", max_len=128
            )
        seen: set[str] = set()
        for key, value in self.payload:
            if key not in SAFE_NOTIFICATION_FIELDS:
                raise ValueError("notification payload field is not allowlisted")
            if key in seen:
                raise ValueError("notification payload field duplicated")
            seen.add(key)
            _check_text(value, f"notification.payload.{key}", max_len=128)

    @property
    def payload_dict(self) -> dict[str, str]:
        return dict(self.payload)

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "event_ids": list(self.event_ids),
            "destination_id": self.destination_id,
            "category": self.category.value,
            "created_at": _format_time(self.created_at),
            "attempts": self.attempts,
            "next_attempt_at": _format_time(self.next_attempt_at),
            "delivery_state": self.delivery_state.value,
            "pairing_generation": self.pairing_generation,
            "disclosure_revision": self.disclosure_revision,
            "project_id": self.project_id,
            "critical": self.critical,
            "payload": self.payload_dict,
            "coalesced_count": self.coalesced_count,
            "transition_ids": list(self.transition_ids),
        }

    @classmethod
    def from_dict(cls, raw: object) -> NotificationItem:
        if not isinstance(raw, dict):
            raise ValueError("notification item must be an object")
        event_ids = raw.get("event_ids")
        if not isinstance(event_ids, list) or any(
            not isinstance(value, str) for value in event_ids
        ):
            raise ValueError("notification event_ids must be a string array")
        payload = raw.get("payload")
        if not isinstance(payload, dict):
            raise ValueError("notification payload must be an object")
        transition_ids_raw = raw.get("transition_ids", [])
        if not isinstance(transition_ids_raw, list) or any(
            not isinstance(value, str) for value in transition_ids_raw
        ):
            raise ValueError("notification transition_ids must be a string array")
        pairs: list[tuple[str, str]] = []
        for key, value in payload.items():
            if not isinstance(key, str) or not isinstance(value, str):
                raise ValueError("notification payload values must be strings")
            pairs.append((key, value))
        return cls(
            id=_required_text(raw, "id"),
            event_ids=tuple(event_ids),
            destination_id=_required_text(raw, "destination_id"),
            category=_required_enum(NotificationCategory, raw, "category"),
            created_at=_required_time(raw, "created_at"),
            attempts=_required_int(raw, "attempts"),
            next_attempt_at=_required_time(raw, "next_attempt_at"),
            delivery_state=_required_enum(DeliveryState, raw, "delivery_state"),
            pairing_generation=_required_int(raw, "pairing_generation"),
            disclosure_revision=_required_int(raw, "disclosure_revision"),
            project_id=_optional_text(raw, "project_id"),
            critical=_required_bool(raw, "critical"),
            payload=tuple(sorted(pairs)),
            coalesced_count=_optional_positive_int(raw, "coalesced_count", default=1),
            transition_ids=tuple(transition_ids_raw),
        )


@dataclass(frozen=True)
class NotificationAck:
    destination_id: str
    item_id: str
    acknowledged_at: datetime

    def __post_init__(self) -> None:
        _check_text(self.destination_id, "ack.destination_id", max_len=128)
        _check_text(self.item_id, "ack.item_id", max_len=128)
        _check_time(self.acknowledged_at, "ack.acknowledged_at")

    def to_dict(self) -> dict[str, object]:
        return {
            "destination_id": self.destination_id,
            "item_id": self.item_id,
            "acknowledged_at": _format_time(self.acknowledged_at),
        }

    @classmethod
    def from_dict(cls, raw: object) -> NotificationAck:
        if not isinstance(raw, dict):
            raise ValueError("notification ack must be an object")
        return cls(
            destination_id=_required_text(raw, "destination_id"),
            item_id=_required_text(raw, "item_id"),
            acknowledged_at=_required_time(raw, "acknowledged_at"),
        )


class NotificationFailureReason(StrEnum):
    PERMANENT = "permanent"
    ATTEMPT_LIMIT = "attempt_limit"
    AGE_EXPIRED = "age_expired"


@dataclass(frozen=True)
class NotificationFailure:
    item_id: str
    destination_id: str
    failed_at: datetime
    reason: NotificationFailureReason
    event_count: int

    def __post_init__(self) -> None:
        _check_text(self.item_id, "failure.item_id", max_len=128)
        _check_text(self.destination_id, "failure.destination_id", max_len=128)
        _check_time(self.failed_at, "failure.failed_at")
        _check_nonnegative_int(self.event_count, "failure.event_count")

    def to_dict(self) -> dict[str, object]:
        return {
            "item_id": self.item_id,
            "destination_id": self.destination_id,
            "failed_at": _format_time(self.failed_at),
            "reason": self.reason.value,
            "event_count": self.event_count,
        }

    @classmethod
    def from_dict(cls, raw: object) -> NotificationFailure:
        if not isinstance(raw, dict):
            raise ValueError("notification failure must be an object")
        return cls(
            item_id=_required_text(raw, "item_id"),
            destination_id=_required_text(raw, "destination_id"),
            failed_at=_required_time(raw, "failed_at"),
            reason=_required_enum(NotificationFailureReason, raw, "reason"),
            event_count=_required_int(raw, "event_count"),
        )


@dataclass(frozen=True)
class NotificationState:
    """Persistable bounded notification queue and delivery summaries."""

    items: tuple[NotificationItem, ...] = ()
    acknowledgements: tuple[NotificationAck, ...] = ()
    failures: tuple[NotificationFailure, ...] = ()
    next_send_at: datetime | None = None
    loss_count: int = 0
    suppressed_count: int = 0

    def __post_init__(self) -> None:
        if len(self.items) > MAX_OUTBOX_ENTRIES:
            raise ValueError("notification outbox exceeds bound")
        if len(self.acknowledgements) > MAX_ACK_ENTRIES:
            raise ValueError("notification acknowledgements exceed bound")
        if len(self.failures) > MAX_FAILURE_ENTRIES:
            raise ValueError("notification failure summaries exceed bound")
        if self.next_send_at is not None:
            _check_time(self.next_send_at, "notifications.next_send_at")
        _check_nonnegative_int(self.loss_count, "notifications.loss_count")
        _check_nonnegative_int(
            self.suppressed_count, "notifications.suppressed_count"
        )
        item_ids = [item.id for item in self.items]
        if len(item_ids) != len(set(item_ids)):
            raise ValueError("notification outbox contains duplicate ids")
        ack_keys = [
            (ack.destination_id, ack.item_id) for ack in self.acknowledgements
        ]
        if len(ack_keys) != len(set(ack_keys)):
            raise ValueError("notification acknowledgements contain duplicates")

    def to_dict(self) -> dict[str, object]:
        return {
            "schema": OUTBOX_SCHEMA,
            "items": [
                item.to_dict()
                for item in sorted(
                    self.items, key=lambda value: (value.created_at, value.id)
                )
            ],
            "acknowledgements": [
                ack.to_dict()
                for ack in sorted(
                    self.acknowledgements,
                    key=lambda value: (
                        value.acknowledged_at,
                        value.destination_id,
                        value.item_id,
                    ),
                )
            ],
            "failures": [
                failure.to_dict()
                for failure in sorted(
                    self.failures,
                    key=lambda value: (
                        value.failed_at,
                        value.destination_id,
                        value.item_id,
                    ),
                )
            ],
            "next_send_at": (
                None if self.next_send_at is None else _format_time(self.next_send_at)
            ),
            "loss_count": self.loss_count,
            "suppressed_count": self.suppressed_count,
        }

    @classmethod
    def from_dict(cls, raw: object) -> NotificationState:
        if raw is None:
            return cls()
        if not isinstance(raw, dict) or raw.get("schema") != OUTBOX_SCHEMA:
            raise ValueError("invalid notification state schema")
        items_raw = raw.get("items")
        acks_raw = raw.get("acknowledgements")
        failures_raw = raw.get("failures", [])
        if not isinstance(items_raw, list):
            raise ValueError("notification items must be an array")
        if not isinstance(acks_raw, list):
            raise ValueError("notification acknowledgements must be an array")
        if not isinstance(failures_raw, list):
            raise ValueError("notification failures must be an array")
        next_send_raw = raw.get("next_send_at")
        next_send_at = (
            None
            if next_send_raw is None
            else _parse_time(next_send_raw, "next_send_at")
        )
        loss_count = raw.get("loss_count")
        suppressed_count = raw.get("suppressed_count")
        _check_nonnegative_int(loss_count, "notifications.loss_count")
        _check_nonnegative_int(
            suppressed_count, "notifications.suppressed_count"
        )
        return cls(
            items=tuple(NotificationItem.from_dict(item) for item in items_raw),
            acknowledgements=tuple(
                NotificationAck.from_dict(item) for item in acks_raw
            ),
            failures=tuple(
                NotificationFailure.from_dict(item) for item in failures_raw
            ),
            next_send_at=next_send_at,
            loss_count=loss_count,
            suppressed_count=suppressed_count,
        )

    def is_acknowledged(self, destination_id: str, item_id: str) -> bool:
        return any(
            ack.destination_id == destination_id and ack.item_id == item_id
            for ack in self.acknowledgements
        )


@dataclass(frozen=True)
class EnqueueResult:
    state: NotificationState
    enqueued: int = 0
    lost: int = 0


def enqueue_transitions(
    state: NotificationState,
    transitions: tuple[Transition, ...],
    *,
    destination_id: str,
    pairing_generation: int,
    disclosure_revision: int,
    created_at: datetime,
    event_ids_by_entity: Mapping[str, tuple[str, ...]] | None = None,
    allowed_fields: frozenset[str] = SAFE_NOTIFICATION_FIELDS,
) -> EnqueueResult:
    """Append eligible transitions without exceeding the fixed outbox bound."""

    _check_text(destination_id, "destination_id", max_len=128)
    _check_nonnegative_int(pairing_generation, "pairing_generation")
    _check_nonnegative_int(disclosure_revision, "disclosure_revision")
    _check_time(created_at, "created_at")
    if not allowed_fields <= SAFE_NOTIFICATION_FIELDS:
        raise ValueError("allowed_fields contains unsupported notification field")
    event_map = event_ids_by_entity or {}

    items = list(state.items)
    known = {item.id for item in items}
    for existing in items:
        known.update(existing.transition_ids)
    enqueued = 0
    lost = 0

    for transition in transitions:
        eligibility = notification_eligibility(transition)
        if not eligibility.eligible or eligibility.category is None:
            continue
        item_id = transition.replay_key
        if item_id in known or state.is_acknowledged(destination_id, item_id):
            continue

        payload_values: dict[str, str] = {}
        if "kind" in allowed_fields:
            payload_values["kind"] = transition.kind.value
        if "before" in allowed_fields and transition.before is not None:
            payload_values["before"] = transition.before
        if "after" in allowed_fields and transition.after is not None:
            payload_values["after"] = transition.after
        if "project_label" in allowed_fields and transition.project_id is not None:
            payload_values["project_label"] = "included"

        raw_event_ids = tuple(event_map.get(transition.entity_id, ()))
        unique_event_ids = tuple(dict.fromkeys(raw_event_ids))
        if len(unique_event_ids) > MAX_EVENT_IDS_PER_ITEM:
            lost += len(unique_event_ids) - MAX_EVENT_IDS_PER_ITEM
        event_ids = unique_event_ids[:MAX_EVENT_IDS_PER_ITEM]
        coalesced = False
        if not eligibility.critical and transition.project_id is not None:
            for index in range(len(items) - 1, -1, -1):
                existing = items[index]
                if (
                    existing.critical
                    or existing.attempts != 0
                    or existing.delivery_state is not DeliveryState.PENDING
                    or existing.destination_id != destination_id
                    or existing.project_id != transition.project_id
                    or existing.pairing_generation != pairing_generation
                    or existing.disclosure_revision != disclosure_revision
                    or not 0.0
                    <= (created_at - existing.created_at).total_seconds()
                    <= COALESCE_WINDOW_SECONDS
                ):
                    continue
                merged_events = tuple(
                    dict.fromkeys((*existing.event_ids, *event_ids))
                )
                merged_transitions = tuple(
                    dict.fromkeys(
                        (
                            *(existing.transition_ids or (existing.id,)),
                            item_id,
                        )
                    )
                )
                if (
                    len(merged_events) > MAX_EVENT_IDS_PER_ITEM
                    or len(merged_transitions) > MAX_EVENT_IDS_PER_ITEM
                ):
                    continue
                items[index] = replace(
                    existing,
                    event_ids=merged_events,
                    transition_ids=merged_transitions,
                    coalesced_count=existing.coalesced_count + 1,
                )
                known.add(item_id)
                enqueued += 1
                coalesced = True
                break
        if coalesced:
            continue

        if len(items) >= MAX_OUTBOX_ENTRIES:
            lost += 1
            continue
        next_attempt_at = created_at
        if not eligibility.critical and transition.project_id is not None:
            next_attempt_at = created_at + timedelta(
                seconds=COALESCE_WINDOW_SECONDS
            )
        item = NotificationItem(
            id=item_id,
            event_ids=event_ids,
            destination_id=destination_id,
            category=eligibility.category,
            created_at=created_at,
            attempts=0,
            next_attempt_at=next_attempt_at,
            delivery_state=DeliveryState.PENDING,
            pairing_generation=pairing_generation,
            disclosure_revision=disclosure_revision,
            project_id=transition.project_id,
            critical=eligibility.critical,
            payload=tuple(sorted(payload_values.items())),
            transition_ids=(item_id,),
        )
        items.append(item)
        known.add(item_id)
        enqueued += 1

    return EnqueueResult(
        state=replace(
            state,
            items=tuple(items),
            loss_count=state.loss_count + lost,
        ),
        enqueued=enqueued,
        lost=lost,
    )


def next_due_notification(
    state: NotificationState,
    now: datetime,
) -> NotificationItem | None:
    _check_time(now, "now")
    if state.next_send_at is not None and state.next_send_at > now:
        return None
    due = [item for item in state.items if item.next_attempt_at <= now]
    if not due:
        return None
    return min(
        due,
        key=lambda item: (
            not item.critical,
            item.next_attempt_at,
            item.created_at,
            item.id,
        ),
    )


def seconds_until_notification(
    state: NotificationState,
    now: datetime,
) -> float | None:
    _check_time(now, "now")
    if not state.items:
        return None
    deadlines = []
    for item in state.items:
        deadline = item.next_attempt_at
        if state.next_send_at is not None and state.next_send_at > deadline:
            deadline = state.next_send_at
        deadlines.append(deadline)
    return max(0.0, (min(deadlines) - now).total_seconds())


def acknowledge_notification(
    state: NotificationState,
    item: NotificationItem,
    *,
    acknowledged_at: datetime,
) -> NotificationState:
    """Remove one queued item and record a destination-scoped success ack."""

    _check_time(acknowledged_at, "acknowledged_at")
    remaining = tuple(value for value in state.items if value.id != item.id)
    acks = [
        ack
        for ack in state.acknowledgements
        if not (
            ack.destination_id == item.destination_id and ack.item_id == item.id
        )
    ]
    acks.append(
        NotificationAck(
            destination_id=item.destination_id,
            item_id=item.id,
            acknowledged_at=acknowledged_at,
        )
    )
    acks = sorted(
        acks,
        key=lambda value: (
            value.acknowledged_at,
            value.destination_id,
            value.item_id,
        ),
    )[-MAX_ACK_ENTRIES:]
    return replace(
        state,
        items=remaining,
        acknowledgements=tuple(acks),
        next_send_at=acknowledged_at
        + timedelta(seconds=MIN_SEND_INTERVAL_SECONDS),
    )


def mark_notification_attempt(
    state: NotificationState,
    item: NotificationItem,
    *,
    attempted_at: datetime,
    uncertain: bool,
    retry_seconds: float = DEFAULT_RETRY_SECONDS,
) -> NotificationState:
    """Persist an unsuccessful or uncertain attempt without false acknowledgement."""

    _check_time(attempted_at, "attempted_at")
    delay = _positive_finite(retry_seconds, "retry_seconds")
    retry_at = attempted_at + timedelta(seconds=delay)
    updated = replace(
        item,
        attempts=item.attempts + 1,
        next_attempt_at=retry_at,
        delivery_state=(
            DeliveryState.UNCERTAIN if uncertain else DeliveryState.PENDING
        ),
    )
    replaced_state = _replace_item(state, updated)
    rate_gate = attempted_at + timedelta(seconds=MIN_SEND_INTERVAL_SECONDS)
    gated_retry_at = max(retry_at, rate_gate)
    next_send_at = replaced_state.next_send_at
    if next_send_at is None or gated_retry_at > next_send_at:
        next_send_at = gated_retry_at
    return replace(replaced_state, next_send_at=next_send_at)


def transient_retry_seconds(item: NotificationItem) -> float:
    """Deterministic exponential backoff with bounded restart-stable jitter."""

    exponent = min(item.attempts, 16)
    base = min(
        TRANSIENT_BASE_RETRY_SECONDS * (2**exponent),
        MAX_TRANSIENT_RETRY_SECONDS,
    )
    digest = sum(item.id.encode("utf-8")) % 1000
    jitter_factor = 0.8 + (digest / 999.0) * 0.4
    return min(MAX_TRANSIENT_RETRY_SECONDS, base * jitter_factor)


def rate_limit_retry_seconds(retry_after: int | None) -> float:
    """Honor server retry_after within the pending-item age bound."""

    if retry_after is None:
        return TRANSIENT_BASE_RETRY_SECONDS
    if isinstance(retry_after, bool) or not isinstance(retry_after, int):
        return TRANSIENT_BASE_RETRY_SECONDS
    return min(
        MAX_RATE_LIMIT_RETRY_SECONDS,
        max(1.0, float(retry_after)),
    )


def fail_notification(
    state: NotificationState,
    item: NotificationItem,
    *,
    failed_at: datetime,
    reason: NotificationFailureReason,
    pause_seconds: float | None = None,
) -> NotificationState:
    """Remove one pending item without acknowledging it and retain a bounded summary."""

    _check_time(failed_at, "failed_at")
    remaining = tuple(value for value in state.items if value.id != item.id)
    failures = [
        failure
        for failure in state.failures
        if not (
            failure.destination_id == item.destination_id
            and failure.item_id == item.id
        )
    ]
    failures.append(
        NotificationFailure(
            item_id=item.id,
            destination_id=item.destination_id,
            failed_at=failed_at,
            reason=reason,
            event_count=max(item.coalesced_count, len(item.event_ids), 1),
        )
    )
    failures = sorted(
        failures,
        key=lambda value: (
            value.failed_at,
            value.destination_id,
            value.item_id,
        ),
    )[-MAX_FAILURE_ENTRIES:]
    next_send_at = state.next_send_at
    if pause_seconds is not None:
        delay = _positive_finite(pause_seconds, "pause_seconds")
        paused_until = failed_at + timedelta(seconds=delay)
        if next_send_at is None or paused_until > next_send_at:
            next_send_at = paused_until
    return replace(
        state,
        items=remaining,
        failures=tuple(failures),
        next_send_at=next_send_at,
    )


def schedule_notification_retry(
    state: NotificationState,
    item: NotificationItem,
    *,
    attempted_at: datetime,
    uncertain: bool,
    rate_limited: bool = False,
    retry_after: int | None = None,
) -> NotificationState:
    """Schedule a bounded retry or convert exhausted/aged work to a failure summary."""

    _check_time(attempted_at, "attempted_at")
    age = max(0.0, (attempted_at - item.created_at).total_seconds())
    if age >= MAX_ITEM_AGE_SECONDS:
        return fail_notification(
            state,
            item,
            failed_at=attempted_at,
            reason=NotificationFailureReason.AGE_EXPIRED,
        )
    if item.attempts + 1 >= MAX_DELIVERY_ATTEMPTS:
        return fail_notification(
            state,
            item,
            failed_at=attempted_at,
            reason=NotificationFailureReason.ATTEMPT_LIMIT,
        )
    delay = (
        rate_limit_retry_seconds(retry_after)
        if rate_limited
        else transient_retry_seconds(item)
    )
    remaining_age = MAX_ITEM_AGE_SECONDS - age
    delay = min(delay, max(1.0, remaining_age))
    return mark_notification_attempt(
        state,
        item,
        attempted_at=attempted_at,
        uncertain=uncertain,
        retry_seconds=delay,
    )


def prune_notification_state(
    state: NotificationState,
    now: datetime,
) -> NotificationState:
    """Expire old/exhausted pending items into bounded local failure summaries."""

    _check_time(now, "now")
    retained_failures = tuple(
        failure
        for failure in state.failures
        if max(0.0, (now - failure.failed_at).total_seconds())
        < FAILURE_RETENTION_SECONDS
    )
    current = (
        state
        if retained_failures == state.failures
        else replace(state, failures=retained_failures)
    )
    for item in tuple(current.items):
        age = max(0.0, (now - item.created_at).total_seconds())
        if item.attempts >= MAX_DELIVERY_ATTEMPTS:
            current = fail_notification(
                current,
                item,
                failed_at=now,
                reason=NotificationFailureReason.ATTEMPT_LIMIT,
            )
        elif age >= MAX_ITEM_AGE_SECONDS:
            current = fail_notification(
                current,
                item,
                failed_at=now,
                reason=NotificationFailureReason.AGE_EXPIRED,
            )
    if current.next_send_at is not None and current.next_send_at <= now:
        current = replace(current, next_send_at=None)
    return current


@dataclass(frozen=True)
class DeliveryAuthorization:
    destination_id: str
    pairing_generation: int
    disclosure_revision: int
    active: bool
    allowed_projects: frozenset[str]
    allowed_fields: frozenset[str] = SAFE_NOTIFICATION_FIELDS

    def __post_init__(self) -> None:
        _check_text(self.destination_id, "authorization.destination_id", max_len=128)
        _check_nonnegative_int(
            self.pairing_generation, "authorization.pairing_generation"
        )
        _check_nonnegative_int(
            self.disclosure_revision, "authorization.disclosure_revision"
        )
        if not isinstance(self.active, bool):
            raise ValueError("authorization.active must be boolean")
        if any(
            not isinstance(value, str) or not value for value in self.allowed_projects
        ):
            raise ValueError("authorization allowed_projects must contain ids")
        if not self.allowed_fields <= SAFE_NOTIFICATION_FIELDS:
            raise ValueError("authorization allowed_fields contains unsupported field")


class ReauthorizationAction(StrEnum):
    SEND = "send"
    SUPPRESS = "suppress"


@dataclass(frozen=True)
class ReauthorizationResult:
    action: ReauthorizationAction
    item: NotificationItem | None = None
    reason: str | None = None


def reauthorize_notification(
    item: NotificationItem,
    authorization: DeliveryAuthorization,
) -> ReauthorizationResult:
    """Reauthorize immediately before send and monotonically restrict payload."""

    if not authorization.active:
        return ReauthorizationResult(
            ReauthorizationAction.SUPPRESS, reason="destination_inactive"
        )
    if item.destination_id != authorization.destination_id:
        return ReauthorizationResult(
            ReauthorizationAction.SUPPRESS, reason="destination_changed"
        )
    if item.pairing_generation != authorization.pairing_generation:
        return ReauthorizationResult(
            ReauthorizationAction.SUPPRESS, reason="pairing_generation_changed"
        )
    if (
        item.project_id is not None
        and item.project_id not in authorization.allowed_projects
    ):
        return ReauthorizationResult(
            ReauthorizationAction.SUPPRESS, reason="project_revoked"
        )
    if authorization.disclosure_revision < item.disclosure_revision:
        return ReauthorizationResult(
            ReauthorizationAction.SUPPRESS, reason="disclosure_revision_rollback"
        )

    if item.category is NotificationCategory.WORKER:
        return ReauthorizationResult(
            ReauthorizationAction.SUPPRESS, reason="notification_policy_changed"
        )
    if (
        item.category is NotificationCategory.VERIFICATION
        and item.payload_dict.get("after") != CheckResult.FAIL.value
    ):
        return ReauthorizationResult(
            ReauthorizationAction.SUPPRESS, reason="notification_policy_changed"
        )

    payload = tuple(
        (key, value)
        for key, value in item.payload
        if key in authorization.allowed_fields
    )
    projected = replace(
        item,
        disclosure_revision=authorization.disclosure_revision,
        payload=payload,
    )
    return ReauthorizationResult(ReauthorizationAction.SEND, item=projected)


def suppress_notification(
    state: NotificationState,
    item_id: str,
) -> NotificationState:
    remaining = tuple(item for item in state.items if item.id != item_id)
    removed = len(remaining) != len(state.items)
    return replace(
        state,
        items=remaining,
        suppressed_count=state.suppressed_count + (1 if removed else 0),
    )


def replace_notification(
    state: NotificationState,
    item: NotificationItem,
) -> NotificationState:
    return _replace_item(state, item)


def _notification_headline(item: NotificationItem) -> str:
    payload = item.payload_dict
    after = payload.get("after")
    kind = payload.get("kind")

    if item.category is NotificationCategory.BLOCKER:
        if kind == TransitionKind.BLOCKER_RESOLVED.value:
            return (
                "✅ Unassigned blocker cleared"
                if item.project_id is None
                else "✅ Blocker cleared"
            )
        return (
            "🚨 Unassigned agent needs you"
            if item.project_id is None
            else "🚨 Byte needs you"
        )
    if item.category is NotificationCategory.LIFECYCLE:
        if item.project_id is None:
            return {
                Lifecycle.READY.value: "🟣 Unassigned agent needs you",
                Lifecycle.BLOCKED.value: "🚨 Unassigned agent needs you",
                Lifecycle.FAILED.value: "🔴 Unassigned agent failed",
            }.get(after, "🐾 Agent update")
        return {
            Lifecycle.READY.value: "🟣 Byte needs you",
            Lifecycle.BLOCKED.value: "🚨 Byte needs you",
            Lifecycle.FAILED.value: "🔴 Agent failed",
            Lifecycle.DONE.value: "✅ Work finished",
        }.get(after, "🐾 Agent update")
    if item.category is NotificationCategory.VERIFICATION:
        return {
            CheckResult.FAIL.value: "🔴 Check failed",
            CheckResult.PASS.value: "✅ Check passed",
            CheckResult.PENDING.value: "🧪 Check running",
        }.get(after, "🧪 Check update")
    if item.category is NotificationCategory.SOURCE_HEALTH:
        return "⚠️ Source needs attention"
    if item.category is NotificationCategory.WORKER:
        return "🟢 Agent started"
    return "🐾 Byte update"


def render_notification(item: NotificationItem, project_label: str | None) -> str:
    """Render only allowlisted semantic fields; never raw source text."""

    payload = item.payload_dict
    label = (
        project_label
        if project_label is not None and "project_label" in payload
        else "This machine"
    )
    if item.coalesced_count > 1:
        lines = [
            f"🐾 Byte · {label}",
            f"📌 {item.coalesced_count} semantic changes",
            "Open /status for the latest cached view.",
        ]
    else:
        headline = _notification_headline(item)
        after = payload.get("after")
        lines = [f"🐾 Byte · {label}", headline]
        if after is not None:
            lines.append(f"State: {after}")
    if item.delivery_state is DeliveryState.UNCERTAIN:
        lines.append("⚠️ Previous delivery was uncertain; this may be a duplicate.")
    return "\n".join(lines)


def _replace_item(
    state: NotificationState,
    updated: NotificationItem,
) -> NotificationState:
    found = False
    items: list[NotificationItem] = []
    for item in state.items:
        if item.id == updated.id:
            items.append(updated)
            found = True
        else:
            items.append(item)
    if not found:
        raise ValueError("notification item not present in outbox")
    return replace(state, items=tuple(items))


def _check_text(value: object, path: str, *, max_len: int) -> None:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{path} must be a non-empty string")
    if len(value) > max_len:
        raise ValueError(f"{path} exceeds bound")
    if any(ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError(f"{path} contains control characters")


def _check_nonnegative_int(value: object, path: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{path} must be a non-negative integer")


def _check_time(value: object, path: str) -> None:
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise ValueError(f"{path} must be timezone-aware")
    if value.utcoffset() != UTC.utcoffset(value):
        raise ValueError(f"{path} must use UTC")


def _positive_finite(value: object, path: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{path} must be a positive finite number")
    parsed = float(value)
    if not math.isfinite(parsed) or parsed <= 0:
        raise ValueError(f"{path} must be a positive finite number")
    return parsed


def _format_time(value: datetime) -> str:
    _check_time(value, "timestamp")
    return value.isoformat(timespec="microseconds").replace("+00:00", "Z")


def _parse_time(value: object, path: str) -> datetime:
    if not isinstance(value, str) or not value.endswith("Z"):
        raise ValueError(f"{path} must be a UTC RFC3339 timestamp")
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError as exc:
        raise ValueError(f"{path} must be a UTC RFC3339 timestamp") from exc
    _check_time(parsed, path)
    return parsed


def _required_text(raw: Mapping[str, Any], key: str) -> str:
    value = raw.get(key)
    _check_text(value, key, max_len=256)
    assert isinstance(value, str)
    return value


def _optional_text(raw: Mapping[str, Any], key: str) -> str | None:
    value = raw.get(key)
    if value is None:
        return None
    _check_text(value, key, max_len=256)
    assert isinstance(value, str)
    return value


def _required_int(raw: Mapping[str, Any], key: str) -> int:
    value = raw.get(key)
    _check_nonnegative_int(value, key)
    assert isinstance(value, int) and not isinstance(value, bool)
    return value


def _optional_positive_int(
    raw: Mapping[str, Any],
    key: str,
    *,
    default: int,
) -> int:
    if key not in raw:
        return default
    value = _required_int(raw, key)
    if value < 1:
        raise ValueError(f"{key} must be positive")
    return value


def _required_bool(raw: Mapping[str, Any], key: str) -> bool:
    value = raw.get(key)
    if not isinstance(value, bool):
        raise ValueError(f"{key} must be boolean")
    return value


def _required_time(raw: Mapping[str, Any], key: str) -> datetime:
    return _parse_time(raw.get(key), key)


def _required_enum(enum_type: Any, raw: Mapping[str, Any], key: str) -> Any:
    value = raw.get(key)
    if not isinstance(value, str):
        raise ValueError(f"{key} must be a string")
    try:
        return enum_type(value)
    except ValueError as exc:
        raise ValueError(f"{key} has unsupported value") from exc
