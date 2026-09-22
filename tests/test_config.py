from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from byte_bot.config import bootstrap_config, load_config


class ConfigTests(unittest.TestCase):
    def _write(self, root: str, payload: object) -> Path:
        path = Path(root) / "config.json"
        path.write_text(json.dumps(payload), encoding="utf-8")
        return path

    def test_bootstrap_is_project_agnostic(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            bootstrap_config(path)
            raw = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(raw["projects"], [])
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_valid_legacy_config_loads_without_rewrite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            payload = {
                "projects": [
                    {
                        "id": "alpha",
                        "name": "Alpha",
                        "status_command": ["echo", "ok"],
                        "agents_command": ["echo", "agents"],
                        "telegram_status_command": ["status-mobile"],
                        "telegram_agents_command": ["agents-mobile"],
                        "telegram_notification_command": ["notify-mobile"],
                        "journal": "~/events.log",
                        "notify_contains": ["worker.start"],
                        "blocker_contains": ["blocked"],
                        "command_timeout_seconds": 12,
                    }
                ],
                "poll_timeout_seconds": 20,
                "command_timeout_seconds": 6,
            }
            path = self._write(tmp, payload)
            before = path.read_bytes()
            config = load_config(path)
            self.assertEqual(path.read_bytes(), before)
            project = config.projects[0]
            self.assertEqual(project.project_id, "alpha")
            self.assertEqual(project.status_command, ("echo", "ok"))
            self.assertEqual(project.telegram_status_command, ("status-mobile",))
            self.assertEqual(project.command_timeout_seconds, 12)

    def test_schema_one_is_supported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = load_config(self._write(tmp, {"schema": 1, "projects": []}))
            self.assertEqual(config.projects, ())

    def test_rejects_unsupported_schema(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            self.assertRaisesRegex(ValueError, "unsupported config schema"),
        ):
            load_config(self._write(tmp, {"schema": 3, "projects": []}))

    def test_rejects_unknown_top_level_key(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            self.assertRaisesRegex(ValueError, "config contains unknown key"),
        ):
            load_config(self._write(tmp, {"projects": [], "typo": True}))

    def test_rejects_malformed_project(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            self.assertRaisesRegex(ValueError, r"projects\[0\] must be an object"),
        ):
            load_config(self._write(tmp, {"projects": ["alpha"]}))

    def test_rejects_unknown_project_key(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            self.assertRaisesRegex(ValueError, r"projects\[0\] contains unknown key"),
        ):
            load_config(self._write(tmp, {"projects": [{"id": "alpha", "typo": 1}]}))

    def test_rejects_string_argv(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            self.assertRaisesRegex(ValueError, r"projects\[0\]\.status_command"),
        ):
            load_config(
                self._write(
                    tmp,
                    {"projects": [{"id": "alpha", "status_command": "echo ok"}]},
                )
            )

    def test_rejects_empty_or_nul_argv_parts(self) -> None:
        for part in ("", "bad\x00arg"):
            with (
                self.subTest(part=repr(part)),
                tempfile.TemporaryDirectory() as tmp,
                self.assertRaisesRegex(ValueError, r"status_command\[\]"),
            ):
                load_config(
                    self._write(
                        tmp,
                        {"projects": [{"id": "alpha", "status_command": ["echo", part]}]},
                    )
                )

    def test_rejects_empty_or_non_string_journal(self) -> None:
        for journal in ("", None, 7):
            with (
                self.subTest(journal=repr(journal)),
                tempfile.TemporaryDirectory() as tmp,
                self.assertRaisesRegex(ValueError, r"projects\[0\]\.journal"),
            ):
                load_config(
                    self._write(
                        tmp,
                        {"projects": [{"id": "alpha", "journal": journal}]},
                    )
                )

    def test_rejects_bool_and_out_of_range_timing(self) -> None:
        cases = [
            ({"poll_timeout_seconds": True}, "poll_timeout_seconds"),
            ({"poll_timeout_seconds": 51}, "poll_timeout_seconds"),
            ({"command_timeout_seconds": 0}, "command_timeout_seconds"),
            (
                {"projects": [{"id": "alpha", "command_timeout_seconds": False}]},
                r"projects\[0\]\.command_timeout_seconds",
            ),
        ]
        for extra, expected in cases:
            with self.subTest(extra=extra), tempfile.TemporaryDirectory() as tmp:
                payload = {"projects": []}
                payload.update(extra)
                with self.assertRaisesRegex(ValueError, expected):
                    load_config(self._write(tmp, payload))

    def test_rejects_casefolded_duplicate_ids(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            payload = {"projects": [{"id": "Alpha"}, {"id": "alpha"}]}
            with self.assertRaisesRegex(ValueError, "unambiguous ignoring case"):
                load_config(self._write(tmp, payload))

    def test_rejects_name_id_selector_ambiguity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            payload = {
                "projects": [
                    {"id": "alpha", "name": "First"},
                    {"id": "beta", "name": "ALPHA"},
                ]
            }
            with self.assertRaisesRegex(ValueError, "unambiguous ignoring case"):
                load_config(self._write(tmp, payload))

    def test_same_project_may_use_same_name_and_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = load_config(
                self._write(tmp, {"projects": [{"id": "Alpha", "name": "alpha"}]})
            )
            self.assertEqual(config.projects[0].project_id, "Alpha")


if __name__ == "__main__":
    unittest.main()