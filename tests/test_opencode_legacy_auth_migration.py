from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from byte_bot.adapters.opencode_service import (
    ManagedOpenCodeEndpoint,
    OpenCodeServiceDiscoveryError,
)
from byte_bot.cli import main
from byte_bot.config import (
    load_config,
    migrate_legacy_opencode_auth,
    migrate_matching_opencode_base_url,
)
from byte_bot.storage import (
    UnsafePathError,
    write_private_json,
    write_private_text,
)


def _legacy_config(secret: Path) -> dict[str, object]:
    return {
        "schema": 2,
        "machine_name": "fixture",
        "collection_seconds": 5,
        "projects": [],
        "sources": [
            {
                "id": "opencode",
                "adapter": "opencode-http",
                "base_url": "http://127.0.0.1:49375",
                "password_file": str(secret),
            }
        ],
        "transports": [],
    }


class OpenCodeLegacyAuthMigrationTests(unittest.TestCase):
    def test_byte_local_credential_migrates_to_managed_and_is_deleted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "config.json"
            secret = root / "opencode.password"
            write_private_text(secret, "legacy-secret")
            write_private_json(config, _legacy_config(secret))

            parsed = load_config(config)

            self.assertIsNone(parsed.sources[0].base_url)
            self.assertFalse(secret.exists())
            raw = json.loads(config.read_text(encoding="utf-8"))
            source = raw["sources"][0]
            self.assertNotIn("password_file", source)
            self.assertNotIn("base_url", source)

    def test_version_startup_migrates_before_reporting_version(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "config.json"
            secret = root / "opencode.password"
            write_private_text(secret, "legacy-secret")
            write_private_json(config, _legacy_config(secret))
            output = io.StringIO()

            with (
                patch.dict(os.environ, {"BYTE_BOT_CONFIG": str(config)}, clear=False),
                contextlib.redirect_stdout(output),
                self.assertRaises(SystemExit) as caught,
            ):
                main(["--version"])

            self.assertEqual(caught.exception.code, 0)
            self.assertRegex(output.getvalue(), r"^byte-bot [0-9]+\.[0-9]+\.[0-9]+")
            self.assertFalse(secret.exists())
            raw = json.loads(config.read_text(encoding="utf-8"))
            self.assertNotIn("password_file", raw["sources"][0])
            self.assertNotIn("base_url", raw["sources"][0])

    def test_missing_legacy_secret_still_migrates_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "config.json"
            secret = root / "opencode.password"
            write_private_json(config, _legacy_config(secret))

            self.assertTrue(migrate_legacy_opencode_auth(config))
            self.assertFalse(secret.exists())
            self.assertFalse(migrate_legacy_opencode_auth(config))
            parsed = load_config(config)
            self.assertIsNone(parsed.sources[0].base_url)

    def test_orphaned_byte_local_credential_is_removed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "config.json"
            secret = root / "opencode.password"
            write_private_text(secret, "orphaned-secret")
            write_private_json(
                config,
                {
                    "schema": 2,
                    "machine_name": "fixture",
                    "collection_seconds": 5,
                    "projects": [],
                    "sources": [{"id": "opencode", "adapter": "opencode-http"}],
                    "transports": [],
                },
            )

            self.assertTrue(migrate_legacy_opencode_auth(config))
            self.assertFalse(secret.exists())
            self.assertFalse(migrate_legacy_opencode_auth(config))

    def test_matching_fixed_url_migrates_to_managed_discovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "config.json"
            write_private_json(
                config,
                {
                    "schema": 2,
                    "machine_name": "fixture",
                    "collection_seconds": 5,
                    "projects": [],
                    "sources": [
                        {
                            "id": "opencode-local",
                            "adapter": "opencode-http",
                            "base_url": "http://127.0.0.1:49375",
                        }
                    ],
                    "transports": [],
                },
            )
            endpoint = ManagedOpenCodeEndpoint(
                url="http://127.0.0.1:49375",
                password="managed-secret",
                pid=123,
                version="2.0.15",
                contract="service-json-v1",
            )

            with patch(
                "byte_bot.config.discover_managed_services",
                return_value=(endpoint,),
            ):
                self.assertTrue(migrate_matching_opencode_base_url(config))

            raw = json.loads(config.read_text(encoding="utf-8"))
            self.assertNotIn("base_url", raw["sources"][0])
            self.assertIsNone(load_config(config).sources[0].base_url)

    def test_mismatched_fixed_url_remains_explicit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "config.json"
            write_private_json(
                config,
                {
                    "schema": 2,
                    "machine_name": "fixture",
                    "collection_seconds": 5,
                    "projects": [],
                    "sources": [
                        {
                            "id": "opencode-local",
                            "adapter": "opencode-http",
                            "base_url": "http://127.0.0.1:49374",
                        }
                    ],
                    "transports": [],
                },
            )
            endpoint = ManagedOpenCodeEndpoint(
                url="http://127.0.0.1:49375",
                password="managed-secret",
                pid=123,
                version="2.0.15",
                contract="service-json-v1",
            )
            before = config.read_bytes()

            with patch(
                "byte_bot.config.discover_managed_services",
                return_value=(endpoint,),
            ):
                self.assertFalse(migrate_matching_opencode_base_url(config))

            self.assertEqual(config.read_bytes(), before)

    def test_unsafe_managed_registration_leaves_fixed_url_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "config.json"
            write_private_json(
                config,
                {
                    "schema": 2,
                    "machine_name": "fixture",
                    "collection_seconds": 5,
                    "projects": [],
                    "sources": [
                        {
                            "id": "opencode-local",
                            "adapter": "opencode-http",
                            "base_url": "http://127.0.0.1:49375",
                        }
                    ],
                    "transports": [],
                },
            )
            before = config.read_bytes()

            with patch(
                "byte_bot.config.discover_managed_services",
                side_effect=OpenCodeServiceDiscoveryError(
                    "managed_service_unsafe",
                    "unsafe fixture",
                ),
            ):
                self.assertFalse(migrate_matching_opencode_base_url(config))

            self.assertEqual(config.read_bytes(), before)

    def test_version_startup_migrates_matching_fixed_url(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "config.json"
            write_private_json(
                config,
                {
                    "schema": 2,
                    "machine_name": "fixture",
                    "collection_seconds": 5,
                    "projects": [],
                    "sources": [
                        {
                            "id": "opencode-local",
                            "adapter": "opencode-http",
                            "base_url": "http://127.0.0.1:49375",
                        }
                    ],
                    "transports": [],
                },
            )
            endpoint = ManagedOpenCodeEndpoint(
                url="http://127.0.0.1:49375",
                password="managed-secret",
                pid=123,
                version="2.0.15",
                contract="service-json-v1",
            )
            output = io.StringIO()

            with (
                patch.dict(os.environ, {"BYTE_BOT_CONFIG": str(config)}, clear=False),
                patch(
                    "byte_bot.config.discover_managed_services",
                    return_value=(endpoint,),
                ),
                contextlib.redirect_stdout(output),
                self.assertRaises(SystemExit) as caught,
            ):
                main(["--version"])

            self.assertEqual(caught.exception.code, 0)
            raw = json.loads(config.read_text(encoding="utf-8"))
            self.assertNotIn("base_url", raw["sources"][0])

    def test_invalid_config_never_triggers_orphan_secret_deletion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "config.json"
            secret = root / "opencode.password"
            write_private_text(secret, "preserve-me")
            write_private_json(config, {"schema": 999})

            with self.assertRaisesRegex(ValueError, "unsupported config schema"):
                migrate_legacy_opencode_auth(config)

            self.assertTrue(secret.exists())

    def test_external_credential_path_is_never_deleted_or_reinterpreted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_dir = root / "config"
            config_dir.mkdir(mode=0o700)
            config = config_dir / "config.json"
            external = root / "external-opencode.password"
            write_private_text(external, "external-secret")
            write_private_json(config, _legacy_config(external))
            before = config.read_bytes()

            with self.assertRaisesRegex(ValueError, "no longer supported"):
                migrate_legacy_opencode_auth(config)

            self.assertTrue(external.exists())
            self.assertEqual(config.read_bytes(), before)

    @unittest.skipUnless(hasattr(os, "symlink"), "symlink support required")
    def test_symlinked_byte_local_credential_fails_before_config_rewrite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "config.json"
            target = root / "actual-secret"
            write_private_text(target, "secret")
            secret = root / "opencode.password"
            os.symlink(target, secret)
            write_private_json(config, _legacy_config(secret))
            before = config.read_bytes()

            with self.assertRaises(UnsafePathError):
                migrate_legacy_opencode_auth(config)

            self.assertTrue(secret.is_symlink())
            self.assertTrue(target.exists())
            self.assertEqual(config.read_bytes(), before)

    @unittest.skipUnless(os.name == "posix", "POSIX mode gate")
    def test_permissive_byte_local_credential_fails_before_config_rewrite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "config.json"
            secret = root / "opencode.password"
            write_private_text(secret, "secret")
            secret.chmod(0o644)
            write_private_json(config, _legacy_config(secret))
            before = config.read_bytes()

            with self.assertRaises(PermissionError):
                migrate_legacy_opencode_auth(config)

            self.assertTrue(secret.exists())
            self.assertEqual(config.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
