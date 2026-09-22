"""B18 cached semantic Telegram queries and legacy disclosure tests."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from byte_bot.adapters.legacy import legacy_source_id
from byte_bot.app import (
    ByteApp,
    compatibility_path_for_state,
    snapshot_path_for_state,
)
from byte_bot.cli import _setup_legacy_consent_locked
from byte_bot.config import Config, ProjectConfig
from byte_bot.disclosure import (
    LegacyConsent,
    LegacySourceConsent,
    consent_path_for_state,
)
from byte_bot.mobile import (
    MOBILE_UTF16_LIMIT,
    CachedQueryVerb,
    clip_utf16,
    route_cached_query,
    utf16_units,
)
from byte_bot.model import (
    Blocker,
    Check,
    CheckResult,
    CheckScope,
    Event,
    Freshness,
    Lifecycle,
    Machine,
    Project,
    Session,
    Snapshot,
    SourceHealth,
    SourceStatus,
    snapshot_to_dict,
)
from byte_bot.storage import load_json, write_private_json

T0 = datetime(2026, 9, 18, 20, 0, 0, tzinfo=UTC)


class FakeTelegram:
    def __init__(self) -> None:
        self.messages: list[tuple[int, str]] = []
        self.navigation_messages: list[tuple[int, str]] = []
        self.callback_answers: list[tuple[str, str | None]] = []

    def send_message(self, chat_id: int, text: str) -> None:
        self.messages.append((chat_id, text))

    def send_navigation_message(self, chat_id: int, text: str) -> None:
        self.messages.append((chat_id, text))
        self.navigation_messages.append((chat_id, text))

    def answer_callback_query(
        self,
        callback_query_id: str,
        *,
        text: str | None = None,
    ) -> None:
        self.callback_answers.append((callback_query_id, text))


def paired_state(*, generation: int = 3, revision: int = 0) -> dict[str, object]:
    return {
        "schema": 1,
        "chat_id": 42,
        "user_id": 7,
        "pairing_generation": generation,
        "disclosure_revision": revision,
        "telegram_offset": 0,
        "journal_positions": {},
    }


def message(text: str, *, chat_id: int = 42, user_id: int = 7) -> dict[str, object]:
    return {
        "text": text,
        "chat": {"id": chat_id, "type": "private"},
        "from": {"id": user_id},
    }


def callback_query(
    data: object,
    *,
    query_id: str = "callback-1",
    chat_id: int = 42,
    user_id: int = 7,
) -> dict[str, object]:
    return {
        "id": query_id,
        "data": data,
        "from": {"id": user_id},
        "message": {
            "message_id": 99,
            "chat": {"id": chat_id, "type": "private"},
        },
    }


def semantic_snapshot(*, many_sessions: bool = False, old: bool = False) -> Snapshot:
    generated = T0 - timedelta(minutes=10) if old else T0
    sessions = [
        Session(
            id=f"session-{index}",
            adapter_instance_id="journal:journal-alpha",
            native_id=f"native-{index}",
            work_id=f"work-{index}",
            project_id="alpha",
            lifecycle=Lifecycle.READY if index % 2 else Lifecycle.RUNNING,
            freshness=Freshness.STALE if index == 0 else Freshness.FRESH,
            observed_at=T0 - timedelta(seconds=index),
            title=f"PRIVATE TITLE {index}",
            model="private-model-name",
        )
        for index in range(7 if many_sessions else 2)
    ]
    return Snapshot(
        machine=Machine(id="machine-1", display_name="Local machine"),
        generated_at=generated,
        projects=(
            Project(
                id="alpha",
                label="Alpha 😀",
                adapter_instance_ids=("journal:journal-alpha",),
            ),
        ),
        adapters=(),
        sessions=tuple(sessions),
        blockers=(
            Blocker(
                id="blocker-1",
                reason="PRIVATE_REASON",
                summary="PRIVATE BLOCKER SUMMARY",
                project_id="alpha",
                observed_at=T0,
            ),
            Blocker(
                id="blocker-2",
                reason="PRIVATE_RESOLVED_REASON",
                summary="PRIVATE RESOLVED SUMMARY",
                project_id="alpha",
                observed_at=T0 - timedelta(seconds=5),
                resolved_at=T0,
            ),
        ),
        checks=(
            Check(
                id="check-1",
                name="unit tests",
                project_id="alpha",
                scope=CheckScope.PROJECT,
                result=CheckResult.PASS,
                observed_at=T0,
            ),
            Check(
                id="check-2",
                name="lint",
                project_id="alpha",
                scope=CheckScope.PROJECT,
                result=CheckResult.FAIL,
                observed_at=T0 - timedelta(seconds=1),
            ),
        ),
        events=(
            Event(
                id="event-1",
                source_id="journal-alpha",
                kind="worker.updated",
                entity_id="PRIVATE_ENTITY_ID",
                observed_at=T0,
                payload={"note": "PRIVATE EVENT PAYLOAD"},
            ),
            Event(
                id="event-2",
                source_id="journal-alpha",
                kind="check.changed",
                observed_at=T0 - timedelta(seconds=1),
                payload={"detail": "PRIVATE DETAIL"},
            ),
        ),
        source_health=(
            SourceHealth(
                source_id="journal-alpha",
                status=SourceStatus.OK,
                detail="PRIVATE SOURCE DETAIL",
                observed_at=T0,
            ),
        ),
        omitted_sessions=2 if many_sessions else 0,
        omitted_events=3,
    )


def write_snapshot(state_file: Path, snapshot: Snapshot) -> None:
    write_private_json(snapshot_path_for_state(state_file), snapshot_to_dict(snapshot))


def write_compatibility(
    state_file: Path,
    *,
    entries: list[dict[str, object]],
) -> None:
    write_private_json(
        compatibility_path_for_state(state_file),
        {"schema": 1, "omitted": 0, "entries": entries},
    )


def compatibility_entry(
    *,
    source_id: str,
    view: str,
    text: str,
    collected_at: float = 1000.0,
    expires_at: float = 1100.0,
) -> dict[str, object]:
    return {
        "source_id": source_id,
        "view": view,
        "text": text,
        "collected_at": collected_at,
        "expires_at": expires_at,
        "sensitivity": "opaque",
    }


def build_app(
    state_file: Path,
    *,
    config: Config,
    now_epoch: float = 1050.0,
    now_utc: datetime = T0,
) -> tuple[ByteApp, FakeTelegram]:
    client = FakeTelegram()
    app = ByteApp(
        config,
        client,  # type: ignore[arg-type]
        state_file,
        clock=lambda: now_epoch,
        monotonic=lambda: now_epoch,
        sleep=lambda _: None,
        utcnow=lambda: now_utc,
    )
    return app, client


class PureMobileRendererTests(unittest.TestCase):
    def test_semantic_views_omit_private_fields_and_show_safe_fields(self) -> None:
        snapshot = semantic_snapshot()
        for verb in CachedQueryVerb:
            with self.subTest(verb=verb):
                result = route_cached_query(
                    snapshot,
                    verb=verb,
                    configured_project_ids=("alpha",),
                    project_id="alpha",
                    now=T0,
                )
                text = result.text
                self.assertIn("Alpha", text)
                self.assertNotIn("PRIVATE TITLE", text)
                self.assertNotIn("private-model-name", text)
                self.assertNotIn("PRIVATE BLOCKER", text)
                self.assertNotIn("PRIVATE_REASON", text)
                self.assertNotIn("PRIVATE EVENT PAYLOAD", text)
                self.assertNotIn("PRIVATE DETAIL", text)
                self.assertNotIn("PRIVATE_ENTITY_ID", text)
                self.assertNotIn("PRIVATE SOURCE DETAIL", text)
                self.assertNotIn("native-", text)
                self.assertNotIn("session-", text)
                self.assertNotIn("journal-alpha", text)

        checks = route_cached_query(
            snapshot,
            verb=CachedQueryVerb.CHECKS,
            configured_project_ids=("alpha",),
            project_id="alpha",
            now=T0,
        ).text
        self.assertIn("unit tests · PASS", checks)
        self.assertIn("lint · FAIL", checks)

        events = route_cached_query(
            snapshot,
            verb=CachedQueryVerb.EVENTS,
            configured_project_ids=("alpha",),
            project_id="alpha",
            now=T0,
        ).text
        self.assertIn("worker.updated", events)
        self.assertIn("check.changed", events)

    def test_mobile_copy_is_byte_forward_and_honest_without_activity_detail(self) -> None:
        base = semantic_snapshot()
        session = replace(
            base.sessions[0],
            adapter_instance_id="opencode-http:open-main",
            lifecycle=Lifecycle.RUNNING,
            freshness=Freshness.FRESH,
        )
        snapshot = replace(
            base,
            sessions=(session,),
            blockers=(),
            checks=(),
            events=(),
        )

        status = route_cached_query(
            snapshot,
            verb=CachedQueryVerb.STATUS,
            configured_project_ids=("alpha",),
            project_id="alpha",
            now=T0,
        ).text
        self.assertTrue(status.startswith("🐾 Byte · cached"))
        self.assertIn("🟢 Byte is watching the work.", status)

        agents = route_cached_query(
            snapshot,
            verb=CachedQueryVerb.AGENTS,
            configured_project_ids=("alpha",),
            project_id="alpha",
            now=T0,
        ).text
        self.assertIn("🟢 OpenCode session 1 · RUNNING · FRESH", agents)
        self.assertIn("↳ working · activity detail unavailable", agents)
        self.assertNotIn("PRIVATE TITLE", agents)
        self.assertNotIn("private-model-name", agents)

    def test_agents_show_only_bounded_typed_activity(self) -> None:
        snapshot = semantic_snapshot()
        activity = Event(
            id="activity-safe",
            source_id="journal-alpha",
            kind="session.activity",
            entity_id=snapshot.sessions[1].id,
            observed_at=T0 - timedelta(seconds=8),
            occurred_at=T0 - timedelta(seconds=8),
            payload={"kind": "tool", "label": "read", "state": "RUNNING"},
        )
        snapshot = replace(snapshot, events=(*snapshot.events, activity))

        agents = route_cached_query(
            snapshot,
            verb=CachedQueryVerb.AGENTS,
            configured_project_ids=("alpha",),
            project_id="alpha",
            now=T0,
        ).text
        self.assertIn("↳ read · RUNNING", agents)
        self.assertNotIn("PRIVATE", agents)

        stale = route_cached_query(
            snapshot,
            verb=CachedQueryVerb.AGENTS,
            configured_project_ids=("alpha",),
            project_id="alpha",
            now=T0 + timedelta(minutes=3),
        ).text
        self.assertIn("↳ read · STALE", stale)

    def test_agents_disclose_only_bounded_typed_tool_activity(self) -> None:
        snapshot = semantic_snapshot()
        session_id = snapshot.sessions[1].id
        safe = Event(
            id="activity-safe",
            source_id="journal-alpha",
            kind="session.activity",
            entity_id=session_id,
            observed_at=T0 - timedelta(seconds=4),
            payload={"kind": "tool", "label": "read", "state": "RUNNING"},
        )
        unsafe = Event(
            id="activity-unsafe",
            source_id="journal-alpha",
            kind="session.activity",
            entity_id=session_id,
            observed_at=T0 - timedelta(seconds=1),
            payload={
                "kind": "tool",
                "label": "shell",
                "state": "RUNNING",
                "arguments": "PRIVATE /home/example secret",
            },
        )
        snapshot = replace(snapshot, events=(unsafe, safe, *snapshot.events))

        agents = route_cached_query(
            snapshot,
            verb=CachedQueryVerb.AGENTS,
            configured_project_ids=("alpha",),
            project_id="alpha",
            now=T0,
        ).text

        self.assertIn("↳ read · RUNNING", agents)
        self.assertNotIn("shell", agents)
        self.assertNotIn("PRIVATE", agents)
        self.assertNotIn("/home/", agents)

    def test_agents_and_events_report_omitted_counts(self) -> None:
        snapshot = semantic_snapshot(many_sessions=True)
        agents = route_cached_query(
            snapshot,
            verb=CachedQueryVerb.AGENTS,
            configured_project_ids=("alpha",),
            project_id="alpha",
            now=T0,
        ).text
        self.assertIn("2 more cached session(s) for this project", agents)
        self.assertIn(
            "Snapshot omitted 2 additional session(s) overall.",
            agents,
        )

        events = route_cached_query(
            snapshot,
            verb=CachedQueryVerb.EVENTS,
            configured_project_ids=("alpha",),
            project_id="alpha",
            now=T0,
        ).text
        self.assertIn(
            "Snapshot omitted 3 additional event(s) overall.",
            events,
        )

    def test_old_snapshot_and_stale_worker_are_explicit(self) -> None:
        text = route_cached_query(
            semantic_snapshot(old=True),
            verb=CachedQueryVerb.STATUS,
            configured_project_ids=("alpha",),
            project_id="alpha",
            now=T0,
        ).text
        self.assertIn("older than 5 minutes", text)
        self.assertIn("stale observations", text)

    def test_missing_snapshot_and_unconfigured_project_fail_closed(self) -> None:
        missing = route_cached_query(
            None,
            verb=CachedQueryVerb.STATUS,
            configured_project_ids=("alpha",),
            project_id="alpha",
            now=T0,
        ).text
        self.assertIn("Cached snapshot unavailable", missing)

        unknown = route_cached_query(
            semantic_snapshot(),
            verb=CachedQueryVerb.STATUS,
            configured_project_ids=("alpha",),
            project_id="../../private",
            now=T0,
        ).text
        self.assertIn("Unknown project", unknown)

    def test_utf16_clip_is_emoji_safe_and_replaces_surrogates(self) -> None:
        raw = ("😀" * 3000) + "\ud800"
        clipped = clip_utf16(raw)
        self.assertLessEqual(utf16_units(clipped), MOBILE_UTF16_LIMIT)
        self.assertNotIn("\ud800", clipped)
        self.assertTrue(clipped.endswith("… truncated …"))
        clipped.encode("utf-16-le")

    def test_fake_second_transport_consumes_same_cached_event_view(self) -> None:
        snapshot = semantic_snapshot()
        result = route_cached_query(
            snapshot,
            verb=CachedQueryVerb.EVENTS,
            configured_project_ids=("alpha",),
            project_id="alpha",
            now=T0,
        )

        class FakeSecondTransport:
            def __init__(self) -> None:
                self.messages: list[str] = []

            def send(self, text: str) -> None:
                self.messages.append(text)

        transport = FakeSecondTransport()
        transport.send(result.text)
        self.assertEqual(transport.messages, [result.text])
        self.assertIn("worker.updated", transport.messages[0])


class TelegramCachedRoutingTests(unittest.TestCase):
    def test_semantic_remote_commands_never_execute_sources_or_read_journal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sentinel = root / "executed"
            journal = root / "events.log"
            journal.write_text("PRIVATE RAW JOURNAL\n", encoding="utf-8")
            state_file = root / "state.json"
            write_private_json(state_file, paired_state())
            write_snapshot(state_file, semantic_snapshot())
            project = ProjectConfig(
                "alpha",
                "Alpha",
                status_command=(
                    sys.executable,
                    "-c",
                    "from pathlib import Path; Path(sys.argv[1]).write_text('ran')",
                    str(sentinel),
                ),
                agents_command=(sys.executable, "-c", "print('PRIVATE AGENTS')"),
                journal=journal,
            )
            app, client = build_app(
                state_file,
                config=Config(projects=(project,)),
            )

            with (
                patch(
                    "byte_bot.app.run_command",
                    side_effect=AssertionError("remote command execution"),
                ),
                patch(
                    "byte_bot.app.blocker_lines",
                    side_effect=AssertionError("remote journal blocker read"),
                ),
                patch(
                    "byte_bot.app.tail_lines",
                    side_effect=AssertionError("remote journal tail read"),
                ),
            ):
                for command in (
                    "/status alpha",
                    "/agents alpha",
                    "/checks alpha",
                    "/blockers alpha",
                    "/events alpha",
                    "/log alpha",
                ):
                    app.handle_message(message(command))

            self.assertEqual(len(client.messages), 6)
            self.assertFalse(sentinel.exists())
            self.assertNotIn(
                "PRIVATE RAW JOURNAL",
                "\n".join(text for _, text in client.messages),
            )

    def test_fixed_navigation_callbacks_route_cached_only_and_ack(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sentinel = root / "executed"
            state_file = root / "state.json"
            write_private_json(state_file, paired_state())
            write_snapshot(state_file, semantic_snapshot())
            project = ProjectConfig(
                "alpha",
                "Alpha",
                status_command=(
                    sys.executable,
                    "-c",
                    "from pathlib import Path; Path(sys.argv[1]).write_text('ran')",
                    str(sentinel),
                ),
            )
            app, client = build_app(
                state_file,
                config=Config(projects=(project,)),
            )

            callbacks = (
                "bsb:v1:status",
                "bsb:v1:agents",
                "bsb:v1:blockers",
                "bsb:v1:checks",
                "bsb:v1:projects",
                "bsb:v1:events",
                "bsb:v1:refresh",
            )
            with patch(
                "byte_bot.app.run_command",
                side_effect=AssertionError("callback executed a source"),
            ):
                for index, data in enumerate(callbacks):
                    app.handle_callback_query(
                        callback_query(data, query_id=f"callback-{index}")
                    )

            self.assertFalse(sentinel.exists())
            self.assertEqual(len(client.navigation_messages), len(callbacks))
            self.assertEqual(
                client.callback_answers,
                [(f"callback-{index}", None) for index in range(len(callbacks))],
            )
            joined = "\n".join(text for _, text in client.navigation_messages)
            self.assertIn("· status", joined)
            self.assertIn("· agents", joined)
            self.assertIn("· blockers", joined)
            self.assertIn("· checks", joined)
            self.assertIn("· events", joined)
            self.assertIn("🐾 Byte · projects", joined)

    def test_forged_and_unknown_callbacks_cannot_select_inputs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.json"
            write_private_json(state_file, paired_state())
            write_snapshot(state_file, semantic_snapshot())
            app, client = build_app(
                state_file,
                config=Config(projects=(ProjectConfig("alpha", "Alpha"),)),
            )

            app.handle_callback_query(
                callback_query("bsb:v1:status", user_id=999, query_id="forged-user")
            )
            app.handle_callback_query(
                callback_query("bsb:v1:status", chat_id=999, query_id="forged-chat")
            )
            self.assertEqual(client.messages, [])
            self.assertEqual(client.callback_answers, [])

            for index, data in enumerate(
                (
                    "bsb:v1:status:alpha",
                    "/status alpha; rm -rf /",
                    "x" * 65,
                )
            ):
                app.handle_callback_query(
                    callback_query(data, query_id=f"unknown-{index}")
                )
            self.assertEqual(client.messages, [])
            self.assertEqual(
                client.callback_answers,
                [
                    (f"unknown-{index}", "Unsupported Byte navigation.")
                    for index in range(3)
                ],
            )

    def test_update_offset_suppresses_callback_replay(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.json"
            state = paired_state()
            state["telegram_offset"] = 10
            write_private_json(state_file, state)
            write_snapshot(state_file, semantic_snapshot())
            app, client = build_app(
                state_file,
                config=Config(projects=(ProjectConfig("alpha", "Alpha"),)),
            )

            app.handle_updates(
                [
                    {
                        "update_id": 9,
                        "callback_query": callback_query(
                            "bsb:v1:status",
                            query_id="old",
                        ),
                    },
                    {
                        "update_id": 10,
                        "callback_query": callback_query(
                            "bsb:v1:agents",
                            query_id="current",
                        ),
                    },
                    {
                        "update_id": 10,
                        "callback_query": callback_query(
                            "bsb:v1:checks",
                            query_id="duplicate",
                        ),
                    },
                ]
            )

            self.assertEqual(client.callback_answers, [("current", None)])
            self.assertEqual(len(client.navigation_messages), 1)
            self.assertIn("· agents", client.navigation_messages[0][1])
            self.assertEqual(app.state["telegram_offset"], 11)
            self.assertEqual(load_json(state_file)["telegram_offset"], 11)

    def test_wrong_sender_is_ignored_before_query_routing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.json"
            write_private_json(state_file, paired_state())
            write_snapshot(state_file, semantic_snapshot())
            app, client = build_app(
                state_file,
                config=Config(projects=(ProjectConfig("alpha", "Alpha"),)),
            )
            app.handle_message(message("/status alpha", user_id=999))
            self.assertEqual(client.messages, [])

    def test_unknown_selector_is_sanitized_and_does_not_become_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.json"
            write_private_json(state_file, paired_state())
            write_snapshot(state_file, semantic_snapshot())
            app, client = build_app(
                state_file,
                config=Config(projects=(ProjectConfig("alpha", "Alpha"),)),
            )
            app.handle_message(message("/status \x1b[31m../../private"))
            self.assertEqual(len(client.messages), 1)
            response = client.messages[0][1]
            self.assertIn("Unknown project", response)
            self.assertNotIn("\x1b", response)

    def test_missing_snapshot_returns_cached_unavailable_without_collection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.json"
            write_private_json(state_file, paired_state())
            project = ProjectConfig(
                "alpha",
                "Alpha",
                status_command=(sys.executable, "-c", "print('DO NOT RUN')"),
            )
            app, client = build_app(
                state_file,
                config=Config(projects=(project,)),
            )
            with patch(
                "byte_bot.app.run_command",
                side_effect=AssertionError("source command should not run"),
            ):
                app.handle_message(message("/status alpha"))
            self.assertIn("Cached snapshot unavailable", client.messages[0][1])

    def test_log_is_semantic_event_alias_not_raw_journal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            journal = root / "events.log"
            journal.write_text("PRIVATE RAW JOURNAL", encoding="utf-8")
            state_file = root / "state.json"
            write_private_json(state_file, paired_state())
            write_snapshot(state_file, semantic_snapshot())
            app, client = build_app(
                state_file,
                config=Config(
                    projects=(ProjectConfig("alpha", "Alpha", journal=journal),)
                ),
            )
            app.handle_message(message("/log alpha"))
            response = client.messages[0][1]
            self.assertIn("worker.updated", response)
            self.assertNotIn("PRIVATE RAW JOURNAL", response)


class LegacyDisclosureTests(unittest.TestCase):
    def _config(self, journal: Path | None = None) -> Config:
        return Config(
            projects=(
                ProjectConfig(
                    "alpha",
                    "Alpha",
                    status_command=(sys.executable, "-c", "print('LOCAL OPAQUE')"),
                    agents_command=(sys.executable, "-c", "print('LOCAL AGENTS')"),
                    journal=journal,
                ),
            )
        )

    def _write_consent(
        self,
        state_file: Path,
        *,
        generation: int = 3,
        revision: int = 2,
        opaque: bool = True,
        raw: bool = False,
    ) -> None:
        consent = LegacyConsent(
            destination_id="telegram:default",
            pairing_generation=generation,
            revision=revision,
            sources=(
                (
                    legacy_source_id("alpha"),
                    LegacySourceConsent(opaque_views=opaque),
                ),
                (
                    "journal-alpha",
                    LegacySourceConsent(raw_log=raw),
                ),
            ),
        )
        write_private_json(consent_path_for_state(state_file), consent.to_dict())

    def test_missing_consent_denies_opaque_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.json"
            write_private_json(state_file, paired_state(revision=2))
            write_compatibility(
                state_file,
                entries=[
                    compatibility_entry(
                        source_id=legacy_source_id("alpha"),
                        view="status",
                        text="PRIVATE OPAQUE CACHE",
                    )
                ],
            )
            app, client = build_app(
                state_file,
                config=self._config(),
            )
            app.handle_message(message("/legacy_status alpha"))
            self.assertIn("disabled", client.messages[0][1])
            self.assertNotIn("PRIVATE OPAQUE CACHE", client.messages[0][1])

    def test_generation_or_revision_mismatch_denies_consent(self) -> None:
        for generation, revision in ((2, 2), (3, 1)):
            with (
                self.subTest(generation=generation, revision=revision),
                tempfile.TemporaryDirectory() as tmp,
            ):
                state_file = Path(tmp) / "state.json"
                write_private_json(state_file, paired_state(revision=2))
                write_compatibility(
                    state_file,
                    entries=[
                        compatibility_entry(
                            source_id=legacy_source_id("alpha"),
                            view="status",
                            text="PRIVATE OPAQUE CACHE",
                        )
                    ],
                )
                self._write_consent(
                    state_file,
                    generation=generation,
                    revision=revision,
                )
                app, client = build_app(
                    state_file,
                    config=self._config(),
                )
                app.handle_message(message("/legacy_status alpha"))
                self.assertIn("disabled", client.messages[0][1])
                self.assertNotIn(
                    "PRIVATE OPAQUE CACHE",
                    client.messages[0][1],
                )

    def test_current_consent_allows_only_precollected_unexpired_view(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.json"
            write_private_json(state_file, paired_state(revision=2))
            write_compatibility(
                state_file,
                entries=[
                    compatibility_entry(
                        source_id=legacy_source_id("alpha"),
                        view="status",
                        text="PRIVATE OPAQUE CACHE",
                    )
                ],
            )
            self._write_consent(state_file)
            app, client = build_app(
                state_file,
                config=self._config(),
            )
            with patch(
                "byte_bot.app.run_command",
                side_effect=AssertionError("legacy remote fallback executed"),
            ):
                app.handle_message(message("/legacy_status alpha"))
            self.assertIn("PRIVATE OPAQUE CACHE", client.messages[0][1])

    def test_expired_cache_does_not_fallback_to_source(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.json"
            write_private_json(state_file, paired_state(revision=2))
            write_compatibility(
                state_file,
                entries=[
                    compatibility_entry(
                        source_id=legacy_source_id("alpha"),
                        view="status",
                        text="EXPIRED PRIVATE CACHE",
                        expires_at=1001.0,
                    )
                ],
            )
            self._write_consent(state_file)
            app, client = build_app(
                state_file,
                config=self._config(),
                now_epoch=1050.0,
            )
            with patch(
                "byte_bot.app.run_command",
                side_effect=AssertionError("expired cache fallback executed"),
            ):
                app.handle_message(message("/legacy_status alpha"))
            self.assertIn("unavailable or expired", client.messages[0][1])
            self.assertNotIn("EXPIRED PRIVATE CACHE", client.messages[0][1])

    def test_raw_log_requires_separate_raw_consent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            journal = root / "events.log"
            journal.write_text("LOCAL RAW", encoding="utf-8")
            state_file = root / "state.json"
            write_private_json(state_file, paired_state(revision=2))
            write_compatibility(
                state_file,
                entries=[
                    compatibility_entry(
                        source_id="journal-alpha",
                        view="journal",
                        text="PRIVATE RAW CACHE",
                    )
                ],
            )
            self._write_consent(state_file, raw=False)
            app, client = build_app(
                state_file,
                config=self._config(journal),
            )
            app.handle_message(message("/legacy_log alpha"))
            self.assertIn("disabled", client.messages[-1][1])

            self._write_consent(state_file, raw=True)
            app, client = build_app(
                state_file,
                config=self._config(journal),
            )
            with patch(
                "byte_bot.app.tail_lines",
                side_effect=AssertionError("raw fallback read journal"),
            ):
                app.handle_message(message("/legacy_log alpha"))
            self.assertIn("PRIVATE RAW CACHE", client.messages[-1][1])

    def test_invalid_sidecar_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.json"
            write_private_json(state_file, paired_state(revision=2))
            write_compatibility(
                state_file,
                entries=[
                    compatibility_entry(
                        source_id=legacy_source_id("alpha"),
                        view="status",
                        text="PRIVATE OPAQUE CACHE",
                    )
                ],
            )
            write_private_json(
                consent_path_for_state(state_file),
                {"schema": 1, "unexpected": True},
            )
            app, client = build_app(
                state_file,
                config=self._config(),
            )
            app.handle_message(message("/legacy_status alpha"))
            self.assertIn("disabled", client.messages[0][1])


class ConsentSetupTests(unittest.TestCase):
    def test_local_setup_confirmation_writes_generation_bound_sidecar(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            journal = root / "events.log"
            journal.write_text("", encoding="utf-8")
            config_file = root / "config.json"
            config_file.write_text(
                json.dumps(
                    {
                        "schema": 1,
                        "projects": [
                            {
                                "id": "alpha",
                                "name": "Alpha",
                                "status_command": ["echo", "status"],
                                "journal": str(journal),
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            state_file = root / "state.json"
            write_private_json(state_file, paired_state(generation=4, revision=2))

            with (
                patch(
                    "byte_bot.cli.bootstrap_config",
                    return_value=config_file,
                ),
                patch("byte_bot.cli.state_path", return_value=state_file),
                patch("builtins.input", return_value="YES"),
            ):
                result = _setup_legacy_consent_locked(
                    allow_legacy_opaque="alpha",
                    allow_legacy_raw="alpha",
                )

            self.assertEqual(result, 0)
            saved_state = load_json(state_file)
            self.assertEqual(saved_state["disclosure_revision"], 3)
            consent = LegacyConsent.from_dict(
                load_json(consent_path_for_state(state_file))
            )
            self.assertEqual(consent.pairing_generation, 4)
            self.assertEqual(consent.revision, 3)
            self.assertTrue(
                consent.source_map[legacy_source_id("alpha")].opaque_views
            )
            self.assertTrue(consent.source_map["journal-alpha"].raw_log)

    def test_declined_confirmation_does_not_create_sidecar_or_change_revision(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_file = root / "config.json"
            config_file.write_text(
                json.dumps(
                    {
                        "schema": 1,
                        "projects": [
                            {
                                "id": "alpha",
                                "status_command": ["echo", "status"],
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            state_file = root / "state.json"
            write_private_json(state_file, paired_state(revision=5))

            with (
                patch(
                    "byte_bot.cli.bootstrap_config",
                    return_value=config_file,
                ),
                patch("byte_bot.cli.state_path", return_value=state_file),
                patch("builtins.input", return_value="NO"),
            ):
                result = _setup_legacy_consent_locked(
                    allow_legacy_opaque="alpha",
                    allow_legacy_raw=None,
                )

            self.assertEqual(result, 2)
            self.assertFalse(consent_path_for_state(state_file).exists())
            self.assertEqual(load_json(state_file)["disclosure_revision"], 5)


if __name__ == "__main__":
    unittest.main()
