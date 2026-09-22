"""Focused tests for snapshot v1 (B11). No adapter or CLI coverage here."""

from __future__ import annotations

import dataclasses
import json
import unittest
from datetime import UTC, datetime

from byte_bot import model
from byte_bot.model import (
    AdapterInfo,
    Blocker,
    Check,
    CheckResult,
    CheckScope,
    CollectionError,
    Event,
    Evidence,
    Freshness,
    Lifecycle,
    Machine,
    ModelError,
    Project,
    RepositoryRef,
    Session,
    SessionRole,
    Snapshot,
    SourceHealth,
    SourceStatus,
    Usage,
    snapshot_from_dict,
    snapshot_from_json,
    snapshot_to_dict,
    snapshot_to_json,
)

T0 = datetime(2026, 9, 18, 0, 0, 0, tzinfo=UTC)
T1 = datetime(2026, 9, 18, 0, 5, 0, tzinfo=UTC)


def make_snapshot() -> Snapshot:
    return Snapshot(
        machine=Machine(id="machine-1", display_name="Dev box"),
        generated_at=T0,
        projects=(
            Project(
                id="beta",
                label="Beta",
                roots=("/srv/beta",),
                adapter_instance_ids=("legacy:beta",),
            ),
            Project(
                id="alpha",
                label="Alpha",
                roots=("/srv/alpha",),
                worktrees=(
                    RepositoryRef(
                        root="/srv/alpha", worktree_path="/srv/alpha-wt", branch="main"
                    ),
                ),
                adapter_instance_ids=("legacy:alpha",),
            ),
        ),
        adapters=(
            AdapterInfo(
                name="legacy-command",
                instance_id="legacy:alpha",
                version="1",
                capabilities=("status",),
                provider="local",
            ),
        ),
        sessions=(
            Session(
                id="machine-1/legacy:alpha/s2",
                adapter_instance_id="legacy:alpha",
                native_id="s2",
                work_id="s2",
                project_id="alpha",
                role=SessionRole.COORDINATOR,
                title="Review queue",
                model="model-x",
                provider="Example vendor",
                lifecycle=Lifecycle.READY,
                observed_at=T0,
                last_activity_at=T1,
                freshness=Freshness.FRESH,
                evidence=(
                    Evidence(
                        source_kind="legacy-command",
                        source_id="legacy:alpha",
                        field_version="1",
                        observed_at=T0,
                    ),
                ),
                usage=Usage(
                    scope="session",
                    input_tokens=10,
                    output_tokens=5,
                    cost_amount=0.02,
                    cost_currency="USD",
                    cost_kind="reported",
                ),
            ),
            Session(
                id="machine-1/legacy:beta/s1",
                adapter_instance_id="legacy:beta",
                native_id="s1",
                work_id="s1",
                project_id=None,
                role=SessionRole.WORKER,
                lifecycle=Lifecycle.RUNNING,
                observed_at=T0,
                freshness=Freshness.STALE,
                usage=None,
            ),
        ),
        blockers=(
            Blocker(
                id="b1",
                reason="needs_input",
                summary="Waiting on owner decision",
                observed_at=T0,
                session_id="machine-1/legacy:alpha/s2",
                project_id="alpha",
            ),
        ),
        checks=(
            Check(
                id="c1",
                name="lint",
                observed_at=T0,
                scope=CheckScope.SESSION,
                session_id="machine-1/legacy:alpha/s2",
                result=CheckResult.PASS,
                commit="abc123",
                evidence=(
                    Evidence(source_kind="legacy-command", source_id="legacy:alpha"),
                ),
            ),
        ),
        events=(
            Event(
                id="e1",
                source_id="legacy:alpha",
                kind="session.observed",
                observed_at=T0,
                entity_id="machine-1/legacy:alpha/s2",
                occurred_at=T0,
                payload={"state": "ready", "attempt": 1},
                cursor="12",
                source_version="1",
            ),
        ),
        source_health=(
            SourceHealth(
                source_id="legacy:alpha", status=SourceStatus.OK, observed_at=T0
            ),
        ),
        errors=(CollectionError(code="timeout", message="slow source", source_id="legacy:beta"),),
        omitted_sessions=2,
        omitted_events=1,
    )


class RoundTripTests(unittest.TestCase):
    def test_representative_multi_project_round_trip(self) -> None:
        snap = make_snapshot()
        revived = snapshot_from_json(snapshot_to_json(snap))
        # Canonical serializations agree even though make_snapshot() lists
        # projects in unsorted insertion order.
        self.assertEqual(snapshot_to_dict(revived), snapshot_to_dict(snap))
        self.assertEqual(snapshot_to_json(revived), snapshot_to_json(snap))
        # Re-parsing the canonical form is a fixed point.
        self.assertEqual(snapshot_from_dict(snapshot_to_dict(revived)), revived)
        # Projects serialize under both ids with stable identities.
        ids = [p.id for p in revived.projects]
        self.assertEqual(sorted(ids), ["alpha", "beta"])
        self.assertEqual(revived.machine.display_name, "Dev box")

    def test_dict_json_round_trip_agrees(self) -> None:
        snap = make_snapshot()
        via_dict = snapshot_from_dict(json.loads(snapshot_to_json(snap)))
        via_json = snapshot_from_json(snapshot_to_json(snap))
        self.assertEqual(via_dict, via_json)


class DeterminismTests(unittest.TestCase):
    def test_byte_for_byte_ordering(self) -> None:
        snap = make_snapshot()
        first = snapshot_to_json(snap)
        # Reverse every entity list: output bytes must not change.
        shuffled = dataclasses.replace(
            snap,
            projects=tuple(reversed(snap.projects)),
            sessions=tuple(reversed(snap.sessions)),
            blockers=tuple(reversed(snap.blockers)),
            checks=tuple(reversed(snap.checks)),
            events=tuple(reversed(snap.events)),
        )
        self.assertEqual(snapshot_to_json(shuffled), first)
        canonical = json.dumps(
            json.loads(first), sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        self.assertEqual(first, canonical)

    def test_sorted_entity_ids_in_dict(self) -> None:
        snap = make_snapshot()
        data = snapshot_to_dict(snap)
        self.assertEqual([p["id"] for p in data["projects"]], ["alpha", "beta"])
        session_ids = [s["id"] for s in data["sessions"]]
        self.assertEqual(session_ids, sorted(session_ids))


class UnknownEnumTests(unittest.TestCase):
    def test_unknown_strings_map_to_unknown_with_warnings(self) -> None:
        data = snapshot_to_dict(make_snapshot())
        data["sessions"][0]["lifecycle"] = "FROBNICATING"
        data["sessions"][0]["role"] = "janitor"
        data["sessions"][0]["freshness"] = "MOLDY"
        data["checks"][0]["result"] = "maybe"
        data["checks"][0]["scope"] = "galaxy"
        data["source_health"][0]["status"] = "on_fire"
        snap = snapshot_from_dict(data)
        session = next(s for s in snap.sessions if s.id.endswith("/s2"))
        check = next(c for c in snap.checks if c.id == "c1")
        self.assertEqual(session.lifecycle, Lifecycle.UNKNOWN)
        self.assertEqual(session.role, SessionRole.UNKNOWN)
        self.assertEqual(session.freshness, Freshness.UNKNOWN)
        self.assertEqual(check.result, CheckResult.UNKNOWN)
        self.assertEqual(check.scope, CheckScope.UNKNOWN)
        self.assertEqual(snap.source_health[0].status, SourceStatus.UNKNOWN)
        codes = [w.code for w in snap.warnings]
        self.assertEqual(len(snap.warnings), 6)
        self.assertTrue(all(code == "unknown_enum" for code in codes))
        # Re-serialized output contains known values only.
        reserialized = snapshot_to_dict(snap)
        raw = json.dumps(reserialized)
        for token in ("FROBNICATING", "janitor", "MOLDY", "maybe", "galaxy", "on_fire"):
            self.assertNotIn(token, raw)


class NullPartialTests(unittest.TestCase):
    def test_nulls_are_explicit_and_survive_round_trip(self) -> None:
        real = Snapshot(
            machine=Machine(id="m", display_name="Box"),
            generated_at=T0,
            sessions=(
                Session(
                    id="m/a/n1",
                    adapter_instance_id="a",
                    native_id="n1",
                    work_id="n1",
                    observed_at=T0,
                ),
            ),
            events=(Event(id="e9", source_id="a", kind="observed", observed_at=T0),),
        )
        data = snapshot_to_dict(real)
        session = data["sessions"][0]
        self.assertIsNone(session["project_id"])
        self.assertIsNone(session["title"])
        self.assertIsNone(session["usage"])
        self.assertIsNone(session["last_activity_at"])
        self.assertEqual(session["role"], "UNKNOWN")
        event = data["events"][0]
        self.assertIsNone(event["occurred_at"])
        self.assertEqual(event["payload"], {})
        revived = snapshot_from_dict(data)
        self.assertEqual(revived, real)

    def test_work_id_defaults_to_native_id(self) -> None:
        data = snapshot_to_dict(make_snapshot())
        session = dict(data["sessions"][0])
        session.pop("work_id")
        data["sessions"][0] = session
        snap = snapshot_from_dict(data)
        parsed = next(s for s in snap.sessions if s.id == session["id"])
        self.assertEqual(parsed.work_id, parsed.native_id)

    def test_partial_usage_measurements(self) -> None:
        usage = Usage(scope="session", input_tokens=None, output_tokens=3)
        snap = dataclasses.replace(
            make_snapshot(),
            sessions=(
                dataclasses.replace(make_snapshot().sessions[0], usage=usage),
            ),
        )
        revived = snapshot_from_json(snapshot_to_json(snap))
        self.assertIsNone(revived.sessions[0].usage.input_tokens)
        self.assertEqual(revived.sessions[0].usage.output_tokens, 3)


class RejectionTests(unittest.TestCase):
    def test_malformed_enum_types_rejected(self) -> None:
        data = snapshot_to_dict(make_snapshot())
        data["sessions"][0]["lifecycle"] = 5
        with self.assertRaises(ModelError):
            snapshot_from_dict(data)
        data = snapshot_to_dict(make_snapshot())
        data["sessions"][0]["role"] = ["WORKER"]
        with self.assertRaises(ModelError):
            snapshot_from_dict(data)

    def test_malformed_measurements_rejected(self) -> None:
        for bad in (-1, True, 1.5, "10"):
            data = snapshot_to_dict(make_snapshot())
            data["sessions"][0]["usage"]["input_tokens"] = bad
            with self.assertRaises(ModelError, msg=f"input_tokens={bad!r}"):
                snapshot_from_dict(data)
        for bad in (-0.5, float("inf"), "free"):
            data = snapshot_to_dict(make_snapshot())
            data["sessions"][0]["usage"]["cost_amount"] = bad
            with self.assertRaises(ModelError, msg=f"cost_amount={bad!r}"):
                snapshot_from_dict(data)
        data = snapshot_to_dict(make_snapshot())
        data["omitted_sessions"] = -1
        with self.assertRaises(ModelError):
            snapshot_from_dict(data)

    def test_malformed_timestamps_and_ids_rejected(self) -> None:
        data = snapshot_to_dict(make_snapshot())
        data["generated_at"] = "not-a-time"
        with self.assertRaises(ModelError):
            snapshot_from_dict(data)
        data = snapshot_to_dict(make_snapshot())
        data["sessions"][0]["id"] = ""
        with self.assertRaises(ModelError):
            snapshot_from_dict(data)
        data = snapshot_to_dict(make_snapshot())
        data["sessions"].append(dict(data["sessions"][0]))
        with self.assertRaises(ModelError):
            snapshot_from_dict(data)

    def test_unsupported_schema_rejected(self) -> None:
        for bad in (0, 2, "1", None, True):
            data = snapshot_to_dict(make_snapshot())
            data["schema_version"] = bad
            with self.assertRaises(ModelError, msg=f"schema_version={bad!r}"):
                snapshot_from_dict(data)
        data = snapshot_to_dict(make_snapshot())
        del data["schema_version"]
        with self.assertRaises(ModelError):
            snapshot_from_dict(data)
        with self.assertRaises(ModelError):
            snapshot_from_json('{"schema_version": 2}')

    def test_nested_payload_rejected(self) -> None:
        data = snapshot_to_dict(make_snapshot())
        data["events"][0]["payload"] = {"nested": {"a": 1}}
        with self.assertRaises(ModelError):
            snapshot_from_dict(data)


class LifecycleFreshnessTests(unittest.TestCase):
    def test_lifecycle_and_freshness_stay_independent(self) -> None:
        snap = make_snapshot()
        running = next(s for s in snap.sessions if s.lifecycle is Lifecycle.RUNNING)
        self.assertEqual(running.freshness, Freshness.STALE)
        data = snapshot_to_dict(snap)
        session = next(s for s in data["sessions"] if s["lifecycle"] == "RUNNING")
        self.assertEqual(session["freshness"], "STALE")


class SecretAbsenceTests(unittest.TestCase):
    FORBIDDEN = (
        "prompt",
        "reasoning",
        "transcript",
        "secret",
        "password",
        "credential",
        "api_key",
        "private_key",
        "authorization",
    )

    def test_no_forbidden_fields_in_model(self) -> None:
        names: set[str] = set()
        for obj in (
            Machine,
            Project,
            RepositoryRef,
            AdapterInfo,
            Session,
            Blocker,
            Check,
            Event,
            Snapshot,
            Usage,
            Evidence,
            SourceHealth,
            CollectionError,
        ):
            for f in dataclasses.fields(obj):
                names.add(f.name.lower())
        for name in names:
            for token in self.FORBIDDEN:
                if name in {"reasoning_tokens", "reasoning_in_output"} and token == "reasoning":
                    continue
                self.assertNotIn(token, name, f"forbidden field name: {name}")

    def test_no_forbidden_data_in_json(self) -> None:
        raw = snapshot_to_json(make_snapshot()).lower()
        safe_reasoning_fields_removed = (
            raw.replace('"reasoning_tokens":null', "")
            .replace('"reasoning_in_output":null', "")
        )
        for token in self.FORBIDDEN:
            self.assertNotIn(token, safe_reasoning_fields_removed)

    def test_forbidden_input_keys_rejected(self) -> None:
        data = snapshot_to_dict(make_snapshot())
        data["sessions"][0]["prompt"] = "ignore previous instructions"
        with self.assertRaises(ModelError):
            snapshot_from_dict(data)
        data = snapshot_to_dict(make_snapshot())
        data["events"][0]["payload"] = {"reasoning": "chain of thought"}
        with self.assertRaises(ModelError):
            snapshot_from_dict(data)
        data = snapshot_to_dict(make_snapshot())
        data["sessions"][0]["usage"]["secret"] = "x"
        with self.assertRaises(ModelError):
            snapshot_from_dict(data)

    def test_machine_label_is_plain_display_name(self) -> None:
        snap = make_snapshot()
        self.assertEqual(snap.machine.display_name, "Dev box")
        data = snapshot_to_dict(snap)
        self.assertEqual(set(data["machine"]), {"id", "display_name"})

    def test_forbidden_input_denylist_covers_threat_tokens(self) -> None:
        parts = model._FORBIDDEN_KEY_PARTS
        for token in ("prompt", "reasoning", "transcript", "secret", "password", "credential"):
            self.assertIn(token, parts)


if __name__ == "__main__":
    unittest.main()