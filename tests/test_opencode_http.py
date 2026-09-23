"""OpenCode HTTP adapter contract tests."""

from __future__ import annotations

import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from byte_bot.adapters.opencode_http import (
    _MAX_USAGE_SESSIONS,
    ACTIVE_PATH,
    ADAPTER_NAME,
    API_HEALTH_PATH,
    FORM_SUFFIX,
    GLOBAL_HEALTH_PATH,
    INFO_PATH,
    MAX_ACTIVITY_RESPONSE_BYTES,
    MAX_RESPONSE_BYTES,
    MESSAGE_SUFFIX,
    PERMISSION_SUFFIX,
    SESSION_LIST_PATH,
    V1_QUESTION_PATH,
    V1_SESSION_PATH_PREFIX,
    V1_STATUS_PATH,
    OpenCodeObservation,
    _http_get_json,
    _OpenCodeFailure,
    normalize_loopback_origin,
    observe_opencode,
)
from byte_bot.app import ByteApp
from byte_bot.config import (
    Config,
    ProjectConfig,
    SourceConfig,
    TransportConfig,
    parse_config,
)
from byte_bot.mobile import CachedQueryVerb, route_cached_query
from byte_bot.model import (
    Blocker,
    Event,
    Evidence,
    Freshness,
    Lifecycle,
    Machine,
    Session,
    Snapshot,
    SourceHealth,
    SourceStatus,
)
from byte_bot.notifications import render_notification
from byte_bot.presentation import ByteMood, build_byte_state, build_dashboard_model

T0 = datetime(2026, 9, 18, 23, 0, 0, tzinfo=UTC)
ORIGIN = "http://127.0.0.1:49375"
TEST_VERSION = "2.0.7"
SESSION_ID = "ses-example"


def session_metadata(
    session_id: str = SESSION_ID,
    *,
    model: str | None = "muse-spark-1.3-contributor-free",
    provider: str = "opencode",
    input_tokens: int = 12_000,
    output_tokens: int = 2_000,
    reasoning_tokens: int = 500,
    cache_read_tokens: int = 4_000,
    cache_write_tokens: int = 250,
    cost: float = 0.0,
    directory: str = "/workspace/project-fixture",
    upstream_project_id: str = "project-fixture",
) -> dict[str, object]:
    data: dict[str, object] = {
        "id": session_id,
        "projectID": upstream_project_id,
        "cost": cost,
        "tokens": {
            "input": input_tokens,
            "output": output_tokens,
            "reasoning": reasoning_tokens,
            "cache": {"read": cache_read_tokens, "write": cache_write_tokens},
        },
        "time": {"created": 1, "updated": 2},
        "location": {"directory": directory},
    }
    if model is not None:
        data["model"] = {"id": model, "providerID": provider}
    return {"data": data}


class FakeClock:
    def __init__(self) -> None:
        self.seconds = 0.0

    def monotonic(self) -> float:
        return self.seconds

    def utcnow(self) -> datetime:
        return T0 + timedelta(seconds=self.seconds)

    def advance(self, seconds: float) -> None:
        self.seconds += seconds


class FakeHTTPResponse:
    def __init__(
        self,
        *,
        status: int = 200,
        chunks: list[bytes] | None = None,
        headers: dict[str, str] | None = None,
        read_error: BaseException | None = None,
        on_read=None,  # type: ignore[no-untyped-def]
    ) -> None:
        self.status = status
        self._chunks = list(chunks or [])
        self._headers = headers or {}
        self._read_error = read_error
        self._on_read = on_read

    def getheader(self, name: str) -> str | None:
        return self._headers.get(name)

    def read1(self, amount: int) -> bytes:
        if self._on_read is not None:
            self._on_read()
        if self._read_error is not None:
            raise self._read_error
        if not self._chunks:
            return b""
        chunk = self._chunks.pop(0)
        if len(chunk) <= amount:
            return chunk
        self._chunks.insert(0, chunk[amount:])
        return chunk[:amount]


class FakeHTTPConnection:
    def __init__(
        self,
        response: FakeHTTPResponse | None = None,
        *,
        connect_error: BaseException | None = None,
    ) -> None:
        self.response = response
        self.connect_error = connect_error
        self.sock = None
        self.requests: list[tuple[str, str, dict[str, str]]] = []
        self.closed = False

    def connect(self) -> None:
        if self.connect_error is not None:
            raise self.connect_error

    def request(self, method: str, path: str, *, headers: dict[str, str]) -> None:
        self.requests.append((method, path, headers))

    def getresponse(self) -> FakeHTTPResponse:
        assert self.response is not None
        return self.response

    def close(self) -> None:
        self.closed = True


class OpenCodeAdapterTests(unittest.TestCase):
    def test_happy_fixture_uses_only_fixed_read_only_contracts(self) -> None:
        calls: list[tuple[str, str, str | None, float]] = []

        def fetch(
            origin: str,
            path: str,
            password: str | None,
            timeout: float,
        ) -> object:
            calls.append((origin, path, password, timeout))
            if path == INFO_PATH:
                return {
                    "version": TEST_VERSION,
                    "pid": 123,
                    "urls": [ORIGIN],
                    "paths": {"tmp": "/redacted"},
                }
            if path == ACTIVE_PATH:
                return {"data": {SESSION_ID: {"type": "running"}}}
            if path.endswith((PERMISSION_SUFFIX, FORM_SUFFIX)):
                return {"data": []}
            if f"{MESSAGE_SUFFIX}?" in path:
                return {"data": [], "cursor": {"previous": None, "next": None}}
            self.assertEqual(path, f"/api/session/{SESSION_ID}")
            return session_metadata()

        result = observe_opencode(
            source_id="open-main",
            base_url=ORIGIN,
            timeout_seconds=2.5,
            now=T0,
            fetch_json=fetch,
        )

        self.assertEqual(
            [(item[0], item[1]) for item in calls],
            [
                (ORIGIN, INFO_PATH),
                (ORIGIN, ACTIVE_PATH),
                (ORIGIN, f"/api/session/{SESSION_ID}"),
                (ORIGIN, f"/api/session/{SESSION_ID}{PERMISSION_SUFFIX}"),
                (ORIGIN, f"/api/session/{SESSION_ID}{FORM_SUFFIX}"),
                (
                    ORIGIN,
                    f"/api/session/{SESSION_ID}{MESSAGE_SUFFIX}?limit=2&order=desc",
                ),
            ],
        )
        self.assertTrue(all(item[2] is None for item in calls))
        self.assertTrue(all(item[3] == 2.5 for item in calls))
        self.assertEqual(result.version, TEST_VERSION)
        self.assertTrue(result.complete)
        self.assertTrue(result.interventions_complete)
        self.assertFalse(result.blockers)
        self.assertEqual(result.health.status, SourceStatus.OK)
        self.assertFalse(result.errors)
        self.assertEqual(len(result.sessions), 1)
        session = result.sessions[0]
        self.assertEqual(session.native_id, SESSION_ID)
        self.assertEqual(session.work_id, SESSION_ID)
        self.assertEqual(session.lifecycle, Lifecycle.RUNNING)
        self.assertEqual(session.freshness, Freshness.FRESH)
        snapshot = Snapshot(
            machine=Machine(id="local-machine", display_name="Local machine"),
            generated_at=T0,
            sessions=result.sessions,
        )
        self.assertEqual(build_byte_state(snapshot).mood, ByteMood.WORKING)
        self.assertIsNone(session.title)
        self.assertEqual(session.model, "muse-spark-1.3-contributor-free")
        self.assertEqual(session.provider, "opencode")
        self.assertIsNotNone(session.usage)
        assert session.usage is not None
        self.assertEqual(session.usage.scope, "session")
        self.assertEqual(session.usage.mode, "cumulative")
        self.assertEqual(session.usage.input_tokens, 12_000)
        self.assertEqual(session.usage.output_tokens, 2_000)
        self.assertEqual(session.usage.reasoning_tokens, 500)
        self.assertEqual(session.usage.cache_read_tokens, 4_000)
        self.assertEqual(session.usage.cache_write_tokens, 250)
        self.assertIsNone(session.usage.total_tokens)
        self.assertIsNone(session.usage.context_used_tokens)
        self.assertIsNone(session.usage.context_limit_tokens)
        self.assertIsNone(session.usage.cache_in_input)
        self.assertIsNone(session.usage.reasoning_in_output)
        self.assertIsNone(session.usage.model)
        self.assertIsNone(session.usage.provider)
        self.assertIsNone(session.usage.request_id)
        self.assertEqual(session.usage.cost_amount, 0.0)
        self.assertEqual(session.usage.cost_currency, "USD")
        self.assertEqual(session.usage.cost_kind, "estimated")

    def test_current_v1_falls_back_from_legacy_info_to_global_health(self) -> None:
        paths: list[str] = []

        def fetch(
            origin: str,
            path: str,
            password: str | None,
            timeout: float,
        ) -> object:
            del origin, password, timeout
            paths.append(path)
            if path == INFO_PATH:
                raise _OpenCodeFailure(
                    "malformed_response",
                    "OpenCode returned invalid JSON",
                )
            if path == GLOBAL_HEALTH_PATH:
                return {"healthy": True, "version": "1.18.32"}
            if path == ACTIVE_PATH:
                return {"data": {}}
            if path == V1_STATUS_PATH:
                return {}
            self.fail(f"unexpected route: {path}")

        result = observe_opencode(
            source_id="open-main",
            base_url=ORIGIN,
            now=T0,
            fetch_json=fetch,
        )

        self.assertEqual(paths, [INFO_PATH, GLOBAL_HEALTH_PATH, ACTIVE_PATH, V1_STATUS_PATH])
        self.assertEqual(result.version, "1.18.32")
        self.assertEqual(result.health.status, SourceStatus.OK)
        self.assertFalse(result.errors)

    def test_current_v1_busy_status_is_running_with_private_activity_discarded(self) -> None:
        paths: list[str] = []
        private_reasoning = "SECRET V1 reasoning body"

        def fetch(
            origin: str,
            path: str,
            password: str | None,
            timeout: float,
        ) -> object:
            del origin, password, timeout
            paths.append(path)
            if path == INFO_PATH:
                raise _OpenCodeFailure("malformed_response", "OpenCode returned invalid JSON")
            if path == GLOBAL_HEALTH_PATH:
                return {"healthy": True, "version": "1.18.31"}
            if path == ACTIVE_PATH:
                return {"data": {}}
            if path == V1_STATUS_PATH:
                return {SESSION_ID: {"type": "busy"}}
            if path.endswith(PERMISSION_SUFFIX):
                return {"data": []}
            if path.endswith(FORM_SUFFIX):
                raise _OpenCodeFailure("malformed_response", "OpenCode returned invalid JSON")
            if path == V1_QUESTION_PATH:
                return []
            if path.startswith(V1_SESSION_PATH_PREFIX) and f"{MESSAGE_SUFFIX}?" in path:
                return [
                    {
                        "info": {
                            "role": "assistant",
                            "time": {"created": int(T0.timestamp() * 1000)},
                        },
                        "parts": [
                            {
                                "type": "tool",
                                "name": "bash",
                                "state": {
                                    "status": "running",
                                    "input": {"command": private_reasoning},
                                },
                            }
                        ],
                    }
                ]
            if f"{MESSAGE_SUFFIX}?" in path:
                return {"data": [], "cursor": {"previous": None, "next": None}}
            return session_metadata(directory="/workspace/alpha")

        result = observe_opencode(
            source_id="open-v1",
            base_url=ORIGIN,
            now=T0,
            project_roots=(("alpha", "/workspace/alpha"),),
            fetch_json=fetch,
        )

        self.assertEqual(result.version, "1.18.31")
        self.assertEqual(len(result.sessions), 1)
        self.assertEqual(result.sessions[0].lifecycle, Lifecycle.RUNNING)
        self.assertEqual(result.sessions[0].project_id, "alpha")
        self.assertEqual(result.health.status, SourceStatus.OK)
        self.assertFalse(result.errors)
        self.assertIn(V1_STATUS_PATH, paths)
        self.assertIn(V1_QUESTION_PATH, paths)
        self.assertEqual(result.events[0].payload["label"], "running-command")
        self.assertNotIn(private_reasoning, repr(result))

    def test_current_v1_question_fallback_blocks_without_retaining_question(self) -> None:
        private_question = "SECRET V1 question text"

        def fetch(
            origin: str,
            path: str,
            password: str | None,
            timeout: float,
        ) -> object:
            del origin, password, timeout
            if path == INFO_PATH:
                raise _OpenCodeFailure("malformed_response", "OpenCode returned invalid JSON")
            if path == GLOBAL_HEALTH_PATH:
                return {"healthy": True, "version": "1.18.31"}
            if path == ACTIVE_PATH:
                return {"data": {}}
            if path == V1_STATUS_PATH:
                return {SESSION_ID: {"type": "busy"}}
            if path.endswith(PERMISSION_SUFFIX):
                return {"data": []}
            if path.endswith(FORM_SUFFIX):
                raise _OpenCodeFailure("malformed_response", "OpenCode returned invalid JSON")
            if path == V1_QUESTION_PATH:
                return [{
                    "id": "que_private",
                    "sessionID": SESSION_ID,
                    "questions": [{"question": private_question}],
                }]
            if f"{MESSAGE_SUFFIX}?" in path:
                return {"data": [], "cursor": {"previous": None, "next": None}}
            return session_metadata(directory="/workspace/alpha")

        result = observe_opencode(
            source_id="open-v1",
            base_url=ORIGIN,
            now=T0,
            project_roots=(("alpha", "/workspace/alpha"),),
            fetch_json=fetch,
        )

        self.assertEqual(result.sessions[0].lifecycle, Lifecycle.BLOCKED)
        self.assertEqual(len(result.blockers), 1)
        self.assertEqual(result.health.status, SourceStatus.OK)
        self.assertFalse(result.errors)
        self.assertNotIn(private_question, repr(result))
        self.assertNotIn("que_private", repr(result))

    def test_idle_web_session_is_visible_without_retaining_title(self) -> None:
        paths: list[str] = []
        private_title = "SECRET user session title"
        listed = session_metadata(directory="/workspace/alpha")["data"]
        assert isinstance(listed, dict)
        listed["title"] = private_title

        def fetch(
            origin: str,
            path: str,
            password: str | None,
            timeout: float,
        ) -> object:
            del origin, password, timeout
            paths.append(path)
            if path == INFO_PATH:
                return {"version": "1.18.32"}
            if path == ACTIVE_PATH:
                return {"data": {}}
            if path == SESSION_LIST_PATH:
                return {
                    "data": [listed],
                    "cursor": {"previous": None, "next": None},
                }
            if f"{MESSAGE_SUFFIX}?" in path:
                return {
                    "data": [],
                    "cursor": {"previous": None, "next": None},
                }
            self.fail(f"unexpected route: {path}")

        result = observe_opencode(
            source_id="open-main",
            base_url=ORIGIN,
            now=T0,
            project_roots=(("alpha", "/workspace/alpha"),),
            fetch_json=fetch,
        )

        self.assertEqual(
            paths[:3],
            [INFO_PATH, ACTIVE_PATH, SESSION_LIST_PATH],
        )
        self.assertEqual(len(paths), 4)
        self.assertTrue(paths[3].endswith("?limit=2&order=desc"))
        self.assertEqual(len(result.sessions), 1)
        session = result.sessions[0]
        self.assertEqual(session.native_id, SESSION_ID)
        self.assertEqual(session.project_id, "alpha")
        self.assertEqual(session.lifecycle, Lifecycle.IDLE)
        self.assertEqual(session.freshness, Freshness.FRESH)
        self.assertIsNone(session.title)
        self.assertEqual(session.model, "muse-spark-1.3-contributor-free")
        self.assertIsNotNone(session.usage)
        self.assertNotIn(private_title, repr(result))
        self.assertEqual(result.health.status, SourceStatus.OK)
        self.assertFalse(result.errors)

    def test_idle_web_session_is_promoted_to_running_from_projected_activity(self) -> None:
        paths: list[str] = []
        private_reasoning = "SECRET in-progress reasoning"
        listed = session_metadata(directory="/workspace/alpha")["data"]
        assert isinstance(listed, dict)

        def fetch(
            origin: str,
            path: str,
            password: str | None,
            timeout: float,
        ) -> object:
            del origin, password, timeout
            paths.append(path)
            if path == INFO_PATH:
                return {"version": "1.18.32"}
            if path == ACTIVE_PATH:
                return {"data": {}}
            if path == SESSION_LIST_PATH:
                return {
                    "data": [listed],
                    "cursor": {"previous": None, "next": None},
                }
            if f"{MESSAGE_SUFFIX}?" in path:
                return {
                    "data": [
                        {
                            "id": "msg_running",
                            "type": "assistant",
                            "time": {"created": int(T0.timestamp() * 1000)},
                            "content": [
                                {
                                    "type": "reasoning",
                                    "id": "reasoning_running",
                                    "text": private_reasoning,
                                    "time": {"created": int(T0.timestamp() * 1000)},
                                }
                            ],
                        }
                    ],
                    "cursor": {"previous": None, "next": None},
                }
            self.fail(f"unexpected route: {path}")

        result = observe_opencode(
            source_id="open-main",
            base_url=ORIGIN,
            now=T0,
            project_roots=(("alpha", "/workspace/alpha"),),
            fetch_json=fetch,
        )

        self.assertEqual(len(result.sessions), 1)
        self.assertEqual(result.sessions[0].lifecycle, Lifecycle.RUNNING)
        self.assertEqual(len(result.events), 1)
        self.assertEqual(
            result.events[0].payload,
            {"kind": "task", "label": "thinking", "state": "RUNNING"},
        )
        activity_paths = [path for path in paths if f"{MESSAGE_SUFFIX}?" in path]
        self.assertEqual(len(activity_paths), 1)
        self.assertTrue(activity_paths[0].endswith("?limit=2&order=desc"))
        self.assertNotIn("type=assistant", activity_paths[0])
        self.assertNotIn(private_reasoning, repr(result))
        self.assertEqual(result.health.status, SourceStatus.OK)
        self.assertFalse(result.errors)

    def test_idle_presence_ignores_archived_and_old_same_project_sessions(self) -> None:
        newest_alpha = session_metadata(
            "ses-new-alpha",
            directory="/workspace/alpha",
        )["data"]
        older_alpha = session_metadata(
            "ses-old-alpha",
            directory="/workspace/alpha",
        )["data"]
        archived_beta = session_metadata(
            "ses-archived-beta",
            directory="/workspace/beta",
        )["data"]
        current_beta = session_metadata(
            "ses-current-beta",
            directory="/workspace/beta",
        )["data"]
        assert isinstance(archived_beta, dict)
        assert isinstance(newest_alpha, dict)
        assert isinstance(older_alpha, dict)
        assert isinstance(current_beta, dict)
        archived_time = archived_beta["time"]
        assert isinstance(archived_time, dict)
        archived_time["archived"] = 3

        def fetch(
            origin: str,
            path: str,
            password: str | None,
            timeout: float,
        ) -> object:
            del origin, password, timeout
            if path == INFO_PATH:
                return {"version": "1.18.32"}
            if path == ACTIVE_PATH:
                return {"data": {}}
            if path == SESSION_LIST_PATH:
                return {
                    "data": [
                        newest_alpha,
                        older_alpha,
                        archived_beta,
                        current_beta,
                    ],
                    "cursor": {"previous": None, "next": None},
                }
            if f"{MESSAGE_SUFFIX}?" in path:
                return {
                    "data": [],
                    "cursor": {"previous": None, "next": None},
                }
            self.fail(f"unexpected route: {path}")

        result = observe_opencode(
            source_id="open-main",
            base_url=ORIGIN,
            now=T0,
            project_roots=(
                ("alpha", "/workspace/alpha"),
                ("beta", "/workspace/beta"),
            ),
            fetch_json=fetch,
        )

        self.assertEqual(
            [(item.native_id, item.project_id, item.lifecycle) for item in result.sessions],
            [
                ("ses-new-alpha", "alpha", Lifecycle.IDLE),
                ("ses-current-beta", "beta", Lifecycle.IDLE),
            ],
        )
        self.assertEqual(result.health.status, SourceStatus.OK)
        self.assertFalse(result.errors)

    def test_current_v2_falls_back_to_api_health(self) -> None:
        paths: list[str] = []

        def fetch(
            origin: str,
            path: str,
            password: str | None,
            timeout: float,
        ) -> object:
            del origin, password, timeout
            paths.append(path)
            if path in {INFO_PATH, GLOBAL_HEALTH_PATH}:
                raise _OpenCodeFailure("http_error", "OpenCode HTTP request failed")
            if path == API_HEALTH_PATH:
                return {"healthy": True, "version": "2.0.0", "pid": 123}
            if path == ACTIVE_PATH:
                return {"data": {}}
            self.fail(f"unexpected route: {path}")

        result = observe_opencode(
            source_id="open-main",
            base_url=ORIGIN,
            now=T0,
            fetch_json=fetch,
        )

        self.assertEqual(
            paths,
            [INFO_PATH, GLOBAL_HEALTH_PATH, API_HEALTH_PATH, ACTIVE_PATH],
        )
        self.assertEqual(result.version, "2.0.0")
        self.assertEqual(result.health.status, SourceStatus.OK)
        self.assertFalse(result.errors)

    def test_health_reported_unhealthy_does_not_probe_other_protocols(self) -> None:
        paths: list[str] = []

        def fetch(
            origin: str,
            path: str,
            password: str | None,
            timeout: float,
        ) -> object:
            del origin, password, timeout
            paths.append(path)
            if path == INFO_PATH:
                raise _OpenCodeFailure("http_error", "OpenCode HTTP request failed")
            if path == GLOBAL_HEALTH_PATH:
                return {"healthy": False, "version": "1.18.32"}
            self.fail(f"unexpected route: {path}")

        result = observe_opencode(
            source_id="open-main",
            base_url=ORIGIN,
            now=T0,
            fetch_json=fetch,
        )

        self.assertEqual(paths, [INFO_PATH, GLOBAL_HEALTH_PATH])
        self.assertEqual(result.errors[0].code, "unhealthy")
        self.assertEqual(result.health.status, SourceStatus.ERROR)

    def test_activity_uses_structure_without_retaining_reasoning_text(self) -> None:
        private_reasoning = "SECRET reasoning about credentials and /private/path"

        def fetch(
            origin: str,
            path: str,
            password: str | None,
            timeout: float,
        ) -> object:
            if path == INFO_PATH:
                return {"version": TEST_VERSION}
            if path == ACTIVE_PATH:
                return {"data": {SESSION_ID: {"type": "running"}}}
            if path.endswith((PERMISSION_SUFFIX, FORM_SUFFIX)):
                return {"data": []}
            if f"{MESSAGE_SUFFIX}?" in path:
                return {
                    "data": [
                        {
                            "id": "msg_private",
                            "type": "assistant",
                            "time": {"created": int(T0.timestamp() * 1000)},
                            "content": [
                                {
                                    "type": "reasoning",
                                    "text": private_reasoning,
                                    "time": {"created": int(T0.timestamp() * 1000)},
                                }
                            ],
                        }
                    ],
                    "cursor": {"previous": None, "next": None},
                }
            return session_metadata()

        result = observe_opencode(
            source_id="open-main",
            base_url=ORIGIN,
            now=T0,
            fetch_json=fetch,
        )

        self.assertEqual(len(result.events), 1)
        activity = result.events[0]
        self.assertEqual(activity.kind, "session.activity")
        self.assertEqual(
            activity.payload,
            {"kind": "task", "label": "thinking", "state": "RUNNING"},
        )
        self.assertNotIn(private_reasoning, repr(result))
        self.assertNotIn("/private/path", repr(result))

    def test_activity_maps_tool_state_without_retaining_tool_body(self) -> None:
        private_input = {"path": "/secret/project/private.py"}
        private_output = "SECRET TOOL OUTPUT"

        def fetch(
            origin: str,
            path: str,
            password: str | None,
            timeout: float,
        ) -> object:
            if path == INFO_PATH:
                return {"version": TEST_VERSION}
            if path == ACTIVE_PATH:
                return {"data": {SESSION_ID: {"type": "running"}}}
            if path.endswith((PERMISSION_SUFFIX, FORM_SUFFIX)):
                return {"data": []}
            if f"{MESSAGE_SUFFIX}?" in path:
                return {
                    "data": [
                        {
                            "id": "msg_tool",
                            "type": "assistant",
                            "time": {"created": int(T0.timestamp() * 1000)},
                            "content": [
                                {
                                    "type": "tool",
                                    "id": "call_private",
                                    "name": "read",
                                    "state": {
                                        "status": "running",
                                        "input": private_input,
                                        "metadata": {"private": private_output},
                                    },
                                    "time": {"created": int(T0.timestamp() * 1000)},
                                }
                            ],
                        }
                    ],
                    "cursor": {"previous": None, "next": None},
                }
            return session_metadata()

        result = observe_opencode(
            source_id="open-main",
            base_url=ORIGIN,
            now=T0,
            fetch_json=fetch,
        )

        self.assertEqual(len(result.events), 1)
        self.assertEqual(
            result.events[0].payload,
            {"kind": "tool", "label": "reading-files", "state": "RUNNING"},
        )
        rendered = repr(result)
        self.assertNotIn("/secret/project/private.py", rendered)
        self.assertNotIn(private_output, rendered)
        self.assertNotIn("call_private", rendered)

    def test_unknown_tool_name_is_not_reflected(self) -> None:
        private_tool_name = "secret-plugin-/private/path"

        def fetch(
            origin: str,
            path: str,
            password: str | None,
            timeout: float,
        ) -> object:
            if path == INFO_PATH:
                return {"version": TEST_VERSION}
            if path == ACTIVE_PATH:
                return {"data": {SESSION_ID: {"type": "running"}}}
            if path.endswith((PERMISSION_SUFFIX, FORM_SUFFIX)):
                return {"data": []}
            if f"{MESSAGE_SUFFIX}?" in path:
                return {
                    "data": [
                        {
                            "id": "msg_tool",
                            "type": "assistant",
                            "time": {"created": int(T0.timestamp() * 1000)},
                            "content": [
                                {
                                    "type": "tool",
                                    "id": "call_private",
                                    "name": private_tool_name,
                                    "state": {
                                        "status": "running",
                                        "input": {},
                                        "metadata": {},
                                    },
                                    "time": {"created": int(T0.timestamp() * 1000)},
                                }
                            ],
                        }
                    ],
                    "cursor": {"previous": None, "next": None},
                }
            return session_metadata()

        result = observe_opencode(
            source_id="open-main",
            base_url=ORIGIN,
            now=T0,
            fetch_json=fetch,
        )

        self.assertEqual(result.events[0].payload["label"], "using-tool")
        self.assertNotIn(private_tool_name, repr(result))

    def test_workspace_metadata_maps_longest_configured_root(self) -> None:
        def fetch(
            origin: str,
            path: str,
            password: str | None,
            timeout: float,
        ) -> object:
            if path == INFO_PATH:
                return {"version": TEST_VERSION}
            if path == ACTIVE_PATH:
                return {"data": {SESSION_ID: {"type": "running"}}}
            if path.endswith((PERMISSION_SUFFIX, FORM_SUFFIX)):
                return {"data": []}
            if f"{MESSAGE_SUFFIX}?" in path:
                return {"data": [], "cursor": {"previous": None, "next": None}}
            return session_metadata(directory="/workspace/alpha/subdir")

        result = observe_opencode(
            source_id="open-main",
            base_url=ORIGIN,
            now=T0,
            project_roots=(
                ("parent", "/workspace"),
                ("alpha", "/workspace/alpha"),
            ),
            fetch_json=fetch,
        )

        self.assertEqual(result.sessions[0].project_id, "alpha")
        self.assertTrue(
            any(
                item.field_version == "opencode-session-workspace-v1"
                for item in result.sessions[0].evidence
            )
        )
        self.assertEqual(result.health.status, SourceStatus.OK)

    def test_multiple_workspaces_map_to_projects_and_unassigned_independently(self) -> None:
        session_ids = ("ses-alpha", "ses-beta", "ses-other")
        directories = {
            "ses-alpha": "/workspace/alpha",
            "ses-beta": "/workspace/beta/subdir",
            "ses-other": "/workspace/other",
        }

        def fetch(
            origin: str,
            path: str,
            password: str | None,
            timeout: float,
        ) -> object:
            if path == INFO_PATH:
                return {"version": TEST_VERSION}
            if path == ACTIVE_PATH:
                return {"data": {item: {"type": "running"} for item in session_ids}}
            if path.endswith((PERMISSION_SUFFIX, FORM_SUFFIX)):
                return {"data": []}
            if f"{MESSAGE_SUFFIX}?" in path:
                return {"data": [], "cursor": {"previous": None, "next": None}}
            native_id = path.rsplit("/", 1)[-1]
            return session_metadata(
                native_id,
                directory=directories[native_id],
                upstream_project_id=f"upstream-{native_id}",
            )

        result = observe_opencode(
            source_id="open-main",
            base_url=ORIGIN,
            now=T0,
            project_roots=(
                ("alpha", "/workspace/alpha"),
                ("beta", "/workspace/beta"),
            ),
            fetch_json=fetch,
        )

        mapped = {session.native_id: session.project_id for session in result.sessions}
        self.assertEqual(
            mapped,
            {
                "ses-alpha": "alpha",
                "ses-beta": "beta",
                "ses-other": None,
            },
        )

    def test_workspace_without_match_remains_unassigned(self) -> None:
        def fetch(
            origin: str,
            path: str,
            password: str | None,
            timeout: float,
        ) -> object:
            if path == INFO_PATH:
                return {"version": TEST_VERSION}
            if path == ACTIVE_PATH:
                return {"data": {SESSION_ID: {"type": "running"}}}
            if path.endswith((PERMISSION_SUFFIX, FORM_SUFFIX)):
                return {"data": []}
            if f"{MESSAGE_SUFFIX}?" in path:
                return {"data": [], "cursor": {"previous": None, "next": None}}
            return session_metadata(directory="/workspace/other")

        result = observe_opencode(
            source_id="open-main",
            base_url=ORIGIN,
            now=T0,
            project_roots=(("alpha", "/workspace/alpha"),),
            fetch_json=fetch,
        )

        self.assertIsNone(result.sessions[0].project_id)
        self.assertEqual(result.health.status, SourceStatus.OK)

    def test_ambiguous_workspace_root_remains_unassigned(self) -> None:
        def fetch(
            origin: str,
            path: str,
            password: str | None,
            timeout: float,
        ) -> object:
            if path == INFO_PATH:
                return {"version": TEST_VERSION}
            if path == ACTIVE_PATH:
                return {"data": {SESSION_ID: {"type": "running"}}}
            if path.endswith((PERMISSION_SUFFIX, FORM_SUFFIX)):
                return {"data": []}
            if f"{MESSAGE_SUFFIX}?" in path:
                return {"data": [], "cursor": {"previous": None, "next": None}}
            return session_metadata(directory="/workspace/shared")

        result = observe_opencode(
            source_id="open-main",
            base_url=ORIGIN,
            now=T0,
            project_roots=(
                ("alpha", "/workspace/shared"),
                ("beta", "/workspace/shared"),
            ),
            fetch_json=fetch,
        )

        self.assertIsNone(result.sessions[0].project_id)
        self.assertEqual(result.health.status, SourceStatus.OK)

    def test_malformed_workspace_degrades_without_dropping_usage(self) -> None:
        private_marker = "relative/private/workspace"

        def fetch(
            origin: str,
            path: str,
            password: str | None,
            timeout: float,
        ) -> object:
            if path == INFO_PATH:
                return {"version": TEST_VERSION}
            if path == ACTIVE_PATH:
                return {"data": {SESSION_ID: {"type": "running"}}}
            if path.endswith((PERMISSION_SUFFIX, FORM_SUFFIX)):
                return {"data": []}
            if f"{MESSAGE_SUFFIX}?" in path:
                return {"data": [], "cursor": {"previous": None, "next": None}}
            return session_metadata(directory=private_marker)

        result = observe_opencode(
            source_id="open-main",
            base_url=ORIGIN,
            now=T0,
            project_roots=(("alpha", "/workspace/alpha"),),
            fetch_json=fetch,
        )

        self.assertIsNone(result.sessions[0].project_id)
        self.assertIsNotNone(result.sessions[0].usage)
        self.assertEqual(result.health.status, SourceStatus.DEGRADED)
        self.assertTrue(
            any(item.code == "malformed_session_workspace" for item in result.errors)
        )
        self.assertNotIn(private_marker, repr(result))

    def test_workspace_parent_segments_are_not_used_for_project_mapping(self) -> None:
        def fetch(
            origin: str,
            path: str,
            password: str | None,
            timeout: float,
        ) -> object:
            if path == INFO_PATH:
                return {"version": TEST_VERSION}
            if path == ACTIVE_PATH:
                return {"data": {SESSION_ID: {"type": "running"}}}
            if path.endswith((PERMISSION_SUFFIX, FORM_SUFFIX)):
                return {"data": []}
            if f"{MESSAGE_SUFFIX}?" in path:
                return {"data": [], "cursor": {"previous": None, "next": None}}
            return session_metadata(directory="/workspace/alpha/../other")

        result = observe_opencode(
            source_id="open-main",
            base_url=ORIGIN,
            now=T0,
            project_roots=(("alpha", "/workspace/alpha"),),
            fetch_json=fetch,
        )

        self.assertIsNone(result.sessions[0].project_id)
        self.assertTrue(
            any(item.code == "malformed_session_workspace" for item in result.errors)
        )

    def test_arbitrary_version_with_same_contract_is_accepted(self) -> None:
        for version in ("0.1.0-older", "99.4.1-next.7"):
            with self.subTest(version=version):
                paths: list[str] = []

                def fetch(
                    origin: str,
                    path: str,
                    password: str | None,
                    timeout: float,
                    *,
                    _version=version,
                    _paths=paths,
                ) -> object:
                    _paths.append(path)
                    if path == INFO_PATH:
                        return {"version": _version, "extra": "ignored"}
                    self.assertEqual(path, ACTIVE_PATH)
                    return {"data": {}, "extra": {"ignored": True}}

                result = observe_opencode(
                    source_id="open-main",
                    base_url=ORIGIN,
                    now=T0,
                    fetch_json=fetch,
                )

                self.assertEqual(paths, [INFO_PATH, ACTIVE_PATH])
                self.assertEqual(result.version, version)
                self.assertTrue(result.complete)
                self.assertFalse(result.sessions)
                self.assertFalse(result.errors)
                self.assertEqual(result.health.status, SourceStatus.OK)

    def test_invalid_version_metadata_fails_before_contract_reads(self) -> None:
        for invalid in (None, "", "2.0.7\nspoof", "x" * 65, 123):
            with self.subTest(version=invalid):
                paths: list[str] = []

                def fetch(
                    origin: str,
                    path: str,
                    password: str | None,
                    timeout: float,
                    *,
                    _invalid=invalid,
                    _paths=paths,
                ) -> object:
                    _paths.append(path)
                    return {"version": _invalid}

                result = observe_opencode(
                    source_id="open-main",
                    base_url=ORIGIN,
                    now=T0,
                    fetch_json=fetch,
                )

                self.assertEqual(
                    paths,
                    [INFO_PATH, GLOBAL_HEALTH_PATH, API_HEALTH_PATH],
                )
                self.assertNotIn(ACTIVE_PATH, paths)
                self.assertEqual(result.errors[0].code, "malformed_info")
                self.assertEqual(result.health.status, SourceStatus.ERROR)

    def test_additive_contract_fields_are_ignored_not_retained(self) -> None:
        private_sentinel = "DO_NOT_COPY_PRIVATE_UPSTREAM_FIELD"

        def fetch(
            origin: str,
            path: str,
            password: str | None,
            timeout: float,
        ) -> object:
            if path == INFO_PATH:
                return {
                    "version": "3.7.0",
                    "capabilities": {"future": private_sentinel},
                }
            if path == ACTIVE_PATH:
                return {
                    "data": {
                        SESSION_ID: {
                            "type": "running",
                            "future": private_sentinel,
                        }
                    },
                    "cursor": {"future": True},
                }
            if path.endswith((PERMISSION_SUFFIX, FORM_SUFFIX)):
                return {
                    "data": [],
                    "future": private_sentinel,
                }
            if f"{MESSAGE_SUFFIX}?" in path:
                return {
                    "data": [
                        {
                            "type": "assistant",
                            "time": {},
                            "content": [
                                {
                                    "type": "tool",
                                    "name": "read",
                                    "state": {
                                        "status": "running",
                                        "future": private_sentinel,
                                    },
                                    "future": private_sentinel,
                                }
                            ],
                            "future": private_sentinel,
                        }
                    ],
                    "cursor": {"previous": None, "next": None},
                    "future": private_sentinel,
                }
            payload = session_metadata()
            payload["future"] = private_sentinel
            data = payload["data"]
            assert isinstance(data, dict)
            data["future"] = private_sentinel
            model = data["model"]
            tokens = data["tokens"]
            location = data["location"]
            assert isinstance(model, dict)
            assert isinstance(tokens, dict)
            assert isinstance(location, dict)
            model["future"] = private_sentinel
            tokens["future"] = 123
            cache = tokens["cache"]
            assert isinstance(cache, dict)
            cache["future"] = 456
            location["future"] = private_sentinel
            return payload

        result = observe_opencode(
            source_id="open-main",
            base_url=ORIGIN,
            now=T0,
            fetch_json=fetch,
        )

        self.assertEqual(result.version, "3.7.0")
        self.assertTrue(result.complete)
        self.assertFalse(result.errors)
        self.assertEqual(result.health.status, SourceStatus.OK)
        self.assertEqual(result.sessions[0].model, "muse-spark-1.3-contributor-free")
        self.assertEqual(result.events[0].payload["label"], "reading-files")
        self.assertNotIn(private_sentinel, repr(result))

    def test_malformed_active_shape_fails_without_fabricating_state(self) -> None:
        def fetch(
            origin: str,
            path: str,
            password: str | None,
            timeout: float,
        ) -> object:
            if path.endswith((PERMISSION_SUFFIX, FORM_SUFFIX)):
                return {"data": []}
            if f"{MESSAGE_SUFFIX}?" in path:
                return {"data": [], "cursor": {"previous": None, "next": None}}
            if path == INFO_PATH:
                return {"version": TEST_VERSION}
            return {"data": []}

        result = observe_opencode(
            source_id="open-main",
            base_url=ORIGIN,
            now=T0,
            fetch_json=fetch,
        )

        self.assertFalse(result.sessions)
        self.assertIsNone(result.complete)
        self.assertEqual(result.errors[0].code, "malformed_active")
        self.assertEqual(result.health.status, SourceStatus.ERROR)

    def test_partial_session_map_keeps_valid_rows_and_is_not_complete(self) -> None:
        def fetch(
            origin: str,
            path: str,
            password: str | None,
            timeout: float,
        ) -> object:
            if path.endswith((PERMISSION_SUFFIX, FORM_SUFFIX)):
                return {"data": []}
            if f"{MESSAGE_SUFFIX}?" in path:
                return {"data": [], "cursor": {"previous": None, "next": None}}
            if path == INFO_PATH:
                return {"version": TEST_VERSION}
            if path == ACTIVE_PATH:
                return {
                    "data": {
                        "ses-good": {"type": "running"},
                        "ses-bad": {"type": "idle"},
                    }
                }
            self.assertEqual(path, "/api/session/ses-good")
            return session_metadata("ses-good")

        result = observe_opencode(
            source_id="open-main",
            base_url=ORIGIN,
            now=T0,
            fetch_json=fetch,
        )

        self.assertEqual([session.native_id for session in result.sessions], ["ses-good"])
        self.assertFalse(result.complete)
        self.assertEqual(result.errors[0].code, "malformed_session")
        self.assertEqual(result.health.status, SourceStatus.DEGRADED)

    def test_missing_usage_counter_preserves_running_session_but_degrades(self) -> None:
        def fetch(
            origin: str,
            path: str,
            password: str | None,
            timeout: float,
        ) -> object:
            if path.endswith((PERMISSION_SUFFIX, FORM_SUFFIX)):
                return {"data": []}
            if f"{MESSAGE_SUFFIX}?" in path:
                return {"data": [], "cursor": {"previous": None, "next": None}}
            if path == INFO_PATH:
                return {"version": TEST_VERSION}
            if path == ACTIVE_PATH:
                return {"data": {SESSION_ID: {"type": "running"}}}
            payload = session_metadata()
            data = payload["data"]
            assert isinstance(data, dict)
            tokens = data["tokens"]
            assert isinstance(tokens, dict)
            del tokens["reasoning"]
            return payload

        result = observe_opencode(
            source_id="open-main",
            base_url=ORIGIN,
            now=T0,
            fetch_json=fetch,
        )

        self.assertEqual(len(result.sessions), 1)
        self.assertEqual(result.sessions[0].lifecycle, Lifecycle.RUNNING)
        self.assertIsNone(result.sessions[0].usage)
        self.assertIsNone(result.sessions[0].model)
        self.assertTrue(result.complete)
        self.assertEqual(result.errors[0].code, "malformed_session_metadata")
        self.assertEqual(result.health.status, SourceStatus.DEGRADED)

    def test_repeated_cumulative_metadata_is_not_added_twice(self) -> None:
        def fetch(
            origin: str,
            path: str,
            password: str | None,
            timeout: float,
        ) -> object:
            if path.endswith((PERMISSION_SUFFIX, FORM_SUFFIX)):
                return {"data": []}
            if f"{MESSAGE_SUFFIX}?" in path:
                return {"data": [], "cursor": {"previous": None, "next": None}}
            if path == INFO_PATH:
                return {"version": TEST_VERSION}
            if path == ACTIVE_PATH:
                return {"data": {SESSION_ID: {"type": "running"}}}
            return session_metadata(input_tokens=100, output_tokens=20)

        first = observe_opencode(
            source_id="open-main",
            base_url=ORIGIN,
            now=T0,
            fetch_json=fetch,
        )
        second = observe_opencode(
            source_id="open-main",
            base_url=ORIGIN,
            now=T0 + timedelta(seconds=2),
            fetch_json=fetch,
        )

        assert first.sessions[0].usage is not None
        assert second.sessions[0].usage is not None
        self.assertEqual(first.sessions[0].usage.input_tokens, 100)
        self.assertEqual(second.sessions[0].usage.input_tokens, 100)
        self.assertEqual(second.sessions[0].usage.output_tokens, 20)
        self.assertEqual(second.sessions[0].usage.mode, "cumulative")

    def test_model_change_does_not_misattribute_cumulative_usage(self) -> None:
        current_model = {"value": "model-a"}

        def fetch(
            origin: str,
            path: str,
            password: str | None,
            timeout: float,
        ) -> object:
            if path.endswith((PERMISSION_SUFFIX, FORM_SUFFIX)):
                return {"data": []}
            if f"{MESSAGE_SUFFIX}?" in path:
                return {"data": [], "cursor": {"previous": None, "next": None}}
            if path == INFO_PATH:
                return {"version": TEST_VERSION}
            if path == ACTIVE_PATH:
                return {"data": {SESSION_ID: {"type": "running"}}}
            return session_metadata(
                model=current_model["value"],
                provider="provider-a",
                input_tokens=500,
                output_tokens=80,
            )

        first = observe_opencode(
            source_id="open-main",
            base_url=ORIGIN,
            now=T0,
            fetch_json=fetch,
        )
        current_model["value"] = "model-b"
        second = observe_opencode(
            source_id="open-main",
            base_url=ORIGIN,
            now=T0 + timedelta(seconds=2),
            fetch_json=fetch,
        )

        self.assertEqual(first.sessions[0].model, "model-a")
        self.assertEqual(second.sessions[0].model, "model-b")
        assert second.sessions[0].usage is not None
        self.assertEqual(second.sessions[0].usage.input_tokens, 500)
        self.assertIsNone(second.sessions[0].usage.model)
        self.assertIsNone(second.sessions[0].usage.provider)
        self.assertIsNone(second.sessions[0].usage.request_id)

    def test_usage_preserves_cache_and_reasoning_without_inferred_total(self) -> None:
        def fetch(
            origin: str,
            path: str,
            password: str | None,
            timeout: float,
        ) -> object:
            if path.endswith((PERMISSION_SUFFIX, FORM_SUFFIX)):
                return {"data": []}
            if f"{MESSAGE_SUFFIX}?" in path:
                return {"data": [], "cursor": {"previous": None, "next": None}}
            if path == INFO_PATH:
                return {"version": TEST_VERSION}
            if path == ACTIVE_PATH:
                return {"data": {SESSION_ID: {"type": "running"}}}
            return session_metadata(
                input_tokens=1_000,
                output_tokens=300,
                reasoning_tokens=120,
                cache_read_tokens=700,
                cache_write_tokens=50,
            )

        result = observe_opencode(
            source_id="open-main",
            base_url=ORIGIN,
            now=T0,
            fetch_json=fetch,
        )

        usage = result.sessions[0].usage
        assert usage is not None
        self.assertEqual(usage.input_tokens, 1_000)
        self.assertEqual(usage.output_tokens, 300)
        self.assertEqual(usage.reasoning_tokens, 120)
        self.assertEqual(usage.cache_read_tokens, 700)
        self.assertEqual(usage.cache_write_tokens, 50)
        self.assertIsNone(usage.total_tokens)
        self.assertIsNone(usage.cache_in_input)
        self.assertIsNone(usage.reasoning_in_output)

    def test_pending_intervention_is_generic_and_drops_private_payload(self) -> None:
        private_marker = "PRIVATE permission /home/example/secret"

        def fetch(
            origin: str,
            path: str,
            password: str | None,
            timeout: float,
        ) -> object:
            if path == INFO_PATH:
                return {"version": TEST_VERSION}
            if path == ACTIVE_PATH:
                return {"data": {SESSION_ID: {"type": "running"}}}
            if path.endswith(PERMISSION_SUFFIX):
                return {
                    "data": [
                        {
                            "id": "req-private",
                            "resource": private_marker,
                            "message": "PRIVATE prompt text",
                        }
                    ]
                }
            if path.endswith(FORM_SUFFIX):
                return {
                    "data": [
                        {
                            "id": "form-private",
                            "title": "PRIVATE form title",
                        }
                    ]
                }
            return session_metadata()

        result = observe_opencode(
            source_id="open-main",
            base_url=ORIGIN,
            now=T0,
            fetch_json=fetch,
        )

        self.assertTrue(result.interventions_complete)
        self.assertEqual(result.health.status, SourceStatus.OK)
        self.assertEqual(result.sessions[0].lifecycle, Lifecycle.BLOCKED)
        self.assertEqual(
            [(item.reason, item.summary) for item in result.blockers],
            [
                ("opencode_pending_permission", "waiting for permission"),
                ("opencode_pending_form", "waiting for input"),
            ],
        )
        self.assertTrue(
            all(item.session_id == result.sessions[0].id for item in result.blockers)
        )
        rendered = repr(result)
        self.assertNotIn(private_marker, rendered)
        self.assertNotIn("PRIVATE prompt text", rendered)
        self.assertNotIn("PRIVATE form title", rendered)

    def test_malformed_intervention_is_partial_and_never_reflects_payload(self) -> None:
        private_marker = "PRIVATE malformed intervention"

        def fetch(
            origin: str,
            path: str,
            password: str | None,
            timeout: float,
        ) -> object:
            if path == INFO_PATH:
                return {"version": TEST_VERSION}
            if path == ACTIVE_PATH:
                return {"data": {SESSION_ID: {"type": "running"}}}
            if path.endswith(PERMISSION_SUFFIX):
                return {"data": private_marker}
            if path.endswith(FORM_SUFFIX):
                return {"data": []}
            return session_metadata()

        result = observe_opencode(
            source_id="open-main",
            base_url=ORIGIN,
            now=T0,
            fetch_json=fetch,
        )

        self.assertFalse(result.interventions_complete)
        self.assertEqual(result.sessions[0].lifecycle, Lifecycle.RUNNING)
        self.assertFalse(result.blockers)
        self.assertEqual(result.health.status, SourceStatus.DEGRADED)
        self.assertTrue(any(item.code == "malformed_permission" for item in result.errors))
        self.assertNotIn(private_marker, repr(result))

    def test_v2_malformed_form_never_probes_v1_question_route(self) -> None:
        paths: list[str] = []

        def fetch(
            origin: str,
            path: str,
            password: str | None,
            timeout: float,
        ) -> object:
            del origin, password, timeout
            paths.append(path)
            if path == INFO_PATH:
                return {"version": TEST_VERSION}
            if path == ACTIVE_PATH:
                return {"data": {SESSION_ID: {"type": "running"}}}
            if path.endswith(PERMISSION_SUFFIX):
                return {"data": []}
            if path.endswith(FORM_SUFFIX):
                raise _OpenCodeFailure(
                    "malformed_response",
                    "OpenCode returned invalid JSON",
                )
            if path == V1_QUESTION_PATH:
                self.fail("V2 must not probe the V1 question route")
            if f"{MESSAGE_SUFFIX}?" in path:
                return {"data": [], "cursor": {"previous": None, "next": None}}
            return session_metadata()

        result = observe_opencode(
            source_id="open-v2",
            base_url=ORIGIN,
            now=T0,
            fetch_json=fetch,
        )

        self.assertNotIn(V1_QUESTION_PATH, paths)
        self.assertFalse(result.interventions_complete)
        self.assertEqual(result.sessions[0].lifecycle, Lifecycle.RUNNING)
        self.assertTrue(
            any(item.code == "malformed_response" for item in result.errors)
        )

    def test_pending_intervention_record_count_is_bounded(self) -> None:
        def fetch(
            origin: str,
            path: str,
            password: str | None,
            timeout: float,
        ) -> object:
            if path == INFO_PATH:
                return {"version": TEST_VERSION}
            if path == ACTIVE_PATH:
                return {"data": {SESSION_ID: {"type": "running"}}}
            if path.endswith(PERMISSION_SUFFIX):
                return {"data": [{} for _ in range(33)]}
            if path.endswith(FORM_SUFFIX):
                return {"data": []}
            return session_metadata()

        result = observe_opencode(
            source_id="open-main",
            base_url=ORIGIN,
            now=T0,
            fetch_json=fetch,
        )

        self.assertFalse(result.interventions_complete)
        self.assertTrue(any(item.code == "malformed_permission" for item in result.errors))
        self.assertFalse(result.blockers)

    def test_http_helper_maps_transport_timeout_to_unavailable(self) -> None:
        fake = FakeHTTPConnection(connect_error=TimeoutError("fixture timeout"))
        with (
            patch(
                "byte_bot.adapters.opencode_http.http.client.HTTPConnection",
                return_value=fake,
            ),
            self.assertRaises(_OpenCodeFailure) as caught,
        ):
            _http_get_json(ORIGIN, INFO_PATH, None, 0.1)

        self.assertEqual(caught.exception.code, "unavailable")
        self.assertTrue(fake.closed)

    def test_http_helper_rejects_non_allowlisted_route_before_network(self) -> None:
        with (
            patch(
                "byte_bot.adapters.opencode_http.http.client.HTTPConnection"
            ) as connection,
            self.assertRaises(_OpenCodeFailure) as caught,
        ):
            _http_get_json(
                ORIGIN,
                "/api/tui/control/next",
                None,
                1.0,
            )

        self.assertEqual(caught.exception.code, "route_not_allowed")
        connection.assert_not_called()

    def test_http_helper_allows_only_valid_session_metadata_route(self) -> None:
        response = FakeHTTPResponse(chunks=[b'{"data":{}}'])
        fake = FakeHTTPConnection(response)
        with patch(
            "byte_bot.adapters.opencode_http.http.client.HTTPConnection",
            return_value=fake,
        ):
            result = _http_get_json(
                ORIGIN,
                f"/api/session/{SESSION_ID}",
                None,
                1.0,
            )

        self.assertEqual(result, {"data": {}})
        self.assertEqual(fake.requests[0][0], "GET")
        self.assertEqual(fake.requests[0][1], f"/api/session/{SESSION_ID}")

    def test_http_helper_allows_fixed_intervention_routes(self) -> None:
        for suffix in (PERMISSION_SUFFIX, FORM_SUFFIX):
            response = FakeHTTPResponse(chunks=[b'{"data":[]}'])
            fake = FakeHTTPConnection(response)
            with patch(
                "byte_bot.adapters.opencode_http.http.client.HTTPConnection",
                return_value=fake,
            ):
                result = _http_get_json(
                    ORIGIN,
                    f"/api/session/{SESSION_ID}{suffix}",
                    None,
                    1.0,
                )
            self.assertEqual(result, {"data": []})
            self.assertEqual(
                fake.requests[0][1],
                f"/api/session/{SESSION_ID}{suffix}",
            )

    def test_http_helper_allows_only_fixed_activity_route(self) -> None:
        body = b'{"data":[],"cursor":{"previous":null,"next":null}}'
        response = FakeHTTPResponse(chunks=[body])
        fake = FakeHTTPConnection(response)
        path = (
            f"/api/session/{SESSION_ID}{MESSAGE_SUFFIX}"
            "?limit=2&order=desc"
        )
        with patch(
            "byte_bot.adapters.opencode_http.http.client.HTTPConnection",
            return_value=fake,
        ):
            result = _http_get_json(ORIGIN, path, None, 1.0)

        self.assertEqual(
            result,
            {"data": [], "cursor": {"previous": None, "next": None}},
        )
        self.assertEqual(fake.requests[0][0], "GET")
        self.assertEqual(fake.requests[0][1], path)

        for bad in (
            f"/api/session/{SESSION_ID}{MESSAGE_SUFFIX}",
            f"/api/session/{SESSION_ID}{MESSAGE_SUFFIX}?limit=2&order=desc&type=assistant",
            f"/api/session/{SESSION_ID}{MESSAGE_SUFFIX}?limit=1&order=asc&type=assistant",
            f"/api/session/{SESSION_ID}{MESSAGE_SUFFIX}?limit=1&order=desc&type=user",
            f"/api/session/{SESSION_ID}{MESSAGE_SUFFIX}?limit=2&order=desc&x=1",
        ):
            with (
                patch(
                    "byte_bot.adapters.opencode_http.http.client.HTTPConnection"
                ) as connection,
                self.assertRaises(_OpenCodeFailure) as caught,
            ):
                _http_get_json(ORIGIN, bad, None, 1.0)
            self.assertEqual(caught.exception.code, "route_not_allowed")
            connection.assert_not_called()

    def test_http_activity_response_uses_separate_bounded_cap(self) -> None:
        path = (
            f"/api/session/{SESSION_ID}{MESSAGE_SUFFIX}"
            "?limit=2&order=desc"
        )
        valid_body = b'{"data":[],"cursor":{"previous":null,"next":null}}'

        accepted = FakeHTTPResponse(
            chunks=[valid_body],
            headers={"Content-Length": str(MAX_RESPONSE_BYTES + 1)},
        )
        accepted_connection = FakeHTTPConnection(accepted)
        with patch(
            "byte_bot.adapters.opencode_http.http.client.HTTPConnection",
            return_value=accepted_connection,
        ):
            result = _http_get_json(ORIGIN, path, None, 1.0)
        self.assertEqual(result["data"], [])

        rejected = FakeHTTPResponse(
            chunks=[valid_body],
            headers={"Content-Length": str(MAX_ACTIVITY_RESPONSE_BYTES + 1)},
        )
        rejected_connection = FakeHTTPConnection(rejected)
        with (
            patch(
                "byte_bot.adapters.opencode_http.http.client.HTTPConnection",
                return_value=rejected_connection,
            ),
            self.assertRaises(_OpenCodeFailure) as caught,
        ):
            _http_get_json(ORIGIN, path, None, 1.0)
        self.assertEqual(caught.exception.code, "response_too_large")

    def test_http_helper_rejects_session_path_traversal_before_network(self) -> None:
        with (
            patch(
                "byte_bot.adapters.opencode_http.http.client.HTTPConnection"
            ) as connection,
            self.assertRaises(_OpenCodeFailure) as caught,
        ):
            _http_get_json(
                ORIGIN,
                "/api/session/ses-good/../message",
                None,
                1.0,
            )

        self.assertEqual(caught.exception.code, "route_not_allowed")
        connection.assert_not_called()

    def test_usage_enrichment_is_bounded_without_dropping_sessions(self) -> None:
        ids = [f"ses-{index:02d}" for index in range(_MAX_USAGE_SESSIONS + 2)]
        metadata_paths: list[str] = []

        def fetch(
            origin: str,
            path: str,
            password: str | None,
            timeout: float,
        ) -> object:
            if path.endswith((PERMISSION_SUFFIX, FORM_SUFFIX)):
                return {"data": []}
            if f"{MESSAGE_SUFFIX}?" in path:
                return {"data": [], "cursor": {"previous": None, "next": None}}
            if path == INFO_PATH:
                return {"version": TEST_VERSION}
            if path == ACTIVE_PATH:
                return {"data": {item: {"type": "running"} for item in ids}}
            metadata_paths.append(path)
            return session_metadata(path.rsplit("/", 1)[-1])

        result = observe_opencode(
            source_id="open-main",
            base_url=ORIGIN,
            now=T0,
            fetch_json=fetch,
        )

        self.assertEqual(len(result.sessions), len(ids))
        self.assertEqual(len(metadata_paths), _MAX_USAGE_SESSIONS)
        self.assertEqual(
            sum(session.usage is not None for session in result.sessions),
            _MAX_USAGE_SESSIONS,
        )
        self.assertTrue(any(item.code == "usage_enrichment_limit" for item in result.errors))
        self.assertTrue(
            any(item.code == "intervention_enrichment_limit" for item in result.errors)
        )
        self.assertTrue(
            any(item.code == "activity_enrichment_limit" for item in result.errors)
        )
        self.assertFalse(result.interventions_complete)
        self.assertEqual(result.health.status, SourceStatus.DEGRADED)
        self.assertTrue(result.complete)

    def test_http_helper_slow_drip_body_respects_total_deadline(self) -> None:
        clock = FakeClock()
        response = FakeHTTPResponse(
            chunks=[b"{", b'"', b"v", b"e", b"r"],
            on_read=lambda: clock.advance(0.3),
        )
        fake = FakeHTTPConnection(response)
        with (
            patch(
                "byte_bot.adapters.opencode_http.http.client.HTTPConnection",
                return_value=fake,
            ),
            self.assertRaises(_OpenCodeFailure) as caught,
        ):
            _http_get_json(
                ORIGIN,
                INFO_PATH,
                None,
                0.7,
                monotonic=clock.monotonic,
            )

        self.assertEqual(caught.exception.code, "unavailable")
        self.assertTrue(fake.closed)

    def test_http_helper_partial_disconnect_is_normalized(self) -> None:
        response = FakeHTTPResponse(
            chunks=[b'{"version":'],
            read_error=OSError("fixture disconnect"),
        )
        fake = FakeHTTPConnection(response)
        with (
            patch(
                "byte_bot.adapters.opencode_http.http.client.HTTPConnection",
                return_value=fake,
            ),
            self.assertRaises(_OpenCodeFailure) as caught,
        ):
            _http_get_json(ORIGIN, INFO_PATH, None, 1.0)

        self.assertEqual(caught.exception.code, "unavailable")

    def test_http_helper_preserves_response_size_limit(self) -> None:
        response = FakeHTTPResponse(
            headers={"Content-Length": str(MAX_RESPONSE_BYTES + 1)}
        )
        fake = FakeHTTPConnection(response)
        with (
            patch(
                "byte_bot.adapters.opencode_http.http.client.HTTPConnection",
                return_value=fake,
            ),
            self.assertRaises(_OpenCodeFailure) as caught,
        ):
            _http_get_json(ORIGIN, INFO_PATH, None, 1.0)

        self.assertEqual(caught.exception.code, "response_too_large")


class OpenCodeConfigTests(unittest.TestCase):
    def _raw_source(self, base_url: str) -> dict[str, object]:
        return {
            "schema": 2,
            "machine_name": "Fixture machine",
            "collection_seconds": 5,
            "projects": [{"id": "alpha", "name": "Alpha"}],
            "sources": [
                {
                    "id": "open-main",
                    "adapter": "opencode-http",
                    "project_id": "alpha",
                    "base_url": base_url,
                    "interval_seconds": 15,
                    "request_timeout_seconds": 2,
                }
            ],
            "transports": [],
        }

    def test_numeric_loopback_origins_are_accepted(self) -> None:
        self.assertEqual(
            normalize_loopback_origin("http://127.0.0.1:49375/"),
            ORIGIN,
        )
        self.assertEqual(
            normalize_loopback_origin("http://[::1]:49375"),
            "http://[::1]:49375",
        )
        config = parse_config(self._raw_source(ORIGIN))
        source = config.sources[0]
        self.assertEqual(source.adapter, "opencode-http")
        self.assertEqual(source.base_url, ORIGIN)
        self.assertEqual(source.project_id, "alpha")
        self.assertEqual(source.request_timeout_seconds, 2.0)

    def test_non_loopback_or_ambiguous_origins_are_rejected(self) -> None:
        bad = (
            "http://localhost:49375",
            "http://192.0.2.20:49375",
            "http://127.0.0.1",
            "http://user:pass@127.0.0.1:49375",
            "http://127.0.0.1:49375/api/info",
            "http://127.0.0.1:49375?next=/api/session/active",
        )
        for value in bad:
            with self.subTest(value=value), self.assertRaises(ValueError):
                parse_config(self._raw_source(value))


class OpenCodeRuntimeTests(unittest.TestCase):
    def _config(self, *, telegram: bool = False) -> Config:
        return Config(
            projects=(ProjectConfig("alpha", "Alpha", roots=("/workspace/alpha",)),),
            schema=2,
            collection_seconds=5,
            sources=(
                SourceConfig(
                    source_id="open-main",
                    adapter="opencode-http",
                    project_id="alpha",
                    interval_seconds=5,
                    stale_after_seconds=15,
                    base_url=ORIGIN,
                    request_timeout_seconds=2.0,
                ),
            ),
            transports=(
                (
                    TransportConfig(
                        transport_id="telegram",
                        type="telegram",
                        enabled=True,
                        projects=("alpha",),
                    ),
                )
                if telegram
                else ()
            ),
        )

    def _observation(
        self,
        *,
        native_id: str | None = "ses-example",
        complete: bool = True,
        pending: str | None = None,
        interventions_complete: bool = True,
        observed_at: datetime = T0,
        project_id: str | None = "alpha",
        activity_label: str | None = None,
    ) -> OpenCodeObservation:
        sessions: tuple[Session, ...]
        blockers: tuple[Blocker, ...] = ()
        events: tuple[Event, ...] = ()
        if native_id is None:
            sessions = ()
        else:
            adapter_id = f"{ADAPTER_NAME}:open-main"
            session_id = f"{adapter_id}/{native_id}"
            lifecycle = Lifecycle.BLOCKED if pending is not None else Lifecycle.RUNNING
            sessions = (
                Session(
                    id=session_id,
                    adapter_instance_id=adapter_id,
                    native_id=native_id,
                    work_id=native_id,
                    project_id=project_id,
                    lifecycle=lifecycle,
                    freshness=Freshness.FRESH,
                    observed_at=observed_at,
                    evidence=(
                        Evidence(
                            source_kind=ADAPTER_NAME,
                            source_id="open-main",
                            field_version="opencode-session-active-v1",
                            observed_at=observed_at,
                        ),
                    ),
                ),
            )
            if activity_label is not None:
                events = (
                    Event(
                        id=f"{adapter_id}/{native_id}/activity",
                        source_id="open-main",
                        kind="session.activity",
                        entity_id=session_id,
                        observed_at=observed_at,
                        occurred_at=observed_at,
                        payload={
                            "kind": "task",
                            "label": activity_label,
                            "state": "RUNNING",
                        },
                    ),
                )
            if pending is not None:
                reason = (
                    "opencode_pending_permission"
                    if pending == "permission"
                    else "opencode_pending_form"
                )
                summary = (
                    "waiting for permission"
                    if pending == "permission"
                    else "waiting for input"
                )
                blockers = (
                    Blocker(
                        id=f"{adapter_id}/{native_id}/{pending}",
                        reason=reason,
                        summary=summary,
                        session_id=session_id,
                        project_id=project_id,
                        observed_at=observed_at,
                    ),
                )
        return OpenCodeObservation(
            sessions=sessions,
            blockers=blockers,
            events=events,
            health=SourceHealth(
                source_id="open-main",
                status=SourceStatus.OK,
                observed_at=observed_at,
            ),
            complete=complete,
            interventions_complete=interventions_complete,
            version=TEST_VERSION,
        )

    def test_runtime_projects_running_session_into_cached_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            clock = FakeClock()
            app = ByteApp(
                self._config(),
                None,
                root / "state.json",
                monotonic=clock.monotonic,
                utcnow=clock.utcnow,
                sleep=lambda _: None,
            )

            with patch(
                "byte_bot.app.observe_opencode",
                return_value=self._observation(),
            ) as observe:
                self.assertTrue(app.collect_due())

            observe.assert_called_once()
            snapshot = app.current_snapshot
            self.assertIsNotNone(snapshot)
            assert snapshot is not None
            self.assertEqual(len(snapshot.sessions), 1)
            self.assertEqual(snapshot.sessions[0].project_id, "alpha")
            self.assertEqual(snapshot.sessions[0].lifecycle, Lifecycle.RUNNING)
            self.assertIn(
                f"{ADAPTER_NAME}:open-main",
                snapshot.projects[0].adapter_instance_ids,
            )
            rendered = route_cached_query(
                snapshot,
                verb=CachedQueryVerb.STATUS,
                configured_project_ids=("alpha",),
                project_id="alpha",
                now=clock.utcnow(),
            ).text
            self.assertIn("Alpha · status", rendered)
            self.assertIn("Workers: RUNNING 1", rendered)
            self.assertIn("Source health: OK", rendered)

    def test_runtime_projects_coarse_activity_into_dashboard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            clock = FakeClock()
            app = ByteApp(
                self._config(),
                None,
                root / "state.json",
                monotonic=clock.monotonic,
                utcnow=clock.utcnow,
                sleep=lambda _: None,
            )

            with patch(
                "byte_bot.app.observe_opencode",
                return_value=self._observation(activity_label="thinking"),
            ):
                self.assertTrue(app.collect_due())

            snapshot = app.current_snapshot
            self.assertIsNotNone(snapshot)
            assert snapshot is not None
            self.assertEqual(len(snapshot.events), 1)
            self.assertEqual(snapshot.events[0].payload["label"], "thinking")
            dashboard = build_dashboard_model(snapshot, now=clock.utcnow())
            self.assertEqual(len(dashboard.projects), 1)
            self.assertIsNotNone(dashboard.projects[0].agents[0].activity)
            assert dashboard.projects[0].agents[0].activity is not None
            self.assertEqual(dashboard.projects[0].agents[0].activity.label, "thinking")

    def test_unmatched_machine_session_is_local_only_unassigned(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            clock = FakeClock()
            app = ByteApp(
                self._config(telegram=True),
                None,
                root / "state.json",
                monotonic=clock.monotonic,
                utcnow=clock.utcnow,
                sleep=lambda _: None,
            )
            app.state["chat_id"] = 101
            app.state["user_id"] = 202
            app.state["pairing_generation"] = 1

            with patch(
                "byte_bot.app.observe_opencode",
                side_effect=[
                    self._observation(project_id=None),
                    self._observation(
                        project_id=None,
                        pending="permission",
                        observed_at=T0 + timedelta(seconds=5),
                    ),
                ],
            ):
                self.assertTrue(app.collect_due())
                first = app.current_snapshot
                assert first is not None
                self.assertNotEqual(first.sessions[0].project_id, "alpha")
                unassigned = next(
                    project
                    for project in first.projects
                    if project.label == "Other / unassigned"
                )
                self.assertEqual(first.sessions[0].project_id, unassigned.id)

                local = route_cached_query(
                    first,
                    verb=CachedQueryVerb.AGENTS,
                    configured_project_ids=tuple(project.id for project in first.projects),
                    now=clock.utcnow(),
                ).text
                self.assertIn("Other / unassigned · agents", local)
                self.assertIn("OpenCode session 1", local)

                remote = route_cached_query(
                    first,
                    verb=CachedQueryVerb.AGENTS,
                    configured_project_ids=("alpha",),
                    now=clock.utcnow(),
                ).text
                self.assertNotIn("Other / unassigned", remote)
                self.assertNotIn("OpenCode session 1", remote)

                clock.advance(5)
                self.assertTrue(app.collect_due())

            self.assertEqual(app._remote_project_ids(), frozenset({"alpha"}))
            self.assertNotIn(unassigned.id, app._remote_project_ids())
            self.assertEqual(len(app._notification_state.items), 1)
            notification = app._notification_state.items[0]
            self.assertIsNone(notification.project_id)
            self.assertEqual(notification.payload_dict.get("kind"), "blocker_opened")
            rendered = render_notification(notification, None)
            self.assertIn("Unassigned agent needs you", rendered)
            self.assertNotIn(unassigned.id, rendered)
            self.assertNotIn("project-fixture", rendered)

    def test_pending_permission_surfaces_and_clears_on_complete_poll(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            clock = FakeClock()
            app = ByteApp(
                self._config(),
                None,
                root / "state.json",
                monotonic=clock.monotonic,
                utcnow=clock.utcnow,
                sleep=lambda _: None,
            )

            with patch(
                "byte_bot.app.observe_opencode",
                side_effect=[
                    self._observation(pending="permission"),
                    self._observation(observed_at=T0 + timedelta(seconds=5)),
                ],
            ):
                self.assertTrue(app.collect_due())
                blocked = app.current_snapshot
                assert blocked is not None
                self.assertEqual(blocked.sessions[0].lifecycle, Lifecycle.BLOCKED)
                self.assertEqual(len(blocked.blockers), 1)
                self.assertIsNone(blocked.blockers[0].resolved_at)

                agents = route_cached_query(
                    blocked,
                    verb=CachedQueryVerb.AGENTS,
                    configured_project_ids=("alpha",),
                    project_id="alpha",
                    now=clock.utcnow(),
                ).text
                self.assertIn("waiting for permission", agents)
                self.assertNotIn("req-", agents)
                project = build_dashboard_model(
                    blocked,
                    now=clock.utcnow(),
                ).projects[0]
                self.assertEqual(project.agents[0].intervention, "waiting for permission")
                self.assertIn("waiting for permission", project.attention[0].text)

                clock.advance(5)
                self.assertTrue(app.collect_due())

            cleared = app.current_snapshot
            assert cleared is not None
            self.assertEqual(cleared.sessions[0].lifecycle, Lifecycle.RUNNING)
            self.assertEqual(len(cleared.blockers), 1)
            self.assertIsNotNone(cleared.blockers[0].resolved_at)
            project = build_dashboard_model(
                cleared,
                now=clock.utcnow(),
            ).projects[0]
            self.assertIsNone(project.agents[0].intervention)
            self.assertFalse(
                any("waiting for permission" in item.text for item in project.attention)
            )

    def test_complete_empty_active_map_removes_session_without_done_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            clock = FakeClock()
            app = ByteApp(
                self._config(),
                None,
                root / "state.json",
                monotonic=clock.monotonic,
                utcnow=clock.utcnow,
                sleep=lambda _: None,
            )

            with patch(
                "byte_bot.app.observe_opencode",
                side_effect=[
                    self._observation(),
                    self._observation(native_id=None),
                ],
            ):
                self.assertTrue(app.collect_due())
                self.assertEqual(len(app.current_snapshot.sessions), 1)
                clock.advance(5)
                self.assertTrue(app.collect_due())

            snapshot = app.current_snapshot
            self.assertIsNotNone(snapshot)
            assert snapshot is not None
            self.assertFalse(snapshot.sessions)
            terminal = {
                Lifecycle.DONE,
                Lifecycle.FAILED,
                Lifecycle.SUPERSEDED,
            }
            self.assertFalse(any(session.lifecycle in terminal for session in snapshot.sessions))


if __name__ == "__main__":
    unittest.main()
