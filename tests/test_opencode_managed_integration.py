from __future__ import annotations

import unittest

from byte_bot.adapters.opencode_http import (
    ACTIVE_PATH,
    FORM_SUFFIX,
    INFO_PATH,
    MESSAGE_SUFFIX,
    PERMISSION_SUFFIX,
    _OpenCodeFailure,
    observe_opencode,
)
from byte_bot.adapters.opencode_service import ManagedOpenCodeEndpoint
from byte_bot.model import Lifecycle, SourceStatus

EXPLICIT = "http://127.0.0.1:49375"
DISCOVERED = "http://127.0.0.1:49374"
SECRET = "managed-secret"
SESSION = "ses-managed"


class OpenCodeManagedIntegrationTests(unittest.TestCase):
    def _fetch(self, calls):
        def fetch(origin, path, password, timeout):
            calls.append((origin, path, password))
            if origin == EXPLICIT and path == INFO_PATH:
                raise _OpenCodeFailure("unauthorized", "OpenCode HTTP request failed")
            if path == INFO_PATH:
                return {"version": "2.0.14", "pid": 321, "urls": [DISCOVERED]}
            if path == ACTIVE_PATH:
                return {"data": {SESSION: {"type": "running"}}}
            if path == f"/api/session/{SESSION}":
                return {
                    "data": {
                        "id": SESSION,
                        "projectID": "fixture",
                        "model": {"id": "model", "providerID": "opencode"},
                        "tokens": {
                            "input": 1,
                            "output": 2,
                            "reasoning": 0,
                            "cache": {"read": 0, "write": 0},
                        },
                        "cost": 0,
                        "time": {"created": 1, "updated": 2},
                        "location": {"directory": "/workspace/project"},
                    }
                }
            if path.endswith((PERMISSION_SUFFIX, FORM_SUFFIX)):
                return {"data": []}
            if MESSAGE_SUFFIX in path:
                return {"data": [], "cursor": {"previous": None, "next": None}}
            raise AssertionError(path)

        return fetch

    def test_legacy_url_falls_back_to_discovered_managed_service(self) -> None:
        calls = []
        candidate = ManagedOpenCodeEndpoint(
            url=DISCOVERED,
            password=SECRET,
            pid=321,
            version="2.0.14",
            contract="service-json-v1",
        )
        result = observe_opencode(
            source_id="open-main",
            base_url=EXPLICIT,
            fetch_json=self._fetch(calls),
            discover_services=lambda: (candidate,),
        )
        self.assertEqual(result.health.status, SourceStatus.OK)
        self.assertEqual(result.version, "2.0.14")
        self.assertEqual(len(result.sessions), 1)
        self.assertEqual(result.sessions[0].lifecycle, Lifecycle.RUNNING)
        self.assertEqual(calls[0], (EXPLICIT, INFO_PATH, None))
        self.assertTrue(all(password == SECRET for _, _, password in calls[1:]))

    def test_managed_only_source_needs_no_configured_url(self) -> None:
        calls = []
        candidate = ManagedOpenCodeEndpoint(
            url=DISCOVERED,
            password=SECRET,
            pid=321,
            version="2.0.14",
            contract="service-json-v1",
        )
        result = observe_opencode(
            source_id="open-main",
            base_url=None,
            fetch_json=self._fetch(calls),
            discover_services=lambda: (candidate,),
        )
        self.assertEqual(result.health.status, SourceStatus.OK)
        self.assertTrue(calls)
        self.assertTrue(all(origin == DISCOVERED for origin, _, _ in calls))
        self.assertTrue(all(password == SECRET for _, _, password in calls))

    def test_registration_pid_mismatch_fails_closed_without_secret_leak(self) -> None:
        def fetch(origin, path, password, timeout):
            self.assertEqual(password, SECRET)
            return {"version": "2.0.14", "pid": 999, "urls": [DISCOVERED]}

        candidate = ManagedOpenCodeEndpoint(
            url=DISCOVERED,
            password=SECRET,
            pid=321,
            version="2.0.14",
            contract="service-json-v1",
        )
        result = observe_opencode(
            source_id="open-main",
            base_url=None,
            fetch_json=fetch,
            discover_services=lambda: (candidate,),
        )
        self.assertEqual(result.health.status, SourceStatus.ERROR)
        self.assertEqual(result.errors[0].code, "managed_service_stale")
        self.assertNotIn(SECRET, repr(result))

    def test_no_registration_uses_single_v1_compatibility_endpoint(self) -> None:
        calls = []

        def fetch(origin, path, password, timeout):
            calls.append((origin, path, password))
            self.assertEqual(origin, EXPLICIT)
            self.assertIsNone(password)
            if path == INFO_PATH:
                raise _OpenCodeFailure("http_error", "OpenCode HTTP request failed")
            if path == "/global/health":
                return {"healthy": True, "version": "1.18.31"}
            if path == ACTIVE_PATH:
                return {"data": {}}
            if path == "/session/status":
                return {}
            raise AssertionError(path)

        result = observe_opencode(
            source_id="open-main",
            base_url=None,
            fetch_json=fetch,
            discover_services=lambda: (),
        )
        self.assertEqual(result.health.status, SourceStatus.OK)
        self.assertEqual(result.version, "1.18.31")
        self.assertTrue(calls)
        self.assertTrue(all(origin == EXPLICIT for origin, _, _ in calls))

    def test_managed_non_loopback_registration_fails_before_network(self) -> None:
        candidate = ManagedOpenCodeEndpoint(
            url="http://192.0.2.4:49375",
            password=SECRET,
            pid=321,
            version="2.0.14",
            contract="service-json-v1",
        )
        result = observe_opencode(
            source_id="open-main",
            base_url=None,
            fetch_json=lambda *args: self.fail("network must not be contacted"),
            discover_services=lambda: (candidate,),
        )
        self.assertEqual(result.health.status, SourceStatus.ERROR)
        self.assertEqual(result.errors[0].code, "managed_service_invalid")
        self.assertNotIn(SECRET, repr(result))

    def test_successful_explicit_source_does_not_touch_managed_discovery(self) -> None:
        calls = []

        def fetch(origin, path, password, timeout):
            calls.append(path)
            if path == INFO_PATH:
                return {"version": "2.0.14"}
            if path == ACTIVE_PATH:
                return {"data": {}}
            raise AssertionError(path)

        result = observe_opencode(
            source_id="open-main",
            base_url=EXPLICIT,
            fetch_json=fetch,
            discover_services=lambda: (_ for _ in ()).throw(
                AssertionError("managed discovery should not run")
            ),
        )
        self.assertEqual(result.health.status, SourceStatus.OK)
        self.assertEqual(calls, [INFO_PATH, ACTIVE_PATH])
