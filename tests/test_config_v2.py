"""B20 strict schema-2 config and explicit v1 migration tests."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import byte_bot.cli as cli
import byte_bot.migration as migration_module
from byte_bot.app import ByteApp, config_legacy_consent
from byte_bot.config import (
    SCHEMA_V2,
    bootstrap_config,
    config_path,
    load_config,
    state_path,
    token_path,
)
from byte_bot.disclosure import (
    LegacyConsent,
    LegacySourceConsent,
    consent_path_for_state,
)
from byte_bot.migration import (
    apply_config_v1_migration,
    plan_config_v1_migration,
)
from byte_bot.storage import load_json, write_private_json


class FakeTelegram:
    def __init__(self) -> None:
        self.messages: list[tuple[int, str]] = []

    def send_message(self, chat_id: int, text: str) -> None:
        self.messages.append((chat_id, text))


class Schema2ConfigTests(unittest.TestCase):
    def _write(self, root: Path, payload: object) -> Path:
        path = root / "config.json"
        write_private_json(path, payload)  # type: ignore[arg-type]
        return path

    def test_bootstrap_creates_schema_two_for_new_install(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "private" / "config.json"
            bootstrap_config(path)
            raw = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(raw["schema"], 2)
            self.assertEqual(raw["projects"], [])
            self.assertEqual(raw["sources"], [])
            self.assertEqual(raw["transports"], [])

    def test_documented_schema_two_example_loads_strictly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project_root = root / "project"
            project_root.mkdir()
            source_file = project_root / "status.json"
            source_file.write_text("{}", encoding="utf-8")
            payload = {
                "schema": 2,
                "machine_name": "Development box",
                "collection_seconds": 5,
                "projects": [
                    {
                        "id": "demo",
                        "name": "Demo",
                        "roots": [str(project_root.resolve())],
                    }
                ],
                "sources": [
                    {
                        "id": "demo-events",
                        "adapter": "structured-file",
                        "project_id": "demo",
                        "path": str(source_file.resolve()),
                        "format": "snapshot-v1",
                    }
                ],
                "transports": [
                    {
                        "id": "mobile",
                        "type": "telegram",
                        "enabled": False,
                        "token_file": "telegram.token",
                        "projects": ["demo"],
                        "include": [
                            "project_label",
                            "worker_label",
                            "state",
                            "checks",
                        ],
                    }
                ],
            }
            config = load_config(self._write(root, payload))
            self.assertEqual(config.schema, SCHEMA_V2)
            self.assertEqual(config.machine_name, "Development box")
            self.assertEqual(config.collection_seconds, 5.0)
            self.assertEqual(config.projects[0].roots, (str(project_root.resolve()),))
            self.assertEqual(config.sources[0].adapter, "structured-file")
            self.assertEqual(config.sources[0].format, "snapshot-v1")
            self.assertEqual(config.transports[0].transport_id, "mobile")
            self.assertFalse(config.transports[0].enabled)

    def test_schema_two_legacy_source_projects_into_current_runtime(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            journal = root / "events.log"
            journal.write_text("", encoding="utf-8")
            payload = {
                "schema": 2,
                "projects": [{"id": "alpha", "name": "Alpha", "roots": []}],
                "sources": [
                    {
                        "id": "legacy:alpha",
                        "adapter": "legacy-command",
                        "project_id": "alpha",
                        "status_command": ["echo", "status"],
                        "agents_command": ["echo", "agents"],
                        "journal": str(journal.resolve()),
                        "command_timeout_seconds": 9,
                        "telegram_status_command": ["old-mobile"],
                    }
                ],
                "transports": [],
            }
            config = load_config(self._write(root, payload))
            project = config.projects[0]
            self.assertEqual(project.status_command, ("echo", "status"))
            self.assertEqual(project.agents_command, ("echo", "agents"))
            self.assertEqual(project.journal, journal.resolve())
            self.assertEqual(project.command_timeout_seconds, 9)
            self.assertEqual(project.telegram_status_command, ("old-mobile",))


    def test_structured_source_id_matches_runtime_protocol_bounds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base = {
                "schema": 2,
                "projects": [],
                "transports": [],
            }
            for bad_id in ("x" * 129, "source\tprivate"):
                with self.subTest(bad_id=repr(bad_id)):
                    payload = {
                        **base,
                        "sources": [
                            {
                                "id": bad_id,
                                "adapter": "structured-file",
                                "path": str((root / "status.json").resolve()),
                                "format": "snapshot-v1",
                            }
                        ],
                    }
                    with self.assertRaisesRegex(
                        ValueError,
                        "control-free id <=128 characters",
                    ):
                        load_config(self._write(root, payload))

            legacy = {
                **base,
                "sources": [
                    {
                        "id": "x" * 129,
                        "adapter": "legacy-command",
                        "status_command": ["echo", "status"],
                    }
                ],
            }
            config = load_config(self._write(root, legacy))
            self.assertEqual(len(config.sources[0].source_id), 129)

    def test_schema_two_rejects_unknown_fields_at_each_level(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cases = [
                (
                    {
                        "schema": 2,
                        "projects": [],
                        "sources": [],
                        "transports": [],
                        "typo": 1,
                    },
                    "config contains unknown key",
                ),
                (
                    {
                        "schema": 2,
                        "projects": [{"id": "a", "typo": 1}],
                        "sources": [],
                        "transports": [],
                    },
                    r"projects\[0\] contains unknown key",
                ),
                (
                    {
                        "schema": 2,
                        "projects": [],
                        "sources": [
                            {
                                "id": "s",
                                "adapter": "structured-file",
                                "path": "/tmp/status.json",
                                "format": "snapshot-v1",
                                "typo": 1,
                            }
                        ],
                        "transports": [],
                    },
                    r"sources\[0\] contains unknown key",
                ),
                (
                    {
                        "schema": 2,
                        "projects": [],
                        "sources": [],
                        "transports": [
                            {
                                "id": "t",
                                "type": "telegram",
                                "typo": 1,
                            }
                        ],
                    },
                    r"transports\[0\] contains unknown key",
                ),
            ]
            for payload, expected in cases:
                with (
                    self.subTest(expected=expected),
                    self.assertRaisesRegex(ValueError, expected),
                ):
                    load_config(self._write(root, payload))

    def test_schema_two_rejects_bad_refs_duplicate_ids_and_unsafe_token_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cases = [
                {
                    "schema": 2,
                    "projects": [],
                    "sources": [
                        {
                            "id": "s",
                            "adapter": "legacy-command",
                            "project_id": "missing",
                            "status_command": ["echo"],
                        }
                    ],
                    "transports": [],
                },
                {
                    "schema": 2,
                    "projects": [],
                    "sources": [
                        {
                            "id": "S",
                            "adapter": "legacy-command",
                            "status_command": ["echo"],
                        },
                        {
                            "id": "s",
                            "adapter": "legacy-command",
                            "status_command": ["echo"],
                        },
                    ],
                    "transports": [],
                },
                {
                    "schema": 2,
                    "projects": [],
                    "sources": [],
                    "transports": [
                        {
                            "id": "mobile",
                            "type": "telegram",
                            "token_file": "../secret",
                        }
                    ],
                },
            ]
            for payload in cases:
                with self.subTest(payload=payload), self.assertRaises(ValueError):
                    load_config(self._write(root, payload))

    def test_absolute_token_path_requires_explicit_loader_confirmation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            payload = {
                "schema": 2,
                "projects": [],
                "sources": [],
                "transports": [
                    {
                        "id": "mobile",
                        "type": "telegram",
                        "token_file": str((root / "token").resolve()),
                    }
                ],
            }
            path = self._write(root, payload)
            with self.assertRaisesRegex(ValueError, "explicit local confirmation"):
                load_config(path)
            config = load_config(path, allow_absolute_token_file=True)
            self.assertTrue(Path(config.transports[0].token_file).is_absolute())

    def test_environment_path_overrides_keep_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.dict(
                os.environ,
                {
                    "BYTE_BOT_CONFIG": str(root / "explicit-config.json"),
                    "BYTE_BOT_STATE": str(root / "explicit-state.json"),
                    "BYTE_BOT_TOKEN_FILE": str(root / "explicit-token"),
                },
                clear=False,
            ):
                self.assertEqual(config_path(), root / "explicit-config.json")
                self.assertEqual(state_path(), root / "explicit-state.json")
                self.assertEqual(token_path(), root / "explicit-token")


class TransportRuntimeTests(unittest.TestCase):
    def _config(
        self,
        root: Path,
        *,
        enabled: bool,
        allowed_projects: list[str],
    ):
        path = root / "config.json"
        payload = {
            "schema": 2,
            "projects": [
                {"id": "Alpha", "name": "Alpha", "roots": []},
                {"id": "Beta", "name": "Beta", "roots": []},
            ],
            "sources": [],
            "transports": [
                {
                    "id": "mobile",
                    "type": "telegram",
                    "enabled": enabled,
                    "token_file": "telegram.token",
                    "projects": allowed_projects,
                    "include": [
                        "project_label",
                        "state",
                        "checks",
                    ],
                    "disclosure_revision": 0,
                }
            ],
        }
        write_private_json(path, payload)
        return path, load_config(path)

    def _state(self, root: Path) -> Path:
        path = root / "state.json"
        write_private_json(
            path,
            {
                "schema": 1,
                "telegram_offset": 0,
                "journal_positions": {},
                "pairing_generation": 1,
                "disclosure_revision": 0,
                "chat_id": 100,
                "user_id": 200,
            },
        )
        return path

    def test_transport_project_refs_are_canonicalized_case_insensitively(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, config = self._config(
                root,
                enabled=True,
                allowed_projects=["alpha"],
            )
            self.assertEqual(config.transports[0].projects, ("Alpha",))

    def test_disabled_transport_is_inactive_and_ignores_remote_messages(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, config = self._config(
                root,
                enabled=False,
                allowed_projects=["Alpha"],
            )
            client = FakeTelegram()
            app = ByteApp(config, client, self._state(root))
            authorization = app._notification_authorization()
            self.assertFalse(authorization.active)
            self.assertEqual(authorization.allowed_projects, frozenset())
            app.handle_message(
                {
                    "text": "/projects",
                    "chat": {"id": 100, "type": "private"},
                    "from": {"id": 200},
                }
            )
            self.assertEqual(client.messages, [])

    def test_enabled_transport_limits_queries_and_notifications_to_allowlist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, config = self._config(
                root,
                enabled=True,
                allowed_projects=["alpha"],
            )
            client = FakeTelegram()
            app = ByteApp(config, client, self._state(root))
            authorization = app._notification_authorization()
            self.assertTrue(authorization.active)
            self.assertEqual(
                authorization.allowed_projects,
                frozenset({"Alpha"}),
            )
            self.assertEqual(app._resolve_remote_project_id("alpha"), "Alpha")
            self.assertIsNone(app._resolve_remote_project_id("beta"))

            app.handle_message(
                {
                    "text": "/projects",
                    "chat": {"id": 100, "type": "private"},
                    "from": {"id": 200},
                }
            )
            self.assertEqual(len(client.messages), 1)
            response = client.messages[0][1]
            self.assertIn("Alpha", response)
            self.assertNotIn("Beta", response)



class MigrationTransactionTests(unittest.TestCase):
    def _files(
        self,
        root: Path,
        *,
        raw_log: bool = False,
        with_cursor: bool = False,
        paired: bool = True,
    ) -> tuple[Path, Path, Path]:
        config_file = root / "config" / "config.json"
        state_file = root / "state" / "state.json"
        config_payload = {
            "schema": 1,
            "poll_timeout_seconds": 17,
            "command_timeout_seconds": 8,
            "projects": [
                {
                    "id": "Alpha",
                    "name": "Alpha Project",
                    "status_command": ["echo", "status"],
                    "agents_command": ["echo", "agents"],
                    "journal": str((root / "events.log").resolve()),
                    "notify_contains": ["worker.start"],
                    "telegram_status_command": ["legacy-mobile"],
                    "command_timeout_seconds": 11,
                }
            ],
        }
        write_private_json(config_file, config_payload)

        state_payload: dict[str, object] = {
            "schema": 1,
            "telegram_offset": 3,
            "journal_positions": {"Alpha": 42} if with_cursor else {},
            "pairing_generation": 3,
            "disclosure_revision": 7,
        }
        if paired:
            state_payload.update({"chat_id": 42, "user_id": 7, "bot_id": 99})
        write_private_json(state_file, state_payload)

        consent_file = consent_path_for_state(state_file)
        consent = LegacyConsent(
            destination_id="telegram:default",
            pairing_generation=3,
            revision=7,
            sources=(
                (
                    "legacy:alpha",
                    LegacySourceConsent(opaque_views=True),
                ),
                (
                    "journal-alpha",
                    LegacySourceConsent(raw_log=raw_log),
                ),
            )
            if raw_log
            else (
                (
                    "legacy:alpha",
                    LegacySourceConsent(opaque_views=True),
                ),
            ),
        )
        write_private_json(consent_file, consent.to_dict())
        return config_file, state_file, consent_file

    def test_plan_maps_v1_and_consent_without_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_file, state_file, consent_file = self._files(root)
            before = config_file.read_bytes()
            plan = plan_config_v1_migration(
                config_file,
                state_file=state_file,
                consent_file=consent_file,
            )
            self.assertEqual(config_file.read_bytes(), before)
            self.assertFalse(plan.already_migrated)
            assert plan.target_config is not None
            self.assertEqual(plan.target_config["schema"], 2)
            source = plan.target_config["sources"][0]
            self.assertEqual(source["id"], "legacy:alpha")
            self.assertEqual(source["command_timeout_seconds"], 11)
            transport = plan.target_config["transports"][0]
            self.assertEqual(transport["poll_timeout_seconds"], 17)
            self.assertTrue(transport["enabled"])
            self.assertTrue(
                transport["legacy_disclosure"]["legacy:alpha"]["opaque_views"]
            )
            self.assertTrue(plan.requires_sensitive_confirmation)

    def test_cancel_and_missing_sensitive_confirmation_leave_authority_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_file, state_file, consent_file = self._files(root)
            plan = plan_config_v1_migration(
                config_file,
                state_file=state_file,
                consent_file=consent_file,
            )
            before = (
                config_file.read_bytes(),
                state_file.read_bytes(),
                consent_file.read_bytes(),
            )
            with self.assertRaisesRegex(ValueError, "explicit confirmation"):
                apply_config_v1_migration(plan, confirmed=False)
            with self.assertRaisesRegex(ValueError, "sensitive-change"):
                apply_config_v1_migration(plan, confirmed=True)
            after = (
                config_file.read_bytes(),
                state_file.read_bytes(),
                consent_file.read_bytes(),
            )
            self.assertEqual(after, before)

    def test_apply_creates_private_backups_rebaselines_old_cursor_and_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_file, state_file, consent_file = self._files(
                root,
                raw_log=True,
                with_cursor=True,
            )
            plan = plan_config_v1_migration(
                config_file,
                state_file=state_file,
                consent_file=consent_file,
            )
            self.assertTrue(
                any("raw-log" in value for value in plan.sensitive_reasons)
            )
            self.assertTrue(
                any("rebaselined" in value for value in plan.sensitive_reasons)
            )
            result = apply_config_v1_migration(
                plan,
                confirmed=True,
                sensitive_confirmed=True,
            )
            self.assertTrue(result.changed)
            self.assertEqual(load_config(config_file).schema, 2)
            self.assertEqual(load_json(state_file)["journal_positions"], {})
            self.assertFalse(consent_file.exists())
            for backup in (
                result.config_backup,
                result.state_backup,
                result.consent_backup,
            ):
                assert backup is not None
                self.assertTrue(backup.exists())
                self.assertEqual(backup.stat().st_mode & 0o777, 0o600)

            migrated = load_config(config_file)
            disclosure = migrated.transports[0].legacy_disclosure_map["legacy:alpha"]
            self.assertTrue(disclosure.opaque_views)
            self.assertTrue(disclosure.raw_log)
            runtime_consent = config_legacy_consent(
                migrated,
                load_json(state_file),
            )
            assert runtime_consent is not None
            self.assertTrue(runtime_consent.allows("legacy:alpha", "status"))
            self.assertTrue(runtime_consent.allows("journal-alpha", "journal"))

            second = plan_config_v1_migration(
                config_file,
                state_file=state_file,
                consent_file=consent_file,
            )
            self.assertTrue(second.already_migrated)
            self.assertFalse(
                apply_config_v1_migration(
                    second,
                    confirmed=True,
                    sensitive_confirmed=True,
                ).changed
            )

    def test_mid_transaction_write_failure_rolls_back_config_state_and_consent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_file, state_file, consent_file = self._files(
                root,
                with_cursor=True,
            )
            plan = plan_config_v1_migration(
                config_file,
                state_file=state_file,
                consent_file=consent_file,
            )
            before = (
                config_file.read_bytes(),
                state_file.read_bytes(),
                consent_file.read_bytes(),
            )
            original_write = migration_module.write_private_json

            def fail_state(path: Path, value: dict[str, object]) -> None:
                if Path(path) == state_file:
                    raise OSError("synthetic state write failure")
                original_write(path, value)

            with (
                patch.object(
                    migration_module,
                    "write_private_json",
                    side_effect=fail_state,
                ),
                self.assertRaisesRegex(OSError, "synthetic state"),
            ):
                apply_config_v1_migration(
                    plan,
                    confirmed=True,
                    sensitive_confirmed=True,
                )

            after = (
                config_file.read_bytes(),
                state_file.read_bytes(),
                consent_file.read_bytes(),
            )
            self.assertEqual(after, before)
            self.assertEqual(load_config(config_file).schema, 1)

    def test_unmappable_consent_source_fails_before_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_file, state_file, consent_file = self._files(root)
            consent = LegacyConsent(
                destination_id="telegram:default",
                pairing_generation=3,
                revision=7,
                sources=(
                    (
                        "unknown-source",
                        LegacySourceConsent(raw_log=True),
                    ),
                ),
            )
            write_private_json(consent_file, consent.to_dict())
            before = config_file.read_bytes()
            with self.assertRaisesRegex(ValueError, "cannot be migrated"):
                plan_config_v1_migration(
                    config_file,
                    state_file=state_file,
                    consent_file=consent_file,
                )
            self.assertEqual(config_file.read_bytes(), before)

    def test_stale_consent_generation_or_revision_refuses_migration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_file, state_file, consent_file = self._files(root)
            state = load_json(state_file)
            state["disclosure_revision"] = 8
            write_private_json(state_file, state)
            before = config_file.read_bytes()
            with self.assertRaisesRegex(ValueError, "does not match current"):
                plan_config_v1_migration(
                    config_file,
                    state_file=state_file,
                    consent_file=consent_file,
                )
            self.assertEqual(config_file.read_bytes(), before)

    def test_setup_migrate_config_uses_writer_lock_preview_and_sensitive_phrase(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_file, state_file, _ = self._files(root)
            original = config_file.read_bytes()

            with (
                patch.object(cli, "config_path", return_value=config_file),
                patch.object(cli, "state_path", return_value=state_file),
                patch("builtins.input", return_value="NO"),
            ):
                self.assertEqual(cli.main(["setup", "--migrate-config"]), 2)
            self.assertEqual(config_file.read_bytes(), original)

            with (
                patch.object(cli, "config_path", return_value=config_file),
                patch.object(cli, "state_path", return_value=state_file),
                patch("builtins.input", return_value="MIGRATE SENSITIVE"),
            ):
                self.assertEqual(cli.main(["setup", "--migrate-config"]), 0)
            self.assertEqual(load_config(config_file).schema, 2)

    def test_schema2_disclosure_updates_config_not_sidecar(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_file, state_file, consent_file = self._files(root)
            plan = plan_config_v1_migration(
                config_file,
                state_file=state_file,
                consent_file=consent_file,
            )
            apply_config_v1_migration(
                plan,
                confirmed=True,
                sensitive_confirmed=True,
            )
            self.assertFalse(consent_file.exists())
            before_state = load_json(state_file)
            before_revision = before_state["disclosure_revision"]

            with (
                patch.object(cli, "config_path", return_value=config_file),
                patch.object(cli, "state_path", return_value=state_file),
                patch("builtins.input", return_value="YES"),
            ):
                self.assertEqual(
                    cli.main(["setup", "--allow-legacy-raw", "Alpha"]),
                    0,
                )

            self.assertFalse(consent_file.exists())
            migrated = load_config(config_file)
            transport = migrated.transports[0]
            self.assertEqual(
                transport.disclosure_revision,
                before_revision + 1,
            )
            self.assertTrue(
                transport.legacy_disclosure_map["legacy:alpha"].raw_log
            )
            self.assertEqual(
                load_json(state_file)["disclosure_revision"],
                before_revision + 1,
            )
            runtime_consent = config_legacy_consent(
                migrated,
                load_json(state_file),
            )
            assert runtime_consent is not None
            self.assertTrue(runtime_consent.allows("journal-alpha", "journal"))


if __name__ == "__main__":
    unittest.main()
