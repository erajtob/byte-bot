"""B22 guided local-only setup tests."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

import byte_bot.cli as cli
from byte_bot.config import load_config
from byte_bot.onboarding import add_opencode_source, empty_schema2_config
from byte_bot.storage import write_private_json


class FakeTTY:
    def isatty(self) -> bool:
        return True


class FakeNonTTY:
    def isatty(self) -> bool:
        return False


class LocalSetupTests(unittest.TestCase):
    def _paths(self, tmp: str) -> tuple[Path, Path]:
        root = Path(tmp)
        return root / "config" / "config.json", root / "state" / "state.json"

    def _run(
        self,
        cfg: Path,
        state: Path,
        answers: list[str],
        *,
        managed_opencode: bool = False,
    ) -> tuple[int, str, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            patch.object(cli, "config_path", return_value=cfg),
            patch.object(cli, "state_path", return_value=state),
            patch.object(cli.sys, "stdin", FakeTTY()),
            patch("builtins.input", side_effect=answers),
            patch.object(cli, "_print_setup_discovery_hints"),
            patch.object(
                cli,
                "_opencode_setup_available",
                return_value=managed_opencode,
            ),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            code = cli._setup_local_only()
        return code, stdout.getvalue(), stderr.getvalue()

    def test_no_argument_first_launch_is_minimal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, _ = self._paths(tmp)
            stdout = io.StringIO()
            stderr = io.StringIO()
            with (
                patch.object(cli, "config_path", return_value=cfg),
                patch.object(cli.sys, "stdin", FakeTTY()),
                patch("builtins.input", side_effect=["q"]),
                patch.object(
                    cli,
                    "_run_tui",
                    side_effect=AssertionError("first-run quit opened TUI"),
                ),
                redirect_stdout(stdout),
                redirect_stderr(stderr),
            ):
                code = cli.main([])

        self.assertEqual(code, 0)
        self.assertEqual(stderr.getvalue(), "")
        text = stdout.getvalue()
        self.assertIn("Byte watches your local coding agents.", text)
        self.assertIn("[Enter] Set up", text)
        self.assertIn("d       Demo", text)
        self.assertIn("q       Quit", text)
        self.assertNotIn("What can Byte see", text)
        self.assertNotIn("cached dashboard", text)

    def test_first_launch_demo_is_synthetic_then_returns_to_menu(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, _ = self._paths(tmp)
            stdout = io.StringIO()
            with (
                patch.object(cli, "config_path", return_value=cfg),
                patch.object(cli.sys, "stdin", FakeTTY()),
                patch("builtins.input", side_effect=["d", "q"]),
                patch.object(cli, "_run_tui", return_value=0) as run_tui,
                redirect_stdout(stdout),
            ):
                code = cli.main([])

        self.assertEqual(code, 0)
        run_tui.assert_called_once_with(
            demo=True,
            reduced_motion=False,
            show_mascot=True,
            theme=None,
        )

    def test_first_launch_setup_is_one_action(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, _ = self._paths(tmp)
            stdout = io.StringIO()
            with (
                patch.object(cli, "config_path", return_value=cfg),
                patch.object(cli.sys, "stdin", FakeTTY()),
                patch("builtins.input", side_effect=[""]),
                patch.object(cli, "_minimal_local_setup", return_value=0) as setup,
                redirect_stdout(stdout),
            ):
                code = cli.main([])

        self.assertEqual(code, 0)
        setup.assert_called_once_with()
        text = stdout.getvalue()
        self.assertNotIn("Start collection", text)
        self.assertNotIn("Telegram is optional later", text)

    def test_no_argument_non_tty_is_actionable_without_setup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, _ = self._paths(tmp)
            stdout = io.StringIO()
            stderr = io.StringIO()
            with (
                patch.object(cli, "config_path", return_value=cfg),
                patch.object(cli.sys, "stdin", FakeNonTTY()),
                redirect_stdout(stdout),
                redirect_stderr(stderr),
            ):
                code = cli.main([])

        self.assertEqual(code, 2)
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("byte-bot demo", stderr.getvalue())

    def test_configured_no_argument_launch_opens_dashboard_directly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, _ = self._paths(tmp)
            cfg.parent.mkdir(parents=True, exist_ok=True)
            cfg.write_text("{}", encoding="utf-8")
            with (
                patch.object(cli, "config_path", return_value=cfg),
                patch.object(cli, "_ensure_background_service", return_value=True) as ensure,
                patch.object(cli, "_wait_for_snapshot") as wait,
                patch.object(cli, "_run_tui", return_value=0) as run_tui,
            ):
                code = cli.main([])

        self.assertEqual(code, 0)
        ensure.assert_called_once_with()
        wait.assert_called_once_with()
        run_tui.assert_called_once_with(
            demo=False,
            reduced_motion=False,
            show_mascot=True,
            theme=None,
        )

    def test_minimal_setup_adds_managed_opencode_and_opens_dashboard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, state = self._paths(tmp)
            stdout = io.StringIO()
            with (
                patch.object(cli, "config_path", return_value=cfg),
                patch.object(cli, "state_path", return_value=state),
                patch.object(cli.sys, "stdin", FakeTTY()),
                patch("builtins.input", side_effect=[""]),
                patch.object(cli, "_opencode_setup_available", return_value=True),
                patch.object(cli, "_ensure_background_service", return_value=True),
                patch.object(cli, "_wait_for_snapshot"),
                patch.object(cli, "_run_tui", return_value=0) as run_tui,
                redirect_stdout(stdout),
            ):
                code = cli._minimal_local_setup()

            config = load_config(cfg)

        self.assertEqual(code, 0)
        self.assertEqual(config.projects, ())
        self.assertEqual(len(config.sources), 1)
        self.assertEqual(config.sources[0].adapter, "opencode-http")
        self.assertIsNone(config.sources[0].base_url)
        text = stdout.getvalue()
        self.assertIn("Found OpenCode.", text)
        self.assertNotIn("Workspace", text)
        self.assertNotIn("SAVE LOCAL", text)
        self.assertNotIn("Project id", text)
        run_tui.assert_called_once_with(
            demo=False,
            reduced_motion=False,
            show_mascot=True,
            theme=None,
        )

    def test_project_add_uses_path_and_infers_name_and_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, state = self._paths(tmp)
            workspace = Path(tmp) / "My Useful Repo"
            workspace.mkdir()
            raw = add_opencode_source(empty_schema2_config())
            write_private_json(cfg, raw)
            stdout = io.StringIO()
            with (
                patch.object(cli, "config_path", return_value=cfg),
                patch.object(cli, "state_path", return_value=state),
                patch.object(cli, "_service_active", return_value=False),
                redirect_stdout(stdout),
            ):
                code = cli.main(["project", "add", str(workspace)])
            config = load_config(cfg)

        self.assertEqual(code, 0)
        self.assertEqual(len(config.projects), 1)
        self.assertEqual(config.projects[0].name, "My Useful Repo")
        self.assertEqual(config.projects[0].project_id, "my-useful-repo")
        self.assertEqual(config.projects[0].roots, (str(workspace.resolve()),))
        self.assertIn("Added My Useful Repo", stdout.getvalue())

    def test_new_local_project_with_spaces_saves_only_after_confirmation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, state = self._paths(tmp)
            workspace = Path(tmp) / "My Project Folder"
            workspace.mkdir()

            code, out, err = self._run(
                cfg,
                state,
                [
                    str(workspace),
                    "",
                    "",
                    "1",
                    "n",
                    "SAVE LOCAL",
                ],
            )

            self.assertEqual(code, 0)
            self.assertEqual(err, "")
            config = load_config(cfg)
            self.assertEqual(config.schema, 2)
            self.assertEqual(len(config.projects), 1)
            self.assertEqual(config.projects[0].name, "My Project Folder")
            self.assertEqual(config.projects[0].project_id, "my-project-folder")
            self.assertEqual(config.projects[0].roots, (str(workspace),))
            self.assertEqual(config.sources, ())
            self.assertEqual(config.transports, ())
            self.assertIn("Messaging: none (local-only)", out)
            self.assertIn("Telegram remains optional", out)

    def test_exact_command_is_stored_as_argv_and_never_probed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, state = self._paths(tmp)
            workspace = Path(tmp) / "Alpha"
            workspace.mkdir()
            command = "python -m status_tool --label 'hello world'"

            with patch(
                "byte_bot.projects.run_command",
                side_effect=AssertionError("setup executed configured command"),
            ):
                code, out, err = self._run(
                    cfg,
                    state,
                    [
                        str(workspace),
                        "Alpha",
                        "",
                        "2",
                        command,
                        "n",
                        "SAVE LOCAL",
                    ],
                )

            self.assertEqual(code, 0)
            self.assertEqual(err, "")
            source = load_config(cfg).sources[0]
            self.assertEqual(
                source.status_command,
                ("python", "-m", "status_tool", "--label", "hello world"),
            )
            self.assertIn(
                'exact command argv: ["python", "-m", "status_tool", "--label", "hello world"]',
                out,
            )
            self.assertIn("not run during setup", out)

    def test_journal_source_is_selected_without_reading_contents(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, state = self._paths(tmp)
            workspace = Path(tmp) / "Beta"
            workspace.mkdir()
            journal = workspace / "events file.jsonl"
            journal.write_text("private-event-content", encoding="utf-8")

            code, out, _ = self._run(
                cfg,
                state,
                [
                    str(workspace),
                    "Beta",
                    "",
                    "3",
                    str(journal),
                    "n",
                    "SAVE LOCAL",
                ],
            )

            self.assertEqual(code, 0)
            source = load_config(cfg).sources[0]
            self.assertEqual(source.journal, journal)
            self.assertIn(f"journal file: {journal}", out)
            self.assertNotIn("private-event-content", out)
            self.assertEqual(journal.read_text(encoding="utf-8"), "private-event-content")

    def test_opencode_setup_adds_machine_observer_without_contacting_service(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, state = self._paths(tmp)
            workspace = Path(tmp) / "Agent Project"
            workspace.mkdir()

            with patch(
                "byte_bot.adapters.opencode_http._http_get_json",
                side_effect=AssertionError("setup contacted OpenCode"),
            ):
                code, out, err = self._run(
                    cfg,
                    state,
                    [
                        str(workspace),
                        "Agent Project",
                        "",
                        "5",
                        "n",
                        "SAVE LOCAL",
                    ],
                )

            self.assertEqual(code, 0)
            self.assertEqual(err, "")
            config = load_config(cfg)
            self.assertEqual(len(config.projects), 1)
            self.assertEqual(len(config.sources), 1)
            source = config.sources[0]
            self.assertEqual(source.adapter, "opencode-http")
            self.assertIsNone(source.project_id)
            self.assertIsNone(source.base_url)
            self.assertIn("Machine source: OpenCode", out)
            self.assertIn("automatic managed-service discovery", out)
            self.assertIn("OpenCode is not contacted", out)

    def test_multiple_projects_are_saved_in_one_confirmation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, state = self._paths(tmp)
            one = Path(tmp) / "One"
            two = Path(tmp) / "Two"
            one.mkdir()
            two.mkdir()

            code, _, _ = self._run(
                cfg,
                state,
                [
                    str(one),
                    "Project One",
                    "",
                    "1",
                    "y",
                    str(two),
                    "Project Two",
                    "",
                    "1",
                    "n",
                    "SAVE LOCAL",
                ],
            )

            self.assertEqual(code, 0)
            config = load_config(cfg)
            self.assertEqual(
                [project.project_id for project in config.projects],
                ["project-one", "project-two"],
            )

    def test_managed_opencode_can_be_saved_without_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, state = self._paths(tmp)
            code, out, err = self._run(
                cfg,
                state,
                ["", "", "SAVE LOCAL"],
                managed_opencode=True,
            )

            self.assertEqual(code, 0)
            self.assertEqual(err, "")
            config = load_config(cfg)
            self.assertEqual(config.projects, ())
            self.assertEqual(len(config.sources), 1)
            self.assertEqual(config.sources[0].adapter, "opencode-http")
            self.assertIsNone(config.sources[0].base_url)
            self.assertIn("OpenCode managed service detected", out)
            self.assertIn("automatic local discovery", out)
            self.assertIn("Other / unassigned", out)

    def test_empty_first_setup_is_not_saved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, state = self._paths(tmp)
            code, out, _ = self._run(cfg, state, ["", "q"])

            self.assertEqual(code, 2)
            self.assertFalse(cfg.exists())
            self.assertFalse(state.parent.exists())
            self.assertIn("Nothing selected yet", out)
            self.assertIn("Setup cancelled", out)

    def test_declined_managed_opencode_then_empty_setup_is_not_saved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, state = self._paths(tmp)
            code, out, _ = self._run(
                cfg,
                state,
                ["n", "", "q"],
                managed_opencode=True,
            )

            self.assertEqual(code, 2)
            self.assertFalse(cfg.exists())
            self.assertFalse(state.parent.exists())
            self.assertIn("OpenCode managed service detected", out)
            self.assertIn("Nothing selected yet", out)

    def test_rerun_blank_retains_existing_config_byte_for_byte(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, state = self._paths(tmp)
            workspace = Path(tmp) / "Existing"
            workspace.mkdir()
            write_private_json(
                cfg,
                {
                    "schema": 2,
                    "machine_name": "My box",
                    "collection_seconds": 7,
                    "projects": [
                        {
                            "id": "existing",
                            "name": "Existing",
                            "roots": [str(workspace)],
                        }
                    ],
                    "sources": [],
                    "transports": [],
                },
            )
            before = cfg.read_bytes()

            code, out, err = self._run(cfg, state, [""])

            self.assertEqual(code, 0)
            self.assertEqual(err, "")
            self.assertEqual(cfg.read_bytes(), before)
            self.assertFalse(state.parent.exists())
            self.assertIn("kept unchanged", out)
            self.assertIn("byte-bot service install", out)

    def test_schema_one_requires_explicit_migration_without_rewrite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, state = self._paths(tmp)
            write_private_json(cfg, {"schema": 1, "projects": []})
            before = cfg.read_bytes()

            code, _, err = self._run(cfg, state, [])

            self.assertEqual(code, 2)
            self.assertEqual(cfg.read_bytes(), before)
            self.assertFalse(state.parent.exists())
            self.assertIn("--migrate-config", err)

    def test_non_tty_is_actionable_and_creates_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, state = self._paths(tmp)
            stdout = io.StringIO()
            stderr = io.StringIO()
            with (
                patch.object(cli, "config_path", return_value=cfg),
                patch.object(cli, "state_path", return_value=state),
                patch.object(cli.sys, "stdin", FakeNonTTY()),
                redirect_stdout(stdout),
                redirect_stderr(stderr),
            ):
                code = cli.main(["setup"])

            self.assertEqual(code, 2)
            self.assertEqual(stdout.getvalue(), "")
            self.assertIn("interactive terminal", stderr.getvalue())
            self.assertFalse(cfg.parent.exists())
            self.assertFalse(state.parent.exists())

    def test_telegram_flag_uses_guided_pairing_setup_path(self) -> None:
        with (
            patch.object(
                cli,
                "_setup_telegram_guided",
                return_value=7,
            ) as telegram_setup,
            patch.object(
                cli,
                "_setup_local_only",
                side_effect=AssertionError("local setup used"),
            ),
        ):
            code = cli.main(["setup", "--telegram"])
        self.assertEqual(code, 7)
        telegram_setup.assert_called_once_with(False)

    def test_cancel_at_each_prompt_keeps_first_run_completely_unwritten(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            workspace = root / "Project"
            workspace.mkdir()
            journal = workspace / "events.jsonl"
            journal.write_text("", encoding="utf-8")

            cases = {
                "workspace": ["q"],
                "name": [str(workspace), "q"],
                "id": [str(workspace), "Name", "q"],
                "source": [str(workspace), "Name", "", "q"],
                "command": [str(workspace), "Name", "", "2", "q"],
                "journal": [str(workspace), "Name", "", "3", "q"],
                "opencode": [str(workspace), "Name", "", "5", "q"],
                "another": [str(workspace), "Name", "", "1", "q"],
                "confirmation": [
                    str(workspace),
                    "Name",
                    "",
                    "1",
                    "n",
                    "q",
                ],
            }
            for label, answers in cases.items():
                with self.subTest(label=label):
                    cfg = root / label / "config" / "config.json"
                    state = root / label / "state" / "state.json"
                    code, out, _ = self._run(cfg, state, answers)
                    self.assertEqual(code, 2)
                    self.assertFalse(cfg.parent.exists())
                    self.assertFalse(state.parent.exists())
                    self.assertIn("Nothing was changed", out)

    def test_confirmation_other_than_exact_phrase_cancels_without_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, state = self._paths(tmp)
            workspace = Path(tmp) / "Project"
            workspace.mkdir()

            code, out, _ = self._run(
                cfg,
                state,
                [
                    str(workspace),
                    "",
                    "",
                    "1",
                    "n",
                    "yes",
                ],
            )
            self.assertEqual(code, 2)
            self.assertFalse(cfg.parent.exists())
            self.assertFalse(state.parent.exists())
            self.assertIn("Nothing was changed", out)

    def test_existing_config_is_not_overwritten_if_it_changes_while_prompt_is_open(self) -> None:
        class MutatingLock:
            def __init__(self, cfg: Path) -> None:
                self.cfg = cfg

            def __enter__(self) -> MutatingLock:
                raw = json.loads(self.cfg.read_text(encoding="utf-8"))
                raw["machine_name"] = "Changed elsewhere"
                write_private_json(self.cfg, raw)
                return self

            def __exit__(self, *_args: object) -> None:
                return None

        with tempfile.TemporaryDirectory() as tmp:
            cfg, state = self._paths(tmp)
            workspace = Path(tmp) / "Existing"
            new_workspace = Path(tmp) / "New"
            workspace.mkdir()
            new_workspace.mkdir()
            write_private_json(
                cfg,
                {
                    "schema": 2,
                    "machine_name": "Original",
                    "collection_seconds": 5,
                    "projects": [
                        {
                            "id": "existing",
                            "name": "Existing",
                            "roots": [str(workspace)],
                        }
                    ],
                    "sources": [],
                    "transports": [],
                },
            )

            with patch.object(
                cli,
                "_acquire_writer_lock",
                return_value=(MutatingLock(cfg), None),
            ):
                code, _, err = self._run(
                    cfg,
                    state,
                    [
                        str(new_workspace),
                        "New",
                        "",
                        "1",
                        "n",
                        "SAVE LOCAL",
                    ],
                )

            self.assertEqual(code, 1)
            self.assertIn("changed while setup was open", err)
            raw = json.loads(cfg.read_text(encoding="utf-8"))
            self.assertEqual(raw["machine_name"], "Changed elsewhere")
            self.assertEqual(len(raw["projects"]), 1)

    def test_existing_config_cancel_preserves_exact_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, state = self._paths(tmp)
            existing = Path(tmp) / "Existing"
            new = Path(tmp) / "New"
            existing.mkdir()
            new.mkdir()
            write_private_json(
                cfg,
                {
                    "schema": 2,
                    "machine_name": "Existing box",
                    "collection_seconds": 5,
                    "projects": [
                        {
                            "id": "existing",
                            "name": "Existing",
                            "roots": [str(existing)],
                        }
                    ],
                    "sources": [],
                    "transports": [],
                },
            )
            before = cfg.read_bytes()

            code, _, _ = self._run(
                cfg,
                state,
                [
                    str(new),
                    "New",
                    "",
                    "1",
                    "n",
                    "q",
                ],
            )

            self.assertEqual(code, 2)
            self.assertEqual(cfg.read_bytes(), before)
            self.assertFalse(state.parent.exists())


if __name__ == "__main__":
    unittest.main()
