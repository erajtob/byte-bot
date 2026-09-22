from __future__ import annotations

import hashlib
import io
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from byte_bot.app import PAIR_EXPIRY_SECONDS, PAIR_MAX_ATTEMPTS, ByteApp
from byte_bot.cli import _setup
from byte_bot.config import Config
from byte_bot.storage import load_json, write_private_json, write_private_text
from byte_bot.telegram_setup import (
    PAIR_CODE_ALPHABET,
    PAIR_CODE_SYMBOLS,
    normalize_pair_code,
)


class FakeTelegram:
    def __init__(self) -> None:
        self.messages: list[tuple[int, str]] = []

    def send_message(self, chat_id: int, text: str) -> None:
        self.messages.append((chat_id, text))


class FakeClient:
    def __init__(self, me: dict) -> None:
        self._me = me

    def get_me(self) -> dict:
        return self._me


def _pair_state(code: str, now: float, attempts: int = 0) -> dict:
    return {
        "schema": 1,
        "pair_code_sha256": hashlib.sha256(normalize_pair_code(code).encode()).hexdigest(),
        "pair_created_at": now,
        "pair_expires_at": now + PAIR_EXPIRY_SECONDS,
        "pair_attempts": attempts,
        "telegram_offset": 0,
        "journal_positions": {},
    }


def _paired_state(chat_id: int = 42, user_id: int = 7) -> dict:
    return {
        "schema": 1,
        "chat_id": chat_id,
        "user_id": user_id,
        "telegram_offset": 0,
        "journal_positions": {},
    }


def _msg(text: str, chat_id: int = 42, user_id: int = 7, kind: str = "private") -> dict:
    return {
        "text": text,
        "chat": {"id": chat_id, "type": kind},
        "from": {"id": user_id, "username": "owner"},
    }


def _make_app(
    state_file: Path, client: FakeTelegram, now: list[float] | None = None
) -> ByteApp:
    def _clock() -> float:
        assert now is not None
        return now[0]

    config = Config(projects=())  # type: ignore[arg-type]
    if now is None:
        return ByteApp(config, client, state_file)  # type: ignore
    return ByteApp(config, client, state_file, clock=_clock)  # type: ignore


class PairingExpiryTests(unittest.TestCase):
    def test_fake_clock_before_and_after_expiry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.json"
            code = "SECRET-CODE"
            created = 1_000_000.0
            write_private_json(state_file, _pair_state(code, created))
            client = FakeTelegram()
            app = _make_app(state_file, client, [created + 60.0])
            app.handle_message(_msg(f"/pair {code}"))
            self.assertEqual(load_json(state_file)["chat_id"], 42)
            self.assertNotIn("pair_code_sha256", load_json(state_file))

        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.json"
            write_private_json(state_file, _pair_state(code, created))
            client = FakeTelegram()
            app = _make_app(state_file, client, [created + PAIR_EXPIRY_SECONDS + 1.0])
            app.handle_message(_msg(f"/pair {code}"))
            saved = load_json(state_file)
            self.assertNotIn("chat_id", saved)
            self.assertNotIn("pair_code_sha256", saved)
            self.assertTrue(any("expired" in text.lower() for _, text in client.messages))

    def test_persisted_expiry_and_attempts_across_reconstruction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.json"
            code = "PERSIST-ME"
            created = 2_000_000.0
            write_private_json(state_file, _pair_state(code, created))
            now = [created + 10.0]
            client = FakeTelegram()
            app = _make_app(state_file, client, now)
            app.handle_message(_msg("/pair WRONG-1"))
            app.handle_message(_msg("/pair WRONG-2"))
            self.assertEqual(load_json(state_file)["pair_attempts"], 2)
            rebuilt = _make_app(state_file, client, now)
            self.assertEqual(rebuilt.state["pair_attempts"], 2)
            self.assertEqual(rebuilt.state["pair_expires_at"], created + PAIR_EXPIRY_SECONDS)
            rebuilt.handle_message(_msg(f"/pair {code}"))
            self.assertEqual(load_json(state_file)["chat_id"], 42)

    def test_five_rejections_then_sixth_locked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.json"
            code = "LOCKOUT-CODE"
            created = 3_000_000.0
            write_private_json(state_file, _pair_state(code, created))
            client = FakeTelegram()
            app = _make_app(state_file, client, [created + 5.0])
            for index in range(PAIR_MAX_ATTEMPTS):
                app.handle_message(_msg(f"/pair wrong-{index}"))
            self.assertEqual(len(client.messages), PAIR_MAX_ATTEMPTS)
            saved = load_json(state_file)
            self.assertNotIn("pair_code_sha256", saved)
            self.assertNotIn("chat_id", saved)
            app.handle_message(_msg(f"/pair {code}"))
            self.assertNotIn("chat_id", load_json(state_file))
            self.assertEqual(len(client.messages), PAIR_MAX_ATTEMPTS)

    def test_successful_replay_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.json"
            code = "ONE-SHOT"
            created = 4_000_000.0
            write_private_json(state_file, _pair_state(code, created))
            client = FakeTelegram()
            app = _make_app(state_file, client, [created + 5.0])
            app.handle_message(_msg(f"/pair {code}"))
            self.assertEqual(len(client.messages), 1)
            app.handle_message(_msg(f"/pair {code}"))
            saved = load_json(state_file)
            self.assertEqual(saved["chat_id"], 42)
            self.assertEqual(len(client.messages), 1)

    def test_rejected_bounded_without_persender_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.json"
            write_private_json(state_file, _pair_state("BOUND", 5_000_000.0))
            client = FakeTelegram()
            app = _make_app(state_file, client, [5_000_000.0 + 5.0])
            for sender in range(100, 120):
                app.handle_message(_msg("/pair nope", user_id=sender))
            self.assertLessEqual(len(client.messages), PAIR_MAX_ATTEMPTS + 1)
            saved = load_json(state_file)
            for key in saved:
                self.assertNotIn("100", key)
                self.assertNotIn("sender", key.lower())
            self.assertNotIn("pair_code_sha256", saved)


class AuthorizationTests(unittest.TestCase):
    def _paired_app(self, tmp: str) -> tuple[ByteApp, FakeTelegram, Path]:
        state_file = Path(tmp) / "state.json"
        write_private_json(state_file, _paired_state())
        client = FakeTelegram()
        return _make_app(state_file, client), client, state_file

    def test_wrong_sender_wrong_chat_group_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            app, client, _ = self._paired_app(tmp)
            app.handle_message(_msg("/help", chat_id=99, user_id=7))
            app.handle_message(_msg("/help", chat_id=42, user_id=8))
            app.handle_message(_msg("/help", chat_id=42, user_id=7, kind="group"))
            app.handle_message(_msg("/help", chat_id=42, user_id=7, kind="supergroup"))
            self.assertEqual(client.messages, [])
            app.handle_message(_msg("/help", chat_id=42, user_id=7, kind="private"))
            self.assertEqual(len(client.messages), 1)

    def test_pairing_requires_private_chat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.json"
            code = "PRIVATE-ONLY"
            write_private_json(state_file, _pair_state(code, 6_000_000.0))
            client = FakeTelegram()
            app = _make_app(state_file, client, [6_000_000.0 + 5.0])
            app.handle_message(_msg(f"/pair {code}", kind="group"))
            self.assertNotIn("chat_id", load_json(state_file))
            self.assertEqual(client.messages, [])

    def test_malformed_missing_ids_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.json"
            write_private_json(state_file, _pair_state("MALFORMED", 7_000_000.0))
            client = FakeTelegram()
            app = _make_app(state_file, client, [7_000_000.0 + 5.0])
            malformed_pairs = [
                {"text": "/pair X", "chat": {"type": "private"}, "from": {"id": 7}},
                {"text": "/pair X", "chat": {"id": 42, "type": "private"}},
                {"text": "/pair X", "chat": {"id": "42", "type": "private"}, "from": {"id": 7}},
                {"text": "/pair X", "chat": {"id": True, "type": "private"}, "from": {"id": 7}},
                {"text": "/pair X", "chat": {"id": 42.5, "type": "private"}, "from": {"id": 7}},
                {"text": "/pair X", "chat": None, "from": {"id": 7}},
                {"text": "/pair X"},
                {"text": "/pair X", "chat": {"id": 42}, "from": {"id": 7}},
            ]
            for bad in malformed_pairs:
                app.handle_message(bad)  # must not raise
            self.assertNotIn("chat_id", load_json(state_file))

        with tempfile.TemporaryDirectory() as tmp:
            app, client, _ = self._paired_app(tmp)
            malformed_auth = [
                {"text": "/help", "chat": {"id": 42, "type": "private"}},
                {"text": "/help", "from": {"id": 7}},
                {"text": "/help", "chat": {"id": "42", "type": "private"}, "from": {"id": 7}},
                {"text": "/help", "chat": {"id": 42, "type": "private"}, "from": {"id": "7"}},
                {"text": "/help", "chat": {"id": None, "type": "private"}, "from": {"id": 7}},
                {"text": "/help", "chat": {"id": 42, "type": "private"}, "from": {}},
                {"text": "/help"},
            ]
            for bad in malformed_auth:
                app.handle_message(bad)  # must not raise
            self.assertEqual(client.messages, [])


class SetupIdentityTests(unittest.TestCase):
    def _run_setup(self, tmp: str, token: str, me: dict, repair: bool, now: float) -> int:
        cfg = Path(tmp) / "config.json"
        token_file = Path(tmp) / "telegram.token"
        state_file = Path(tmp) / "state.json"
        cfg.write_text('{"schema": 1, "projects": []}', encoding="utf-8")
        with (
            patch("byte_bot.cli.bootstrap_config", return_value=cfg),
            patch("byte_bot.cli.token_path", return_value=token_file),
            patch("byte_bot.cli.state_path", return_value=state_file),
            patch("byte_bot.cli.getpass.getpass", return_value=token),
            patch("byte_bot.cli.TelegramClient", return_value=FakeClient(me)),
            patch("byte_bot.cli.time.time", return_value=now),
            redirect_stdout(io.StringIO()),
            redirect_stderr(io.StringIO()),
        ):
            return _setup(repair)

    def test_setup_generates_short_unambiguous_hash_only_code(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.json"
            cfg = Path(tmp) / "config.json"
            token_file = Path(tmp) / "telegram.token"
            cfg.write_text('{"schema": 1, "projects": []}', encoding="utf-8")
            stdout = io.StringIO()
            with (
                patch("byte_bot.cli.bootstrap_config", return_value=cfg),
                patch("byte_bot.cli.token_path", return_value=token_file),
                patch("byte_bot.cli.state_path", return_value=state_file),
                patch("byte_bot.cli.getpass.getpass", return_value="  TOKEN-ABC  "),
                patch(
                    "byte_bot.cli.TelegramClient",
                    return_value=FakeClient({"id": 111, "username": "bot"}),
                ),
                patch("byte_bot.cli.time.time", return_value=8_000_000.0),
                redirect_stdout(stdout),
                redirect_stderr(io.StringIO()),
            ):
                self.assertEqual(_setup(False), 0)
            out = stdout.getvalue()
            code = out.split("Pairing code:")[1].split()[0].strip()
            canonical = normalize_pair_code(code)
            self.assertEqual(len(PAIR_CODE_ALPHABET), 32)
            self.assertEqual(len(set(PAIR_CODE_ALPHABET)), 32)
            self.assertEqual(len(canonical), PAIR_CODE_SYMBOLS)
            self.assertEqual(code[4], "-")
            self.assertTrue(set(canonical) <= set(PAIR_CODE_ALPHABET))
            saved = load_json(state_file)
            self.assertEqual(
                saved["pair_code_sha256"],
                hashlib.sha256(canonical.encode()).hexdigest(),
            )
            self.assertEqual(saved["pair_attempts"], 0)
            self.assertEqual(saved["pair_expires_at"], 8_000_000.0 + PAIR_EXPIRY_SECONDS)
            stored_text = state_file.read_text(encoding="utf-8")
            self.assertNotIn(code, stored_text)
            self.assertNotIn("TOKEN-ABC", stored_text)
            self.assertNotIn("TOKEN-ABC", out)
            self.assertEqual(token_file.read_text(encoding="utf-8").strip(), "TOKEN-ABC")

    def test_existing_same_bot_retains_binding(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.json"
            token_file = Path(tmp) / "telegram.token"
            write_private_json(
                state_file,
                {
                    "schema": 1, "chat_id": 42, "user_id": 7, "bot_id": 111,
                    "telegram_offset": 0, "journal_positions": {},
                },
            )
            write_private_text(token_file, "OLD-TOKEN\n")
            rc = self._run_setup(
                tmp, "NEW-TOKEN", {"id": 111, "username": "bot"}, False, 9_000_000.0
            )
            self.assertEqual(rc, 0)
            saved = load_json(state_file)
            self.assertEqual(saved["chat_id"], 42)
            self.assertEqual(saved["user_id"], 7)
            self.assertEqual(saved["pairing_generation"], 1)
            self.assertNotIn("pair_code_sha256", saved)

    def test_changed_bot_requires_repair_and_preserves(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.json"
            token_file = Path(tmp) / "telegram.token"
            original = {
                "schema": 1, "chat_id": 42, "user_id": 7, "bot_id": 111,
                "pairing_generation": 4,
                "telegram_offset": 0, "journal_positions": {},
            }
            write_private_json(state_file, dict(original))
            write_private_text(token_file, "OLD-TOKEN\n")
            rc = self._run_setup(
                tmp, "OTHER-TOK", {"id": 222, "username": "o"}, False, 9_100_000.0
            )
            self.assertNotEqual(rc, 0)
            self.assertEqual(load_json(state_file), original)
            self.assertEqual(token_file.read_text(encoding="utf-8").strip(), "OLD-TOKEN")
            rc = self._run_setup(
                tmp, "OTHER-TOK", {"id": 222, "username": "o"}, True, 9_100_000.0
            )
            self.assertEqual(rc, 0)
            saved = load_json(state_file)
            self.assertNotIn("chat_id", saved)
            self.assertNotIn("user_id", saved)
            self.assertEqual(saved["bot_id"], 222)
            self.assertEqual(saved["pairing_generation"], 5)
            self.assertIn("pair_code_sha256", saved)

    def test_setup_failure_preserves_binding(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.json"
            token_file = Path(tmp) / "telegram.token"
            original = {
                "schema": 1, "chat_id": 42, "user_id": 7, "bot_id": 111,
                "telegram_offset": 0, "journal_positions": {},
            }
            write_private_json(state_file, dict(original))
            write_private_text(token_file, "OLD-TOKEN\n")
            cfg = Path(tmp) / "config.json"
            cfg.write_text('{"schema": 1, "projects": []}', encoding="utf-8")

            class FailingClient:
                def get_me(self) -> dict:
                    from byte_bot.telegram import TelegramError

                    raise TelegramError("boom")

            with (
                patch("byte_bot.cli.bootstrap_config", return_value=cfg),
                patch("byte_bot.cli.token_path", return_value=token_file),
                patch("byte_bot.cli.state_path", return_value=state_file),
                patch("byte_bot.cli.getpass.getpass", return_value="NEW-TOKEN"),
                patch("byte_bot.cli.TelegramClient", return_value=FailingClient()),
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()),
            ):
                self.assertNotEqual(_setup(False), 0)
            self.assertEqual(load_json(state_file), original)
            self.assertEqual(token_file.read_text(encoding="utf-8").strip(), "OLD-TOKEN")

    def test_no_code_in_stored_json_after_pair(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.json"
            code = "DO-NOT-LEAK-99"
            write_private_json(state_file, _pair_state(code, 9_500_000.0))
            client = FakeTelegram()
            app = _make_app(state_file, client, [9_500_000.0 + 5.0])
            app.handle_message(_msg(f"/pair {code}"))
            stored_text = state_file.read_text(encoding="utf-8")
            self.assertNotIn(code, stored_text)
            for _, text in client.messages:
                self.assertNotIn(code, text)


if __name__ == "__main__":
    unittest.main()