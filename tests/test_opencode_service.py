from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from byte_bot.adapters.opencode_service import (
    OpenCodeServiceDiscoveryError,
    discover_managed_services,
    state_directory,
)


def _write_private(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(value, str):
        path.write_text(value, encoding="utf-8")
    else:
        path.write_text(json.dumps(value), encoding="utf-8")
    if os.name == "posix":
        path.chmod(0o600)


class OpenCodeManagedServiceTests(unittest.TestCase):
    def test_released_service_registration_is_discovered(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "opencode"
            _write_private(
                root / "service.json",
                {
                    "id": "fixture",
                    "version": "2.0.14",
                    "url": "http://127.0.0.1:49374",
                    "pid": 1234,
                    "password": "private-fixture",
                },
            )
            found = discover_managed_services(directory=root)
            self.assertEqual(len(found), 1)
            self.assertEqual(found[0].url, "http://127.0.0.1:49374")
            self.assertEqual(found[0].pid, 1234)
            self.assertEqual(found[0].version, "2.0.14")
            self.assertEqual(found[0].contract, "service-json-v1")
            self.assertEqual(found[0].password, "private-fixture")
            self.assertNotIn("private-fixture", repr(found[0]))

    def test_split_registration_contract_is_discovered(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "opencode"
            _write_private(
                root / "server.json",
                {
                    "id": "fixture",
                    "version": "2.1.0",
                    "url": "http://127.0.0.1:49380",
                    "pid": 5678,
                },
            )
            _write_private(root / "password", "private-split")
            found = discover_managed_services(directory=root)
            self.assertEqual(len(found), 1)
            self.assertEqual(found[0].contract, "server-json-password-v1")
            self.assertEqual(found[0].password, "private-split")

    def test_missing_registration_is_not_an_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            found = discover_managed_services(directory=Path(tmp) / "opencode")
            self.assertEqual(found, ())

    def test_relative_xdg_state_home_is_rejected(self) -> None:
        with self.assertRaises(OpenCodeServiceDiscoveryError) as caught:
            state_directory(environ={"XDG_STATE_HOME": "relative/state"}, home=Path("/home/u"))
        self.assertEqual(caught.exception.code, "managed_service_invalid")

    @unittest.skipUnless(os.name == "posix", "POSIX permission contract")
    def test_group_readable_registration_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "opencode"
            path = root / "service.json"
            _write_private(
                path,
                {
                    "version": "2.0.14",
                    "url": "http://127.0.0.1:49375",
                    "pid": 1,
                    "password": "private-fixture",
                },
            )
            path.chmod(0o640)
            with self.assertRaises(OpenCodeServiceDiscoveryError) as caught:
                discover_managed_services(directory=root)
            self.assertEqual(caught.exception.code, "managed_service_unsafe")

    @unittest.skipUnless(os.name == "posix", "POSIX symlink contract")
    def test_symlink_registration_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "opencode"
            target = Path(tmp) / "real.json"
            _write_private(
                target,
                {
                    "version": "2.0.14",
                    "url": "http://127.0.0.1:49375",
                    "pid": 1,
                    "password": "private-fixture",
                },
            )
            root.mkdir(parents=True, exist_ok=True)
            (root / "service.json").symlink_to(target)
            with self.assertRaises(OpenCodeServiceDiscoveryError) as caught:
                discover_managed_services(directory=root)
            self.assertEqual(caught.exception.code, "managed_service_unsafe")

    @unittest.skipUnless(os.name == "posix", "POSIX ownership contract")
    def test_registration_owned_by_another_uid_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "opencode"
            _write_private(
                root / "service.json",
                {
                    "version": "2.0.14",
                    "url": "http://127.0.0.1:49375",
                    "pid": 1,
                    "password": "private-fixture",
                },
            )
            with (
                patch("byte_bot.storage._euid", return_value=os.geteuid() + 1),
                self.assertRaises(OpenCodeServiceDiscoveryError) as caught,
            ):
                discover_managed_services(directory=root)
            self.assertEqual(caught.exception.code, "managed_service_unsafe")

    def test_oversized_registration_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "opencode"
            path = root / "service.json"
            _write_private(path, "{" + (" " * 9000) + "}")
            with self.assertRaises(OpenCodeServiceDiscoveryError) as caught:
                discover_managed_services(directory=root)
            self.assertEqual(caught.exception.code, "managed_service_unsafe")

    @unittest.skipUnless(os.name == "posix", "POSIX permission contract")
    def test_split_password_must_be_private(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "opencode"
            _write_private(
                root / "server.json",
                {
                    "version": "2.1.0",
                    "url": "http://127.0.0.1:49380",
                    "pid": 2,
                },
            )
            secret = root / "password"
            _write_private(secret, "private-split")
            secret.chmod(0o644)
            with self.assertRaises(OpenCodeServiceDiscoveryError) as caught:
                discover_managed_services(directory=root)
            self.assertEqual(caught.exception.code, "managed_service_unsafe")

    def test_credential_control_characters_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "opencode"
            _write_private(
                root / "service.json",
                {
                    "version": "2.0.14",
                    "url": "http://127.0.0.1:49375",
                    "pid": 1,
                    "password": "bad\nsecret",
                },
            )
            with self.assertRaises(OpenCodeServiceDiscoveryError) as caught:
                discover_managed_services(directory=root)
            self.assertEqual(caught.exception.code, "managed_service_invalid")
