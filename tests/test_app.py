from __future__ import annotations

import hashlib
import sys
import tempfile
import time
import unittest
from pathlib import Path

from byte_bot.app import ByteApp, render_blockers, render_projects, render_status
from byte_bot.config import Config, ProjectConfig, SourceConfig
from byte_bot.storage import load_json, write_private_json


class FakeTelegram:
    def __init__(self) -> None:
        self.messages: list[tuple[int, str]] = []

    def send_message(self, chat_id: int, text: str) -> None:
        self.messages.append((chat_id, text))


class AppTests(unittest.TestCase):
    def test_pairing_binds_private_chat_and_user(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.json"
            code = "ABC123"
            now = time.time()
            write_private_json(
                state_file,
                {
                    "schema": 1,
                    "pair_code_sha256": hashlib.sha256(code.encode()).hexdigest(),
                    "pair_created_at": now,
                    "pair_expires_at": now + 600,
                    "pair_attempts": 0,
                    "telegram_offset": 0,
                    "journal_positions": {},
                },
            )
            client = FakeTelegram()
            app = ByteApp(Config(projects=()), client, state_file)  # type: ignore[arg-type]
            app.handle_message(
                {
                    "text": f"/pair {code}",
                    "chat": {"id": 42, "type": "private"},
                    "from": {"id": 7, "username": "owner"},
                }
            )
            saved = load_json(state_file)
            self.assertEqual(saved["chat_id"], 42)
            self.assertEqual(saved["user_id"], 7)
            self.assertNotIn("pair_code_sha256", saved)
            self.assertIn("paired", client.messages[-1][1].lower())

    def test_wrong_chat_is_ignored_after_pairing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.json"
            write_private_json(
                state_file,
                {
                    "schema": 1,
                    "chat_id": 42,
                    "user_id": 7,
                    "telegram_offset": 0,
                    "journal_positions": {},
                },
            )
            client = FakeTelegram()
            app = ByteApp(Config(projects=()), client, state_file)  # type: ignore[arg-type]
            app.handle_message(
                {"text": "/help", "chat": {"id": 99, "type": "private"}, "from": {"id": 7}}
            )
            self.assertEqual(client.messages, [])

    def test_project_listing_is_generic(self) -> None:
        config = Config(projects=(ProjectConfig("alpha", "Alpha"), ProjectConfig("beta", "Beta")))
        text = render_projects(config)
        self.assertIn("Alpha", text)
        self.assertIn("Beta", text)
        self.assertIn("0 sources configured", text)

    def test_project_model_preserves_roots_and_verified_repository_context(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            git_dir = root / ".git"
            (git_dir / "refs/heads").mkdir(parents=True)
            commit = "0123456789abcdef0123456789abcdef01234567"
            (git_dir / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
            (git_dir / "refs/heads/main").write_text(f"{commit}\n", encoding="utf-8")
            state_file = Path(tmp) / "state.json"
            config = Config(
                projects=(
                    ProjectConfig(
                        "alpha",
                        "Alpha",
                        roots=(str(root.resolve()),),
                    ),
                )
            )
            app = ByteApp(config, None, state_file)

            project = app._project_models()[0]

            self.assertEqual(project.roots, (str(root.resolve()),))
            self.assertEqual(len(project.worktrees), 1)
            self.assertEqual(project.worktrees[0].branch, "main")
            self.assertEqual(project.worktrees[0].commit, commit)

    def test_project_listing_counts_native_sources_without_exposing_details(self) -> None:
        config = Config(
            projects=(ProjectConfig("alpha", "Alpha"),),
            schema=2,
            sources=(
                SourceConfig(
                    source_id="alpha-opencode",
                    adapter="opencode-http",
                    project_id="alpha",
                    base_url="http://127.0.0.1:49375",
                ),
            ),
        )
        text = render_projects(config)
        self.assertIn("Alpha (alpha) — 1 source configured", text)
        self.assertNotIn("opencode-http", text)
        self.assertNotIn("49375", text)
        self.assertNotIn("alpha-opencode", text)

    def test_local_status_can_render_without_telegram_clip(self) -> None:
        project = ProjectConfig(
            "alpha",
            "Alpha",
            status_command=(sys.executable, "-c", "print('x' * 5000)"),
        )
        config = Config(projects=(project,))
        telegram_text = render_status(config)
        local_text = render_status(config, clip_output=False)
        self.assertIn("output truncated", telegram_text)
        self.assertNotIn("output truncated", local_text)
        self.assertGreater(len(local_text), 5000)

    def test_telegram_status_uses_surface_specific_commands(self) -> None:
        project = ProjectConfig(
            "alpha",
            "Alpha",
            status_command=(sys.executable, "-c", "print('terminal status')"),
            agents_command=(sys.executable, "-c", "print('terminal agents')"),
            telegram_status_command=(sys.executable, "-c", "print('mobile status')"),
            telegram_agents_command=(sys.executable, "-c", "print('mobile agents')"),
        )
        config = Config(projects=(project,))
        mobile_status = render_status(config, telegram=True)
        mobile_agents = render_status(config, agents=True, telegram=True)
        self.assertEqual(mobile_status, "mobile status")
        self.assertEqual(mobile_agents, "mobile agents")
        self.assertIn("terminal status", render_status(config, clip_output=False))

    def test_legacy_marker_text_does_not_trigger_notification_formatter(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            journal = root / "events.log"
            journal.write_text("old\n", encoding="utf-8")
            sentinel = root / "formatter-ran"
            state_file = root / "state.json"
            write_private_json(
                state_file,
                {
                    "schema": 1,
                    "chat_id": 42,
                    "user_id": 7,
                    "telegram_offset": 0,
                    "journal_positions": {"alpha": journal.stat().st_size},
                },
            )
            formatter = (
                sys.executable,
                "-c",
                "from pathlib import Path; import sys; Path(sys.argv[1]).write_text('ran')",
                str(sentinel),
            )
            project = ProjectConfig(
                "alpha",
                "Alpha",
                journal=journal,
                notify_contains=("worker.start",),
                telegram_notification_command=formatter,
            )
            client = FakeTelegram()
            app = ByteApp(Config(projects=(project,)), client, state_file)  # type: ignore[arg-type]
            with journal.open("a", encoding="utf-8") as handle:
                handle.write("2026-01-01T00:00:00Z\tA-1\tworker.start model=test\n")
            app.poll_project_notifications()
            self.assertEqual(client.messages, [])
            self.assertFalse(sentinel.exists())

    def test_telegram_projects_sanitizes_untrusted_project_labels(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.json"
            write_private_json(
                state_file,
                {
                    "schema": 1,
                    "chat_id": 42,
                    "user_id": 7,
                    "telegram_offset": 0,
                    "journal_positions": {},
                },
            )
            project = ProjectConfig("alpha", "Alpha\x1b]52;c;clipboard\x07")
            client = FakeTelegram()
            app = ByteApp(Config(projects=(project,)), client, state_file)  # type: ignore[arg-type]
            app.handle_message(
                {"text": "/projects", "chat": {"id": 42, "type": "private"}, "from": {"id": 7}}
            )
            self.assertEqual(len(client.messages), 1)
            self.assertNotIn("clipboard", client.messages[0][1])
            self.assertNotIn("\x1b]", client.messages[0][1])
            self.assertIn("Alpha", client.messages[0][1])

    def test_unknown_selector_is_sanitized_for_telegram(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.json"
            write_private_json(
                state_file,
                {
                    "schema": 1,
                    "chat_id": 42,
                    "user_id": 7,
                    "telegram_offset": 0,
                    "journal_positions": {},
                },
            )
            client = FakeTelegram()
            app = ByteApp(Config(projects=()), client, state_file)  # type: ignore[arg-type]
            app.handle_message(
                {
                    "text": "/status bad\x1b]0;owned\x07",
                    "chat": {"id": 42, "type": "private"},
                    "from": {"id": 7},
                }
            )
            self.assertEqual(len(client.messages), 1)
            self.assertNotIn("owned", client.messages[0][1])
            self.assertNotIn("\x1b]", client.messages[0][1])

    def test_blocker_rendering_reads_configured_journal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            journal = Path(tmp) / "events.log"
            journal.write_text("ok\nworker blocked on review\n", encoding="utf-8")
            config = Config(projects=(ProjectConfig("alpha", "Alpha", journal=journal),))
            self.assertIn("worker blocked on review", render_blockers(config))