from __future__ import annotations

import contextlib
import io
import unittest
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from textual.widgets import Button, DirectoryTree, Label, ListView, Static

import byte_bot.cli as cli
import byte_bot.tui as tui
from byte_bot.demo import dashboard_demo_scenario, select_demo_scenarios
from byte_bot.model import Lifecycle, Project


class TuiTests(unittest.IsolatedAsyncioTestCase):
    def test_byte_sprite_keeps_original_fixed_geometry(self) -> None:
        state = tui.ByteState(tui.ByteMood.WORKING, "Byte is working.")
        lines = tui._byte_text(state).splitlines()
        self.assertEqual(lines[:3], ["/\\_/\\", "( o.o )", "> ^ <"])
        self.assertEqual([len(line) for line in lines[:3]], [5, 7, 5])

    async def test_headless_shell_mounts_from_demo_snapshot(self) -> None:
        scenario = select_demo_scenarios("running")[0]
        app = tui.ByteTui(
            scenario.snapshot,
            now=scenario.viewed_at,
        )

        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            self.assertEqual(app.dashboard.project_count, 1)
            self.assertIsInstance(app.query_one("#overview"), Static)
            self.assertIsInstance(app.query_one("#projects"), ListView)
            self.assertIn("Worker Cedar", str(app.query_one("#agents", Static).content))
            self.assertIn("PENDING · unit tests", str(app.query_one("#checks", Static).content))
            self.assertIn("Sources: OK 1", str(app.query_one("#checks", Static).content))
            self.assertIn(
                "Nothing needs you right now.",
                str(app.query_one("#attention", Static).content),
            )
            self.assertIn("worker started", str(app.query_one("#recent", Static).content))
            worktree = str(app.query_one("#worktree", Static).content)
            self.assertIn("atlas · feat/byte-dashboard · @ 01234567", worktree)
            self.assertNotIn("/demo/", worktree)
            byte_widget = app.query_one("#byte", Static)
            self.assertIn("Byte is working.", str(byte_widget.content))
            self.assertIn("( o.o )", str(byte_widget.content))
            self.assertIn("> ^ <", str(byte_widget.content))
            self.assertNotIn("/|", str(byte_widget.content))
            self.assertNotIn("  / \\", str(byte_widget.content))
            help_widget = app.query_one("#help", Static)
            self.assertTrue(help_widget.has_class("hidden"))

            await pilot.press("?")
            await pilot.pause()
            self.assertFalse(help_widget.has_class("hidden"))

            await pilot.press("p")
            await pilot.pause()
            self.assertTrue(app._petting)
            self.assertIn("Byte purrs.", str(byte_widget.content))

    async def test_real_dashboard_exposes_add_project_button(self) -> None:
        scenario = select_demo_scenarios("running")[0]
        added: list[Path] = []

        def add_project(path: Path) -> str:
            added.append(path)
            return "Added"

        app = tui.ByteTui(
            scenario.snapshot,
            now=scenario.viewed_at,
            project_adder=add_project,
            show_add_project_button=True,
        )
        async with app.run_test(size=(90, 26)) as pilot:
            await pilot.pause()
            button = app.query_one("#add-project", Button)
            self.assertIn("Add project", str(button.label))
            self.assertIs(app._project_adder, add_project)

    async def test_project_button_hides_after_projects_exist_but_a_still_works(self) -> None:
        scenario = select_demo_scenarios("running")[0]
        app = tui.ByteTui(
            scenario.snapshot,
            now=scenario.viewed_at,
            project_adder=lambda path: f"Added {path}",
            show_add_project_button=False,
        )
        async with app.run_test(size=(90, 26)) as pilot:
            await pilot.pause()
            self.assertEqual(len(app.query("#add-project")), 0)
            await pilot.press("a")
            await pilot.pause()
            self.assertIsInstance(app.screen, tui.ProjectPicker)

    async def test_project_button_hides_after_first_successful_add(self) -> None:
        scenario = select_demo_scenarios("running")[0]
        app = tui.ByteTui(
            scenario.snapshot,
            now=scenario.viewed_at,
            project_adder=lambda path: f"Added {path}",
            show_add_project_button=True,
        )
        async with app.run_test(size=(90, 26)) as pilot:
            await pilot.pause()
            self.assertEqual(len(app.query("#add-project")), 1)
            app._project_chosen(Path.home())
            await pilot.pause()
            self.assertTrue(app.query_one("#add-project", Button).has_class("hidden"))

    async def test_telegram_status_and_t_setup_refresh_in_place(self) -> None:
        scenario = select_demo_scenarios("running")[0]
        calls: list[str] = []

        def setup() -> bool:
            calls.append("setup")
            return True

        app = tui.ByteTui(
            scenario.snapshot,
            now=scenario.viewed_at,
            telegram_configured=False,
            telegram_status_loader=lambda: True,
            telegram_setup=setup,
        )
        async with app.run_test(size=(100, 28)) as pilot:
            await pilot.pause()
            overview = app.query_one("#overview", Static)
            self.assertIn("Telegram not configured", str(overview.content))
            with patch.object(app, "suspend", return_value=contextlib.nullcontext()):
                app.action_setup_telegram()
            await pilot.pause()
            self.assertEqual(calls, ["setup"])
            self.assertIn("Telegram configured", str(overview.content))

    async def test_t_does_not_repair_already_configured_telegram(self) -> None:
        scenario = select_demo_scenarios("running")[0]
        calls: list[str] = []
        app = tui.ByteTui(
            scenario.snapshot,
            now=scenario.viewed_at,
            telegram_configured=True,
            telegram_setup=lambda: calls.append("setup") or True,
        )
        async with app.run_test(size=(100, 28)) as pilot:
            await pilot.pause()
            await pilot.press("t")
            await pilot.pause()
            self.assertEqual(calls, [])
            self.assertIn(
                "Telegram configured",
                str(app.query_one("#overview", Static).content),
            )

    async def test_ctrl_c_quits_like_q(self) -> None:
        scenario = select_demo_scenarios("running")[0]
        app = tui.ByteTui(scenario.snapshot, now=scenario.viewed_at)
        async with app.run_test(size=(90, 26)) as pilot:
            await pilot.pause()
            await pilot.press("ctrl+c")
            await pilot.pause()
            self.assertTrue(app._exit)

    async def test_project_picker_starts_at_home_and_requires_explicit_add(self) -> None:
        scenario = select_demo_scenarios("running")[0]
        added: list[Path] = []

        def add_project(path: Path) -> str:
            added.append(path)
            return "Added"

        app = tui.ByteTui(
            scenario.snapshot,
            now=scenario.viewed_at,
            project_adder=add_project,
        )
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.press("a")
            await pilot.pause()
            self.assertIsInstance(app.screen, tui.ProjectPicker)
            tree = app.screen.query_one("#project-tree", DirectoryTree)
            self.assertEqual(tree.path, Path.home())
            self.assertEqual(tree.root.data.path, Path.home())

            await pilot.press("enter")
            await pilot.pause()
            self.assertIsInstance(app.screen, tui.ProjectPicker)
            self.assertEqual(added, [])

            await pilot.click("#project-use")
            await pilot.pause()
            self.assertEqual(added, [Path.home()])
            self.assertIs(app.screen, app.screen_stack[0])

    async def test_dashboard_demo_renders_typed_activity(self) -> None:
        scenario = dashboard_demo_scenario()
        app = tui.ByteTui(scenario.snapshot, now=scenario.viewed_at)

        async with app.run_test(size=(120, 30)) as pilot:
            await pilot.pause()
            agents = str(app.query_one("#agents", Static).content)
            recent = str(app.query_one("#recent", Static).content)
            self.assertIn("↳ reading files · RUNNING", agents)
            self.assertIn("tool: reading-files · RUNNING", recent)
            self.assertNotIn("task:", recent)
            self.assertNotIn("/demo/", agents)

    async def test_responsive_breakpoints_keep_byte_intact(self) -> None:
        scenario = select_demo_scenarios("running")[0]
        app = tui.ByteTui(scenario.snapshot, now=scenario.viewed_at)

        async with app.run_test(size=(120, 28)) as pilot:
            await pilot.pause()
            self.assertEqual(app._layout_mode, "wide")
            self.assertEqual(type(app.query_one("#main").layout).__name__, "HorizontalLayout")

            await pilot.resize_terminal(80, 24)
            await pilot.pause()
            self.assertEqual(app._layout_mode, "medium")
            self.assertEqual(type(app.query_one("#main").layout).__name__, "VerticalLayout")

            await pilot.resize_terminal(60, 20)
            await pilot.pause()
            self.assertEqual(app._layout_mode, "narrow")
            self.assertEqual(type(app.query_one("#main").layout).__name__, "VerticalLayout")
            self.assertTrue(app.query_one("#masthead").has_class("narrow"))
            content = str(app.query_one("#byte", Static).content)
            self.assertIn("/\\_/\\", content)
            self.assertIn("( o.o )", content)
            self.assertIn("> ^ <", content)
            self.assertEqual(content.splitlines()[:3], ["/\\_/\\", "( o.o )", "> ^ <"])

            await pilot.resize_terminal(48, 20)
            await pilot.pause()
            content = str(app.query_one("#byte", Static).content)
            self.assertEqual(content.splitlines()[:3], ["/\\_/\\", "( o.o )", "> ^ <"])

    async def test_extreme_terminal_sizes_keep_dashboard_operable(self) -> None:
        scenario = dashboard_demo_scenario()
        app = tui.ByteTui(
            scenario.snapshot,
            now=scenario.viewed_at,
            reduced_motion=True,
        )

        async with app.run_test(size=(32, 10)) as pilot:
            await pilot.pause()
            self.assertEqual(app._layout_mode, "narrow")
            content = str(app.query_one("#byte", Static).content)
            self.assertEqual(
                content.splitlines()[:3],
                ["/\\_/\\", "( o.o )", "> ^ <"],
            )

            await pilot.resize_terminal(240, 80)
            await pilot.pause()
            self.assertEqual(app._layout_mode, "wide")
            self.assertIn("Project Atlas", str(app.query_one("#agents", Static).border_title))

            await pilot.resize_terminal(36, 12)
            await pilot.pause()
            self.assertEqual(app._layout_mode, "narrow")
            self.assertIn("reading files", str(app.query_one("#agents", Static).content))

    async def test_untrusted_text_is_literal_and_terminal_control_safe(self) -> None:
        scenario = dashboard_demo_scenario()
        unsafe_label = "[bold]Project Atlas[/bold]\x1b]52;c;clipboard\x07"
        unsafe_model = "[link=https://example.invalid]model[/link]\x1b[2J"
        snapshot = replace(
            scenario.snapshot,
            projects=tuple(
                replace(project, label=unsafe_label) for project in scenario.snapshot.projects
            ),
            sessions=tuple(
                replace(session, model=unsafe_model) for session in scenario.snapshot.sessions
            ),
        )
        app = tui.ByteTui(snapshot, now=scenario.viewed_at)

        async with app.run_test(size=(100, 28)) as pilot:
            await pilot.pause()
            for widget in app.query(Static):
                self.assertFalse(widget._render_markup)
            for widget in app.query(Label):
                self.assertFalse(widget._render_markup)

            agents = app.query_one("#agents", Static)
            combined = "\n".join(
                (
                    str(app.query_one("#overview", Static).content),
                    str(agents.content),
                    str(agents.border_title),
                    str(app.query_one("#projects", ListView).children[0]),
                )
            )
            self.assertNotIn("\x1b", combined)
            self.assertNotIn("\x07", combined)
            self.assertIn("[link=https://example.invalid]model[/link]", combined)
            self.assertIn("[bold]Project Atlas[/bold]", str(agents.border_title))

    async def test_project_navigation_updates_detail_and_inspect_mode(self) -> None:
        scenario = select_demo_scenarios("running")[0]
        beta = Project(id="beta", label="Project Beta")
        snapshot = replace(
            scenario.snapshot,
            projects=(*scenario.snapshot.projects, beta),
        )
        app = tui.ByteTui(snapshot, now=scenario.viewed_at)

        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            self.assertEqual(app._selected_project, 0)
            self.assertIn("Worker Cedar", str(app.query_one("#agents", Static).content))

            await pilot.press("j")
            await pilot.pause()
            self.assertEqual(app._selected_project, 1)
            self.assertIn(
                "No typed sessions observed.",
                str(app.query_one("#agents", Static).content),
            )

            await pilot.press("enter")
            await pilot.pause()
            self.assertTrue(app.query_one("#main").has_class("inspect"))

            await pilot.press("escape")
            await pilot.pause()
            self.assertFalse(app.query_one("#main").has_class("inspect"))

    async def test_resting_byte_has_one_small_idle_frame(self) -> None:
        scenario = select_demo_scenarios("healthy")[0]
        app = tui.ByteTui(scenario.snapshot, now=scenario.viewed_at)

        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            byte_widget = app.query_one("#byte", Static)
            app._advance_byte_frame()
            self.assertEqual(app._byte_frame, 1)
            self.assertIn("( u.u )", str(byte_widget.content))

    async def test_reduced_motion_freezes_resting_byte(self) -> None:
        scenario = select_demo_scenarios("healthy")[0]
        app = tui.ByteTui(
            scenario.snapshot,
            now=scenario.viewed_at,
            reduced_motion=True,
        )

        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            self.assertEqual(app._byte_frame, 0)
            app._advance_byte_frame()
            self.assertEqual(app._byte_frame, 0)

    async def test_theme_modes_mount_explicit_textual_theme(self) -> None:
        scenario = select_demo_scenarios("running")[0]
        expected = {
            "dark": "textual-dark",
            "light": "textual-light",
            "mono": "ansi-dark",
        }
        for byte_theme, textual_theme in expected.items():
            with self.subTest(theme=byte_theme):
                app = tui.ByteTui(
                    scenario.snapshot,
                    now=scenario.viewed_at,
                    reduced_motion=True,
                    theme=byte_theme,
                )
                async with app.run_test(size=(80, 24)) as pilot:
                    await pilot.pause()
                    self.assertTrue(app.screen.has_class(f"theme-{byte_theme}"))
                    self.assertEqual(app.theme, textual_theme)
                    self.assertIn(
                        "Worker Cedar",
                        str(app.query_one("#agents", Static).content),
                    )

    async def test_no_mascot_removes_byte_only(self) -> None:
        scenario = select_demo_scenarios("running")[0]
        app = tui.ByteTui(
            scenario.snapshot,
            now=scenario.viewed_at,
            show_mascot=False,
        )

        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            self.assertEqual(list(app.query("#byte")), [])
            self.assertIsInstance(app.query_one("#overview"), Static)
            self.assertIsInstance(app.query_one("#projects"), ListView)

    async def test_shell_handles_missing_snapshot(self) -> None:
        app = tui.ByteTui(None)

        async with app.run_test(size=(72, 20)) as pilot:
            await pilot.pause()
            self.assertFalse(app.dashboard.available)
            self.assertEqual(app.dashboard.projects, ())

    async def test_live_cache_refresh_updates_state_without_reopening(self) -> None:
        running = select_demo_scenarios("running")[0]
        ready = select_demo_scenarios("ready")[0]
        app = tui.ByteTui(
            running.snapshot,
            now=running.viewed_at,
            snapshot_loader=lambda: ready.snapshot,
        )

        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            self.assertEqual(app.dashboard.byte.mood, tui.ByteMood.WORKING)
            await app._refresh_from_cache()
            await pilot.pause()
            self.assertEqual(app.dashboard.byte.mood, tui.ByteMood.NEEDS_YOU)
            self.assertIn("READY", str(app.query_one("#agents", Static).content))
            self.assertIn("Byte needs you.", str(app.query_one("#byte", Static).content))

    async def test_live_refresh_preserves_selected_project_and_inspect_mode(self) -> None:
        scenario = dashboard_demo_scenario()
        refreshed = replace(
            scenario.snapshot,
            generated_at=scenario.snapshot.generated_at + timedelta(seconds=2),
        )
        app = tui.ByteTui(
            scenario.snapshot,
            now=scenario.viewed_at,
            snapshot_loader=lambda: refreshed,
        )

        async with app.run_test(size=(100, 26)) as pilot:
            await pilot.pause()
            await pilot.press("j")
            await pilot.pause()
            self.assertEqual(app._selected_project_id(), "cedar")
            await pilot.press("enter")
            await pilot.pause()
            self.assertTrue(app._inspect_mode)

            await app._refresh_from_cache()
            await pilot.pause()
            self.assertEqual(app._selected_project_id(), "cedar")
            self.assertTrue(app._inspect_mode)
            self.assertTrue(app.query_one("#main").has_class("inspect"))

    async def test_refresh_exits_inspect_if_selected_project_disappears(self) -> None:
        scenario = dashboard_demo_scenario()
        atlas_only = replace(
            scenario.snapshot,
            projects=(scenario.snapshot.projects[0],),
            sessions=tuple(
                item for item in scenario.snapshot.sessions if item.project_id == "atlas"
            ),
            checks=tuple(item for item in scenario.snapshot.checks if item.project_id == "atlas"),
            source_health=tuple(
                item
                for item in scenario.snapshot.source_health
                if item.source_id == "demo-opencode"
            ),
        )
        app = tui.ByteTui(
            scenario.snapshot,
            now=scenario.viewed_at,
            snapshot_loader=lambda: atlas_only,
        )

        async with app.run_test(size=(100, 26)) as pilot:
            await pilot.pause()
            await pilot.press("j")
            await pilot.press("enter")
            await pilot.pause()
            self.assertEqual(app._selected_project_id(), "cedar")
            self.assertTrue(app._inspect_mode)

            await app._refresh_from_cache()
            await pilot.pause()
            self.assertEqual(app._selected_project_id(), "atlas")
            self.assertFalse(app._inspect_mode)
            self.assertFalse(app.query_one("#main").has_class("inspect"))

    async def test_unreadable_cache_fails_closed_to_unknown(self) -> None:
        running = select_demo_scenarios("running")[0]

        def fail_load():
            raise ValueError("synthetic malformed cache")

        app = tui.ByteTui(
            running.snapshot,
            now=running.viewed_at,
            snapshot_loader=fail_load,
        )
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            await app._refresh_from_cache()
            await pilot.pause()
            self.assertFalse(app.dashboard.available)
            self.assertEqual(app.dashboard.byte.mood, tui.ByteMood.UNKNOWN)
            self.assertIn(
                "Status unavailable · UNKNOWN",
                str(app.query_one("#overview", Static).content),
            )

    async def test_unchanged_cache_keeps_project_widgets_mounted(self) -> None:
        running = select_demo_scenarios("running")[0]
        app = tui.ByteTui(
            running.snapshot,
            now=running.viewed_at,
            snapshot_loader=lambda: running.snapshot,
        )
        async with app.run_test(size=(80, 24)) as pilot:
            await pilot.pause()
            projects = app.query_one("#projects", ListView)
            original_item = projects.children[0]
            await app._refresh_from_cache()
            await pilot.pause()
            self.assertIs(projects.children[0], original_item)


class TuiCliTests(unittest.TestCase):
    def test_demo_tui_does_not_read_real_state(self) -> None:
        captured: dict[str, object] = {}

        def fake_run(
            snapshot,
            *,
            now=None,
            snapshot_loader=None,
            refresh_interval_seconds=2.0,
            cache_error=False,
            require_tty=True,
            reduced_motion=False,
            show_mascot=True,
            theme="dark",
            project_adder=None,
            show_add_project_button=False,
            telegram_configured=None,
            telegram_status_loader=None,
            telegram_setup=None,
        ):
            captured["snapshot"] = snapshot
            captured["now"] = now
            captured["snapshot_loader"] = snapshot_loader
            captured["refresh_interval_seconds"] = refresh_interval_seconds
            captured["cache_error"] = cache_error
            captured["require_tty"] = require_tty
            captured["reduced_motion"] = reduced_motion
            captured["show_mascot"] = show_mascot
            captured["theme"] = theme
            captured["project_adder"] = project_adder
            captured["show_add_project_button"] = show_add_project_button
            captured["telegram_configured"] = telegram_configured
            captured["telegram_status_loader"] = telegram_status_loader
            captured["telegram_setup"] = telegram_setup
            return 0

        with (
            patch.object(
                cli,
                "load_cached_snapshot",
                side_effect=AssertionError("real state must not be read"),
            ),
            patch.object(
                cli,
                "state_path",
                side_effect=AssertionError("real path must not be resolved"),
            ),
            patch.object(tui, "run_tui", side_effect=fake_run),
        ):
            self.assertEqual(
                cli.main(["tui", "--demo", "--reduced-motion", "--no-mascot"]),
                0,
            )

        snapshot = captured["snapshot"]
        self.assertTrue(any(item.lifecycle is Lifecycle.RUNNING for item in snapshot.sessions))
        self.assertEqual(len(snapshot.projects), 2)
        self.assertEqual(len(snapshot.sessions), 3)
        self.assertTrue(any(item.lifecycle is Lifecycle.READY for item in snapshot.sessions))
        self.assertIsNotNone(captured["now"])
        self.assertIsNone(captured["snapshot_loader"])
        self.assertIs(captured["cache_error"], False)
        self.assertIs(captured["reduced_motion"], True)
        self.assertIs(captured["show_mascot"], False)
        self.assertEqual(captured["theme"], "dark")

    def test_tui_theme_flag_and_no_color_are_explicit(self) -> None:
        captured: list[str] = []

        def fake_run(snapshot, **kwargs):
            captured.append(kwargs["theme"])
            return 0

        with (
            patch.object(tui, "run_tui", side_effect=fake_run),
            patch.dict(cli.os.environ, {"NO_COLOR": "1"}, clear=False),
        ):
            self.assertEqual(cli.main(["tui", "--demo"]), 0)
            self.assertEqual(cli.main(["tui", "--demo", "--theme", "light"]), 0)

        self.assertEqual(captured, ["mono", "light"])

    def test_real_tui_receives_only_a_local_cache_reader(self) -> None:
        state_file = Path("/tmp/byte-bot-test-state.json")
        running = select_demo_scenarios("running")[0]
        ready = select_demo_scenarios("ready")[0]
        loads: list[Path] = []
        captured: dict[str, object] = {}

        def fake_load(path: Path):
            loads.append(path)
            return running.snapshot if len(loads) == 1 else ready.snapshot

        def fake_run(snapshot, **kwargs):
            captured["snapshot"] = snapshot
            captured.update(kwargs)
            loader = kwargs["snapshot_loader"]
            captured["refreshed_snapshot"] = loader()
            return 0

        with (
            patch.object(cli, "state_path", return_value=state_file),
            patch.object(cli, "load_cached_snapshot", side_effect=fake_load),
            patch.object(tui, "run_tui", side_effect=fake_run),
        ):
            self.assertEqual(cli.main(["tui"]), 0)

        self.assertEqual(captured["snapshot"], running.snapshot)
        self.assertEqual(captured["refreshed_snapshot"], ready.snapshot)
        self.assertEqual(loads, [state_file, state_file])
        self.assertIs(captured["cache_error"], False)

    def test_real_tui_opens_unknown_when_initial_cache_is_malformed(self) -> None:
        state_file = Path("/tmp/byte-bot-test-state.json")
        captured: dict[str, object] = {}

        def fake_run(snapshot, **kwargs):
            captured["snapshot"] = snapshot
            captured.update(kwargs)
            return 0

        with (
            patch.object(cli, "state_path", return_value=state_file),
            patch.object(
                cli,
                "load_cached_snapshot",
                side_effect=ValueError("synthetic malformed cache"),
            ),
            patch.object(tui, "run_tui", side_effect=fake_run),
        ):
            self.assertEqual(cli.main(["tui"]), 0)

        self.assertIsNone(captured["snapshot"])
        self.assertIs(captured["cache_error"], True)
        self.assertIsNotNone(captured["snapshot_loader"])

    def test_dumb_terminal_refuses_full_screen_shell(self) -> None:
        scenario = select_demo_scenarios("running")[0]
        stderr = io.StringIO()

        with (
            patch.object(tui.sys.stdout, "isatty", return_value=True),
            patch.dict(tui.os.environ, {"TERM": "dumb"}, clear=False),
            contextlib.redirect_stderr(stderr),
        ):
            code = tui.run_tui(
                scenario.snapshot,
                now=scenario.viewed_at,
                require_tty=True,
            )

        self.assertEqual(code, 2)
        self.assertIn("Interactive TUI unavailable", stderr.getvalue())

    def test_non_tty_refuses_full_screen_shell(self) -> None:
        scenario = select_demo_scenarios("running")[0]
        stderr = io.StringIO()

        with (
            patch.object(tui.sys.stdout, "isatty", return_value=False),
            contextlib.redirect_stderr(stderr),
        ):
            code = tui.run_tui(
                scenario.snapshot,
                now=scenario.viewed_at,
                require_tty=True,
            )

        self.assertEqual(code, 2)
        self.assertIn("Interactive TUI unavailable", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
