"""B23 guided Telegram setup tests."""

from __future__ import annotations

import io
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import byte_bot.cli as cli
from byte_bot.config import load_config
from byte_bot.storage import (
    acquire_state_lock,
    load_json,
    write_private_json,
    write_private_text,
)
from byte_bot.telegram import TelegramPermanentError, TelegramTransientError
from byte_bot.telegram_setup import (
    PairingUpdateKind,
    disclosure_preview,
    inspect_pairing_update,
    normalize_pair_code,
)

PAIR_CODE = "A2B3-C4D5"
TOKEN = "123456:SAFE_TEST_TOKEN"
OLD_TOKEN = "999999:OLD_TEST_TOKEN"


class FakeTTY:
    def isatty(self) -> bool:
        return True


def update(
    text: str,
    *,
    update_id: int = 10,
    chat_id: int = 42,
    user_id: int = 7,
    username: str = "owner",
    kind: str = "private",
) -> dict[str, object]:
    return {
        "update_id": update_id,
        "message": {
            "text": text,
            "chat": {"id": chat_id, "type": kind},
            "from": {"id": user_id, "username": username},
        },
    }


class ScriptedTelegram:
    def __init__(
        self,
        *,
        bot_id: int = 111,
        bot_username: str = "byte_test_bot",
        batches: list[list[dict[str, object]]] | None = None,
        get_me_error: Exception | None = None,
        send_error: Exception | None = None,
        update_error: Exception | None = None,
    ) -> None:
        self.bot_id = bot_id
        self.bot_username = bot_username
        self.batches = list(batches or [])
        self.get_me_error = get_me_error
        self.send_error = send_error
        self.update_error = update_error
        self.update_calls: list[tuple[int, int, int | None]] = []
        self.messages: list[tuple[int, str]] = []
        self.command_refreshes = 0

    def get_me(self) -> dict[str, object]:
        if self.get_me_error is not None:
            raise self.get_me_error
        return {"id": self.bot_id, "username": self.bot_username}

    def get_updates(
        self,
        offset: int,
        timeout: int,
        *,
        request_timeout: int | None = None,
    ) -> list[dict[str, object]]:
        self.update_calls.append((offset, timeout, request_timeout))
        if self.update_error is not None:
            raise self.update_error
        if self.batches:
            return self.batches.pop(0)
        return []

    def set_commands(self) -> None:
        self.command_refreshes += 1

    def send_message(self, chat_id: int, text: str) -> None:
        if self.send_error is not None:
            raise self.send_error
        self.messages.append((chat_id, text))


class GuidedTelegramSetupTests(unittest.TestCase):
    def _paths(self, tmp: str) -> tuple[Path, Path, Path]:
        root = Path(tmp)
        return (
            root / "config" / "config.json",
            root / "state" / "state.json",
            root / "config" / "telegram.token",
        )

    def _config(self, path: Path) -> None:
        write_private_json(
            path,
            {
                "schema": 2,
                "machine_name": "Test box",
                "collection_seconds": 5,
                "projects": [
                    {"id": "alpha", "name": "Alpha", "roots": []},
                    {"id": "beta", "name": "Beta", "roots": []},
                ],
                "sources": [],
                "transports": [],
            },
        )

    def _run(
        self,
        cfg: Path,
        state: Path,
        fake: ScriptedTelegram,
        answers: list[str],
        *,
        repair: bool = False,
    ) -> tuple[int, str, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            patch.object(cli, "config_path", return_value=cfg),
            patch.object(cli, "state_path", return_value=state),
            patch.object(cli.sys, "stdin", FakeTTY()),
            patch.object(cli, "TelegramClient", return_value=fake),
            patch.object(cli.getpass, "getpass", return_value=TOKEN),
            patch.object(cli, "generate_pair_code", return_value=PAIR_CODE),
            patch("builtins.input", side_effect=answers),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            code = cli.main(
                ["setup", "--telegram", *(["--re-pair"] if repair else [])]
            )
        return code, stdout.getvalue(), stderr.getvalue()

    def test_first_pair_preview_test_then_activation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, state, token_file = self._paths(tmp)
            self._config(cfg)
            fake = ScriptedTelegram(
                batches=[
                    [],
                    [update(f"/pair {PAIR_CODE}", update_id=12)],
                ]
            )

            code, out, err = self._run(
                cfg,
                state,
                fake,
                ["ACTIVATE TELEGRAM"],
            )

            self.assertEqual(code, 0)
            self.assertEqual(err, "")
            self.assertIn("Validated bot: @byte_test_bot", out)
            self.assertIn("Matched private account: @owner", out)
            self.assertIn("project: Alpha [alpha]", out)
            self.assertIn("project: Beta [beta]", out)
            self.assertIn("raw/opaque legacy disclosure: none", out)
            self.assertIn("Telegram accepted the test message", out)
            self.assertIn("Telegram command menu refreshed", out)
            self.assertEqual(fake.command_refreshes, 1)
            self.assertNotIn(TOKEN, out)
            self.assertNotIn(TOKEN, err)
            self.assertNotIn("42", out)
            self.assertNotIn("7", out)

            saved = load_json(state)
            self.assertEqual(saved["chat_id"], 42)
            self.assertEqual(saved["user_id"], 7)
            self.assertEqual(saved["bot_id"], 111)
            self.assertEqual(saved["telegram_username"], "owner")
            self.assertEqual(saved["pairing_generation"], 1)
            self.assertGreaterEqual(saved["telegram_offset"], 13)
            self.assertEqual(token_file.read_text(encoding="utf-8").strip(), TOKEN)

            config = load_config(cfg)
            transport = config.transports[0]
            self.assertTrue(transport.enabled)
            self.assertEqual(transport.projects, ("alpha", "beta"))
            self.assertEqual(len(fake.messages), 1)
            self.assertIn("byte-bot setup test", fake.messages[0][1])

    def test_candidate_from_wrong_account_needs_local_approval_and_cancel_changes_nothing(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, state, token_file = self._paths(tmp)
            self._config(cfg)
            before = cfg.read_bytes()
            fake = ScriptedTelegram(
                batches=[
                    [],
                    [
                        update(
                            f"/pair {PAIR_CODE}",
                            username="not-the-owner",
                            user_id=88,
                            chat_id=99,
                        )
                    ],
                ]
            )

            code, out, _ = self._run(cfg, state, fake, ["NO"])

            self.assertEqual(code, 2)
            self.assertIn("@not-the-owner", out)
            self.assertIn("Existing setup was not changed", out)
            self.assertEqual(cfg.read_bytes(), before)
            self.assertFalse(state.exists())
            self.assertFalse(token_file.exists())
            self.assertEqual(fake.messages, [])

    def test_pairing_expiry_is_bounded_and_does_not_activate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, state, token_file = self._paths(tmp)
            self._config(cfg)
            before = cfg.read_bytes()
            fake = ScriptedTelegram(batches=[[]])
            with patch.object(
                cli.time,
                "monotonic",
                side_effect=[100.0, 100.0 + cli.PAIR_EXPIRY_SECONDS + 1],
            ):
                code, _, err = self._run(cfg, state, fake, [])

            self.assertEqual(code, 2)
            self.assertIn("timed out", err)
            self.assertEqual(cfg.read_bytes(), before)
            self.assertFalse(state.exists())
            self.assertFalse(token_file.exists())

    def test_offline_validation_leaves_everything_unchanged_and_hides_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, state, token_file = self._paths(tmp)
            self._config(cfg)
            before = cfg.read_bytes()
            fake = ScriptedTelegram(
                get_me_error=TelegramTransientError("synthetic offline")
            )

            code, out, err = self._run(cfg, state, fake, [])

            self.assertEqual(code, 2)
            self.assertIn("temporarily unavailable", err)
            self.assertNotIn("synthetic offline", err)
            self.assertNotIn(TOKEN, out)
            self.assertNotIn(TOKEN, err)
            self.assertEqual(cfg.read_bytes(), before)
            self.assertFalse(state.exists())
            self.assertFalse(token_file.exists())

    def test_polling_conflict_is_actionable_and_sanitized(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, state, token_file = self._paths(tmp)
            self._config(cfg)
            fake = ScriptedTelegram(
                update_error=TelegramPermanentError(
                    "synthetic conflict body",
                    method="getUpdates",
                    status=409,
                )
            )

            code, out, err = self._run(cfg, state, fake, [])

            self.assertEqual(code, 1)
            self.assertIn("another Telegram poller or webhook", err)
            self.assertIn("retry setup --telegram", err)
            self.assertNotIn("synthetic conflict body", err)
            self.assertNotIn(TOKEN, out)
            self.assertNotIn(TOKEN, err)
            self.assertFalse(state.exists())
            self.assertFalse(token_file.exists())

    def test_test_message_failure_leaves_new_setup_unactivated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, state, token_file = self._paths(tmp)
            self._config(cfg)
            before = cfg.read_bytes()
            fake = ScriptedTelegram(
                batches=[[], [update(f"/pair {PAIR_CODE}")]],
                send_error=TelegramTransientError("synthetic test failure"),
            )

            code, out, err = self._run(
                cfg,
                state,
                fake,
                ["ACTIVATE TELEGRAM"],
            )

            self.assertEqual(code, 1)
            self.assertIn("Matched private account: @owner", out)
            self.assertIn("Test notification failed", err)
            self.assertIn("Nothing new was activated", err)
            self.assertNotIn("synthetic test failure", err)
            self.assertEqual(cfg.read_bytes(), before)
            self.assertFalse(state.exists())
            self.assertFalse(token_file.exists())

    def test_changed_bot_requires_explicit_repair_and_preserves_old_pair(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, state, token_file = self._paths(tmp)
            self._config(cfg)
            original_state = {
                "schema": 1,
                "chat_id": 42,
                "user_id": 7,
                "telegram_username": "owner",
                "bot_id": 111,
                "pairing_generation": 4,
                "disclosure_revision": 0,
                "telegram_offset": 5,
                "journal_positions": {},
            }
            write_private_json(state, original_state)
            write_private_text(token_file, OLD_TOKEN + "\n")
            before_cfg = cfg.read_bytes()
            before_state = state.read_bytes()
            fake = ScriptedTelegram(bot_id=222, bot_username="new_bot")

            code, _, err = self._run(cfg, state, fake, [])

            self.assertEqual(code, 2)
            self.assertIn("--re-pair", err)
            self.assertEqual(cfg.read_bytes(), before_cfg)
            self.assertEqual(state.read_bytes(), before_state)
            self.assertEqual(token_file.read_text(encoding="utf-8").strip(), OLD_TOKEN)

    def test_repair_replaces_pair_only_after_test_and_increments_generation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, state, token_file = self._paths(tmp)
            self._config(cfg)
            write_private_json(
                state,
                {
                    "schema": 1,
                    "chat_id": 42,
                    "user_id": 7,
                    "telegram_username": "old-owner",
                    "bot_id": 111,
                    "pairing_generation": 4,
                    "disclosure_revision": 0,
                    "telegram_offset": 5,
                    "journal_positions": {},
                },
            )
            write_private_text(token_file, OLD_TOKEN + "\n")
            fake = ScriptedTelegram(
                bot_id=222,
                bot_username="new_bot",
                batches=[
                    [],
                    [
                        update(
                            f"/pair {PAIR_CODE}",
                            chat_id=77,
                            user_id=88,
                            username="new-owner",
                            update_id=20,
                        )
                    ],
                ],
            )

            code, out, err = self._run(
                cfg,
                state,
                fake,
                ["ACTIVATE TELEGRAM"],
                repair=True,
            )

            self.assertEqual(code, 0)
            self.assertEqual(err, "")
            self.assertIn("@new-owner", out)
            saved = load_json(state)
            self.assertEqual(saved["chat_id"], 77)
            self.assertEqual(saved["user_id"], 88)
            self.assertEqual(saved["bot_id"], 222)
            self.assertEqual(saved["pairing_generation"], 5)
            self.assertEqual(token_file.read_text(encoding="utf-8").strip(), TOKEN)

    def test_existing_same_bot_skips_polling_but_requires_local_confirmation_and_test(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, state, token_file = self._paths(tmp)
            self._config(cfg)
            write_private_json(
                state,
                {
                    "schema": 1,
                    "chat_id": 42,
                    "user_id": 7,
                    "telegram_username": "owner",
                    "bot_id": 111,
                    "pairing_generation": 2,
                    "disclosure_revision": 0,
                    "telegram_offset": 9,
                    "journal_positions": {},
                },
            )
            write_private_text(token_file, OLD_TOKEN + "\n")
            fake = ScriptedTelegram()

            code, out, err = self._run(
                cfg,
                state,
                fake,
                ["ACTIVATE TELEGRAM"],
            )

            self.assertEqual(code, 0)
            self.assertEqual(err, "")
            self.assertIn("Existing private pairing found", out)
            self.assertEqual(fake.update_calls, [])
            self.assertEqual(load_json(state)["pairing_generation"], 2)
            self.assertEqual(token_file.read_text(encoding="utf-8").strip(), TOKEN)
            self.assertEqual(len(fake.messages), 1)

    def test_local_commit_failure_rolls_back_old_config_state_and_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, state, token_file = self._paths(tmp)
            self._config(cfg)
            write_private_json(
                state,
                {
                    "schema": 1,
                    "chat_id": 42,
                    "user_id": 7,
                    "telegram_username": "owner",
                    "bot_id": 111,
                    "pairing_generation": 2,
                    "disclosure_revision": 0,
                    "telegram_offset": 9,
                    "journal_positions": {},
                },
            )
            write_private_text(token_file, OLD_TOKEN + "\n")
            before = (cfg.read_bytes(), state.read_bytes(), token_file.read_bytes())
            fake = ScriptedTelegram()

            with patch.object(
                cli,
                "_enable_schema2_telegram_transport",
                side_effect=OSError("synthetic commit failure"),
            ):
                code, out, err = self._run(
                    cfg,
                    state,
                    fake,
                    ["ACTIVATE TELEGRAM"],
                )

            self.assertEqual(code, 1)
            self.assertIn("Telegram accepted the test message", out)
            self.assertIn("previous local setup was restored", err)
            self.assertNotIn("synthetic commit failure", err)
            self.assertEqual(
                (cfg.read_bytes(), state.read_bytes(), token_file.read_bytes()),
                before,
            )

    def test_setup_output_never_contains_token_even_on_cancel(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, state, _ = self._paths(tmp)
            self._config(cfg)
            fake = ScriptedTelegram(
                batches=[[], [update(f"/pair {PAIR_CODE}")]]
            )
            code, out, err = self._run(cfg, state, fake, ["cancel"])
            self.assertEqual(code, 2)
            self.assertNotIn(TOKEN, out)
            self.assertNotIn(TOKEN, err)

    def test_existing_pair_without_verified_bot_identity_requires_repair(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, state, token_file = self._paths(tmp)
            self._config(cfg)
            write_private_json(
                state,
                {
                    "schema": 1,
                    "chat_id": 42,
                    "user_id": 7,
                    "telegram_username": "owner",
                    "pairing_generation": 2,
                    "disclosure_revision": 0,
                    "telegram_offset": 9,
                    "journal_positions": {},
                },
            )
            write_private_text(token_file, OLD_TOKEN + "\n")
            before = (cfg.read_bytes(), state.read_bytes(), token_file.read_bytes())
            fake = ScriptedTelegram()

            code, _, err = self._run(cfg, state, fake, [])

            self.assertEqual(code, 2)
            self.assertIn("no verified bot identity", err)
            self.assertIn("--re-pair", err)
            self.assertEqual(
                (cfg.read_bytes(), state.read_bytes(), token_file.read_bytes()),
                before,
            )

    def test_existing_writer_lock_prevents_pair_polling(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, state, token_file = self._paths(tmp)
            self._config(cfg)
            fake = ScriptedTelegram(
                batches=[[], [update(f"/pair {PAIR_CODE}")]]
            )

            lock = acquire_state_lock(state)
            with lock:
                code, _, err = self._run(cfg, state, fake, [])

            self.assertEqual(code, 1)
            self.assertIn("refused", err)
            self.assertEqual(fake.update_calls, [])
            self.assertFalse(token_file.exists())



class PairingUpdateTests(unittest.TestCase):
    def test_private_exact_code_matches_and_group_is_ignored(self) -> None:
        digest = __import__("hashlib").sha256(
            normalize_pair_code(PAIR_CODE).encode()
        ).hexdigest()
        matched = inspect_pairing_update(
            update(f"/pair {PAIR_CODE}"),
            code_sha256=digest,
        )
        self.assertEqual(matched.kind, PairingUpdateKind.MATCH)
        self.assertIsNotNone(matched.candidate)

        compact = inspect_pairing_update(
            update(f"/pair {PAIR_CODE.replace('-', '')}"),
            code_sha256=digest,
        )
        self.assertEqual(compact.kind, PairingUpdateKind.MATCH)

        ignored = inspect_pairing_update(
            update(f"/pair {PAIR_CODE}", kind="group"),
            code_sha256=digest,
        )
        self.assertEqual(ignored.kind, PairingUpdateKind.IGNORE)

    def test_wrong_code_is_rejected_without_candidate(self) -> None:
        digest = __import__("hashlib").sha256(
            normalize_pair_code(PAIR_CODE).encode()
        ).hexdigest()
        result = inspect_pairing_update(
            update("/pair WRONG"),
            code_sha256=digest,
        )
        self.assertEqual(result.kind, PairingUpdateKind.REJECT)
        self.assertIsNone(result.candidate)

    def test_disclosure_preview_defaults_to_all_projects_when_transport_absent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "config.json"
            write_private_json(
                cfg,
                {
                    "schema": 2,
                    "projects": [
                        {"id": "alpha", "name": "Alpha", "roots": []},
                        {"id": "beta", "name": "Beta", "roots": []},
                    ],
                    "sources": [],
                    "transports": [],
                },
            )
            preview = disclosure_preview(load_config(cfg))
            self.assertEqual(preview.project_ids, ("alpha", "beta"))
            self.assertEqual(preview.raw_log_projects, ())
            self.assertEqual(preview.opaque_projects, ())


if __name__ == "__main__":
    unittest.main()
