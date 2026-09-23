"""Textual presentation shell for cached byte-bot snapshots."""

from __future__ import annotations

import os
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from textual import events
from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, DirectoryTree, Label, ListItem, ListView, Static

from byte_bot.model import Freshness, Snapshot
from byte_bot.presentation import (
    ByteMood,
    ByteState,
    DashboardModel,
    ProjectSummary,
    build_dashboard_model,
)


def _safe_tui_text(value: str) -> str:
    """Keep source text literal and remove terminal control characters."""

    chars: list[str] = []
    for char in value:
        code = ord(char)
        if char == "\n":
            chars.append(char)
        elif char == "\t":
            chars.append(" ")
        elif code < 0x20 or 0x7F <= code <= 0x9F:
            chars.append("�")
        else:
            chars.append(char)
    return "".join(chars)


BYTE_FACES: dict[ByteMood, tuple[str, str, str]] = {
    ByteMood.WORKING: ("/\\_/\\", "( o.o )", "> ^ <"),
    ByteMood.NEEDS_YOU: ("/\\_/\\", "( o.o )", "> ^ <"),
    ByteMood.ALERT: ("/\\_/\\", "( O.O )", "> ^ <"),
    ByteMood.COMPLETE: ("/\\_/\\", "( ^.^ )", "> ^ <"),
    ByteMood.RESTING: ("/\\_/\\", "( -.- )", "> ^ <"),
    ByteMood.STALE: ("/\\_/\\", "( ?.?)", "> ^ <"),
    ByteMood.UNKNOWN: ("/\\_/\\", "( ._. )", "> ^ <"),
}


def _byte_text(
    state: ByteState,
    *,
    resting_frame: int = 0,
    petting: bool = False,
) -> str:
    if petting:
        sprite = ("/\\_/\\", "( ^.^ )", "> ^ <")
        line = "Byte purrs."
    else:
        sprite = BYTE_FACES[state.mood]
        if state.mood is ByteMood.RESTING and resting_frame % 2 == 1:
            sprite = (sprite[0], "( u.u )", sprite[-1])
        line = state.line
    return "\n".join((*sprite, line))


def _counts_text(counts: tuple[tuple[str, int], ...], *, empty: str) -> str:
    if not counts:
        return empty
    return " · ".join(f"{name} {count}" for name, count in counts)


def _age_text(seconds: int) -> str:
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m"
    return f"{seconds // 3600}h"


def _project_text(project: ProjectSummary) -> str:
    workers = _counts_text(project.lifecycle_counts, empty="no typed sessions")
    checks = _counts_text(project.check_counts, empty="checks none")
    sources = _counts_text(project.source_health_counts, empty="sources UNKNOWN")
    return (
        f"{project.label}\n"
        f"  {workers} · {checks} · {sources} · blockers {project.unresolved_blockers}"
    )


def _project_class(project: ProjectSummary) -> str:
    checks = dict(project.check_counts)
    health = dict(project.source_health_counts)
    lifecycle = dict(project.lifecycle_counts)
    if (
        project.unresolved_blockers
        or checks.get("FAIL", 0)
        or lifecycle.get("FAILED", 0)
        or health.get("ERROR", 0)
    ):
        return "project-alert"
    if project.stale_sessions or health.get("DEGRADED", 0):
        return "project-warn"
    if lifecycle.get("READY", 0):
        return "project-ready"
    if lifecycle.get("RUNNING", 0) or lifecycle.get("QUEUED", 0):
        return "project-active"
    return "project-calm"


def _agents_text(project: ProjectSummary) -> str:
    if not project.agents:
        return "No typed sessions observed."
    lines: list[str] = []
    for agent in project.agents:
        lines.append(f"{agent.label} · {agent.state} · {_age_text(agent.age_seconds)}")
        details = " · ".join(part for part in (agent.model, agent.usage) if part)
        if details:
            lines.append(f"  {details}")
        if agent.intervention is not None:
            lines.append(f"  ↳ {agent.intervention}")
        elif agent.activity is not None:
            activity_state = (
                agent.activity.freshness.value
                if agent.activity.freshness in {Freshness.STALE, Freshness.UNKNOWN}
                else agent.activity.state
            )
            activity_label = agent.activity.label.replace("-", " ")
            lines.append(
                f"  ↳ {activity_label} · {activity_state} · {_age_text(agent.activity.age_seconds)}"
            )
    return "\n".join(lines)


def _worktree_text(project: ProjectSummary) -> str:
    if not project.worktrees:
        return "No verified worktree metadata."
    lines: list[str] = []
    for item in project.worktrees:
        parts = [item.label]
        if item.branch is not None:
            parts.append(item.branch)
        elif item.commit is not None:
            parts.append("detached")
        if item.commit is not None:
            parts.append(f"@ {item.commit}")
        lines.append(" · ".join(parts))
    return "\n".join(lines)


def _checks_text(project: ProjectSummary) -> str:
    health = _counts_text(project.source_health_counts, empty="UNKNOWN")
    if not project.checks:
        return f"Checks: none observed\nSources: {health}"
    lines = [f"{item.result} · {item.name}" for item in project.checks]
    lines.append(f"Sources: {health}")
    return "\n".join(lines)


def _attention_text(project: ProjectSummary) -> str:
    if not project.attention:
        return "Nothing needs you right now."
    return "\n".join(f"{item.text}" for item in project.attention)


def _recent_text(project: ProjectSummary) -> str:
    if not project.recent_activity:
        return "No recent semantic events."
    return "\n".join(
        f"{_age_text(item.age_seconds)} ago · {item.kind}" for item in project.recent_activity
    )


def _overview_text(
    model: DashboardModel,
    *,
    cache_error: bool = False,
    telegram_configured: bool | None = None,
) -> str:
    telegram = (
        ""
        if telegram_configured is None
        else " · Telegram configured"
        if telegram_configured
        else " · Telegram not configured"
    )
    if not model.available:
        if cache_error:
            return f"Status unavailable · UNKNOWN{telegram}\nByte could not read local status."
        return f"Waiting for status · UNKNOWN{telegram}\nByte is starting local monitoring."
    health = _counts_text(model.source_health_counts, empty="UNKNOWN")
    age = model.age_seconds if model.age_seconds is not None else 0
    noun = "project" if model.project_count == 1 else "projects"
    state_counts: dict[str, int] = {}
    for project in model.projects:
        for state, count in project.lifecycle_counts:
            state_counts[state] = state_counts.get(state, 0) + count
    priority = ("BLOCKED", "FAILED", "READY", "RUNNING", "QUEUED", "DONE", "IDLE")
    headline = next(
        (f"{state} {state_counts[state]}" for state in priority if state_counts.get(state)),
        "no active sessions",
    )
    blockers = sum(project.unresolved_blockers for project in model.projects)
    collection = ""
    if model.error_count or model.warning_count:
        collection = f" · collect {model.error_count}E/{model.warning_count}W"
    return (
        f"byte-bot  {model.machine_name}  · updated {_age_text(age)}{telegram}\n"
        f"{model.project_count} {noun} · {headline} · blockers {blockers} · src {health}"
        f"{collection}"
    )


class ProjectPicker(ModalScreen[Path | None]):
    """Local directory picker for an explicit Add project action."""

    BINDINGS = [("escape", "cancel", "Cancel")]
    CSS = """
    ProjectPicker {
        align: center middle;
        background: $background 70%;
    }
    #project-picker {
        width: 80%;
        height: 80%;
        border: round $accent;
        padding: 1 2;
        background: $surface;
    }
    #project-tree {
        height: 1fr;
        margin: 1 0;
    }
    #project-actions {
        height: auto;
    }
    #project-use, #project-cancel {
        width: auto;
        margin-right: 1;
    }
    """

    def compose(self) -> ComposeResult:
        with Vertical(id="project-picker"):
            yield Static("Add project")
            yield Static("Open folders, then add the highlighted folder.")
            yield DirectoryTree(Path.home(), id="project-tree")
            with Horizontal(id="project-actions"):
                yield Button("Add this folder", id="project-use", variant="primary")
                yield Button("Cancel", id="project-cancel")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "project-use":
            node = self.query_one("#project-tree", DirectoryTree).cursor_node
            if node is not None and node.data is not None:
                self.dismiss(node.data.path)
        elif event.button.id == "project-cancel":
            self.dismiss(None)

    def action_cancel(self) -> None:
        self.dismiss(None)


class ByteTui(App[None]):
    """Thin UI layer over the pure DashboardModel."""

    TITLE = "byte-bot"
    SUB_TITLE = "local agent status"
    BINDINGS = [
        ("q", "quit", "Quit"),
        ("ctrl+c", "quit", "Quit"),
        ("?", "toggle_help", "Help"),
        ("p", "pet_byte", "Pet Byte"),
        ("a", "add_project", "Add project"),
        ("t", "setup_telegram", "Telegram"),
        ("j", "next_project", "Next"),
        ("k", "previous_project", "Previous"),
        ("enter", "inspect_project", "Inspect"),
        ("escape", "back", "Back"),
    ]

    CSS = """
    Screen {
        background: #0B1220;
        color: #F8FAFC;
        overflow-x: hidden;
    }

    #masthead {
        height: auto;
        layout: horizontal;
        border: round #334155;
        margin: 0 1;
        padding: 1 2;
    }
    #overview {
        width: 1fr;
        height: auto;
        color: #F8FAFC;
    }
    #byte {
        width: 24;
        height: auto;
        color: #A78BFA;
        text-align: center;
        text-style: bold;
    }

    #main {
        height: auto;
        layout: horizontal;
        margin: 0 1;
    }
    #left-column { width: 2fr; height: auto; }
    #right-column { width: 1fr; height: auto; }

    .panel {
        background: transparent;
        border: round #334155;
        margin: 0 0 1 0;
        padding: 0 1;
        height: auto;
    }
    #projects { border-title-color: #A78BFA; max-height: 9; }
    #add-project { width: auto; margin: 0 0 1 1; }
    #agents { border-title-color: #67E8F9; max-height: 11; }
    #worktree { border-title-color: #A78BFA; max-height: 7; }
    #checks { border-title-color: #4ADE80; max-height: 9; }
    #attention { border-title-color: #FBBF24; max-height: 8; }
    #recent { border-title-color: #67E8F9; max-height: 8; }
    #keys, #help {
        color: #94A3B8;
        margin: 0 2;
        height: auto;
    }
    #keys { text-style: dim; }

    ListView { background: transparent; }
    ListView > ListItem { height: auto; padding: 0 1; }
    ListView > ListItem.--highlight {
        background: #172033;
        text-style: bold;
    }

    #main.medium, #main.narrow { layout: vertical; }
    #main.medium #left-column, #main.medium #right-column,
    #main.narrow #left-column, #main.narrow #right-column {
        width: 1fr;
        height: auto;
    }
    #masthead.narrow { layout: vertical; }
    #masthead.narrow #byte { width: 1fr; text-align: center; }
    #main.narrow #recent, #main.narrow #checks { display: none; }
    #main.inspect #projects { display: none; }
    #main.inspect #recent { display: none; }

    .project-alert { color: #FB7185; }
    .project-warn { color: #FBBF24; }
    .project-ready { color: #A78BFA; }
    .project-active { color: #67E8F9; }
    .project-calm { color: #4ADE80; }
    #attention.alert { border-title-color: #FB7185; }
    #attention.ready { border-title-color: #A78BFA; }
    #attention.warn { border-title-color: #FBBF24; }
    #attention.clear { border-title-color: #4ADE80; }

    Screen.theme-light {
        background: #F8FAFC;
        color: #0F172A;
    }
    Screen.theme-light #masthead { border: round #CBD5E1; }
    Screen.theme-light #overview { color: #0F172A; }
    Screen.theme-light #byte { color: #7C3AED; }
    Screen.theme-light .panel { border: round #CBD5E1; }
    Screen.theme-light #projects { border-title-color: #7C3AED; }
    Screen.theme-light #agents { border-title-color: #0E7490; }
    Screen.theme-light #worktree { border-title-color: #7C3AED; }
    Screen.theme-light #checks { border-title-color: #15803D; }
    Screen.theme-light #attention { border-title-color: #B45309; }
    Screen.theme-light #recent { border-title-color: #0E7490; }
    Screen.theme-light #keys, Screen.theme-light #help { color: #475569; }
    Screen.theme-light ListView > ListItem.--highlight {
        background: #EEF2FF;
        text-style: bold;
    }
    Screen.theme-light .project-alert { color: #BE123C; }
    Screen.theme-light .project-warn { color: #B45309; }
    Screen.theme-light .project-ready { color: #7C3AED; }
    Screen.theme-light .project-active { color: #0E7490; }
    Screen.theme-light .project-calm { color: #15803D; }
    Screen.theme-light #attention.alert { border-title-color: #BE123C; }
    Screen.theme-light #attention.ready { border-title-color: #7C3AED; }
    Screen.theme-light #attention.warn { border-title-color: #B45309; }
    Screen.theme-light #attention.clear { border-title-color: #15803D; }

    Screen.theme-mono {
        background: ansi_default;
        color: ansi_default;
    }
    Screen.theme-mono #masthead,
    Screen.theme-mono .panel {
        border: round ansi_default;
    }
    Screen.theme-mono #overview,
    Screen.theme-mono #byte,
    Screen.theme-mono #keys,
    Screen.theme-mono #help,
    Screen.theme-mono .project-alert,
    Screen.theme-mono .project-warn,
    Screen.theme-mono .project-ready,
    Screen.theme-mono .project-active,
    Screen.theme-mono .project-calm {
        color: ansi_default;
    }
    Screen.theme-mono #projects,
    Screen.theme-mono #agents,
    Screen.theme-mono #worktree,
    Screen.theme-mono #checks,
    Screen.theme-mono #attention,
    Screen.theme-mono #recent,
    Screen.theme-mono #attention.alert,
    Screen.theme-mono #attention.ready,
    Screen.theme-mono #attention.warn,
    Screen.theme-mono #attention.clear {
        border-title-color: ansi_default;
    }
    Screen.theme-mono ListView > ListItem.--highlight {
        background: ansi_default;
        color: ansi_default;
        text-style: reverse bold;
    }

    .hidden { display: none; }
    """

    def __init__(
        self,
        snapshot: Snapshot | None,
        *,
        now: datetime | None = None,
        snapshot_loader: Callable[[], Snapshot | None] | None = None,
        refresh_interval_seconds: float = 2.0,
        cache_error: bool = False,
        reduced_motion: bool = False,
        show_mascot: bool = True,
        theme: str = "dark",
        project_adder: Callable[[Path], str] | None = None,
        show_add_project_button: bool = False,
        telegram_configured: bool | None = None,
        telegram_status_loader: Callable[[], bool] | None = None,
        telegram_setup: Callable[[], bool] | None = None,
    ) -> None:
        super().__init__()
        if refresh_interval_seconds <= 0:
            raise ValueError("refresh_interval_seconds must be positive")
        if theme not in {"dark", "light", "mono"}:
            raise ValueError("theme must be dark, light, or mono")
        self._snapshot = snapshot
        self._snapshot_loader = snapshot_loader
        self._refresh_interval_seconds = refresh_interval_seconds
        self._cache_error = cache_error
        self.dashboard = build_dashboard_model(snapshot, now=now)
        self.reduced_motion = reduced_motion
        self.show_mascot = show_mascot
        self.byte_theme = theme
        self.theme = {
            "dark": "textual-dark",
            "light": "textual-light",
            "mono": "ansi-dark",
        }[theme]
        self._byte_frame = 0
        self._petting = False
        self._selected_project = 0
        self._layout_mode = "wide"
        self._inspect_mode = False
        self._project_adder = project_adder
        self._show_add_project_button = show_add_project_button
        self._telegram_configured = telegram_configured
        self._telegram_status_loader = telegram_status_loader
        self._telegram_setup = telegram_setup

    def _key_legend(self, mode: str) -> str:
        parts: list[str] = []
        if self._project_adder is not None:
            parts.append("a add" if mode == "narrow" else "a add project")
        if self._telegram_setup is not None:
            parts.append("t Telegram")
        if mode == "narrow":
            parts.extend(("j/k", "Enter", "Esc", "q/^C"))
        else:
            parts.extend(("j/k move", "Enter inspect", "Esc back", "q/Ctrl+C quit"))
        return " · ".join(parts)

    def compose(self) -> ComposeResult:
        with Horizontal(id="masthead", classes="wide"):
            yield Static(
                _safe_tui_text(
                    _overview_text(
                        self.dashboard,
                        cache_error=self._cache_error,
                        telegram_configured=self._telegram_configured,
                    )
                ),
                id="overview",
                markup=False,
            )
            if self.show_mascot:
                yield Static(
                    _safe_tui_text(_byte_text(self.dashboard.byte)),
                    id="byte",
                    markup=False,
                )

        project_items = [
            ListItem(
                Label(_safe_tui_text(_project_text(project)), markup=False),
                classes=_project_class(project),
            )
            for project in self.dashboard.projects
        ]
        projects = ListView(*project_items, id="projects", classes="panel")
        projects.border_title = " PROJECTS "

        agents = Static("No project selected.", id="agents", classes="panel", markup=False)
        agents.border_title = " AGENTS "
        worktree = Static("No project selected.", id="worktree", classes="panel", markup=False)
        worktree.border_title = " WORKTREE "
        checks = Static("No project selected.", id="checks", classes="panel", markup=False)
        checks.border_title = " CHECKS / SOURCES "

        attention = Static(
            "Nothing needs you right now.",
            id="attention",
            classes="panel clear",
            markup=False,
        )
        attention.border_title = " ATTENTION "
        recent = Static("No recent semantic events.", id="recent", classes="panel", markup=False)
        recent.border_title = " RECENT "

        with Horizontal(id="main", classes="wide"):
            with Vertical(id="left-column"):
                yield projects
                if self._project_adder is not None and self._show_add_project_button:
                    yield Button("+ Add project", id="add-project")
                yield agents
                yield worktree
            with Vertical(id="right-column"):
                yield attention
                yield checks
                yield recent

        yield Static(
            self._key_legend("wide"),
            id="keys",
            markup=False,
        )
        yield Static(
            "Local status · project changes stay on this machine.",
            id="help",
            classes="hidden",
            markup=False,
        )

    def on_mount(self) -> None:
        self.screen.add_class(f"theme-{self.byte_theme}")
        self._apply_layout(self.size.width)
        self._render_byte()
        projects = self.query_one("#projects", ListView)
        if self.dashboard.projects:
            projects.index = 0
            projects.focus()
        self._render_project_detail()
        if self._snapshot_loader is not None:
            self.set_interval(
                self._refresh_interval_seconds,
                self._refresh_from_cache,
            )
        if self.show_mascot and not self.reduced_motion:
            self.set_interval(3.0, self._advance_byte_frame)

    def on_resize(self, event: events.Resize) -> None:
        self._apply_layout(event.size.width)

    def _selected_project_id(self) -> str | None:
        project = self._current_project()
        return None if project is None else project.project_id

    def _project_items(self) -> list[ListItem]:
        return [
            ListItem(
                Label(_safe_tui_text(_project_text(project)), markup=False),
                classes=_project_class(project),
            )
            for project in self.dashboard.projects
        ]

    def _update_static(self, selector: str, text: str) -> None:
        widget = self.query_one(selector, Static)
        safe = _safe_tui_text(text)
        if str(widget.content) != safe:
            widget.update(safe)

    async def _rebuild_project_list(self, selected_project_id: str | None) -> None:
        projects = self.query_one("#projects", ListView)
        had_focus = projects.has_focus
        await projects.clear()
        items = self._project_items()
        if items:
            await projects.extend(items)

        if not self.dashboard.projects:
            self._selected_project = 0
            self._inspect_mode = False
            self.query_one("#main").remove_class("inspect")
            return

        selected_index = next(
            (
                index
                for index, project in enumerate(self.dashboard.projects)
                if project.project_id == selected_project_id
            ),
            None,
        )
        if selected_index is None:
            selected_index = 0
            if selected_project_id is not None:
                self._inspect_mode = False
                self.query_one("#main").remove_class("inspect")
        self._selected_project = selected_index
        projects.index = selected_index
        if had_focus:
            projects.focus()

    async def _refresh_from_cache(self) -> None:
        if self._snapshot_loader is None:
            return

        selected_project_id = self._selected_project_id()
        previous_snapshot = self._snapshot
        try:
            snapshot = self._snapshot_loader()
            self._cache_error = False
        except Exception:
            snapshot = None
            self._cache_error = True

        snapshot_changed = snapshot != previous_snapshot
        self._snapshot = snapshot
        self.dashboard = build_dashboard_model(snapshot, now=datetime.now(UTC))

        self._update_static(
            "#overview",
            _overview_text(
                self.dashboard,
                cache_error=self._cache_error,
                telegram_configured=self._telegram_configured,
            ),
        )
        if snapshot_changed:
            await self._rebuild_project_list(selected_project_id)

        self._render_project_detail()
        self._render_byte()

    def _apply_layout(self, width: int) -> None:
        mode = "wide" if width >= 110 else "medium" if width >= 72 else "narrow"
        main = self.query_one("#main")
        masthead = self.query_one("#masthead")
        if mode == self._layout_mode and main.has_class(mode) and masthead.has_class(mode):
            return
        for widget in (main, masthead):
            for name in ("wide", "medium", "narrow"):
                widget.remove_class(name)
            widget.add_class(mode)
        keys = self.query_one("#keys", Static)
        keys.update(self._key_legend(mode))
        self._layout_mode = mode

    def _current_project(self) -> ProjectSummary | None:
        if not self.dashboard.projects:
            return None
        index = min(max(self._selected_project, 0), len(self.dashboard.projects) - 1)
        return self.dashboard.projects[index]

    def _render_project_detail(self) -> None:
        project = self._current_project()
        agents = self.query_one("#agents", Static)
        worktree = self.query_one("#worktree", Static)
        checks = self.query_one("#checks", Static)
        attention = self.query_one("#attention", Static)
        if project is None:
            agents.border_title = " AGENTS "
            worktree.border_title = " WORKTREE "
            checks.border_title = " CHECKS / SOURCES "
            self._update_static("#agents", "No project selected.")
            self._update_static("#worktree", "No project selected.")
            self._update_static("#checks", "No project selected.")
            self._update_static("#attention", "Nothing needs you right now.")
            self._update_static("#recent", "No recent semantic events.")
            for name in ("alert", "ready", "warn", "clear"):
                attention.remove_class(name)
            attention.add_class("clear")
            return

        safe_label = _safe_tui_text(project.label)
        agents.border_title = f"Agents · {safe_label}"
        worktree.border_title = f"Worktree · {safe_label}"
        checks.border_title = f"Checks & sources · {safe_label}"
        self._update_static("#agents", _agents_text(project))
        self._update_static("#worktree", _worktree_text(project))
        self._update_static("#checks", _checks_text(project))
        self._update_static("#attention", _attention_text(project))
        self._update_static("#recent", _recent_text(project))
        for name in ("alert", "ready", "warn", "clear"):
            attention.remove_class(name)
        attention.add_class(project.attention[0].level if project.attention else "clear")

    def on_list_view_highlighted(self, event: ListView.Highlighted) -> None:
        if event.list_view.id != "projects" or event.list_view.index is None:
            return
        self._selected_project = event.list_view.index
        self._render_project_detail()

    def on_list_view_selected(self, event: ListView.Selected) -> None:
        if event.list_view.id != "projects":
            return
        self._selected_project = event.index
        self._render_project_detail()
        self._inspect_mode = True
        self.query_one("#main").add_class("inspect")

    def _render_byte(self) -> None:
        if not self.show_mascot:
            return
        self._update_static(
            "#byte",
            _byte_text(
                self.dashboard.byte,
                resting_frame=self._byte_frame,
                petting=self._petting,
            ),
        )

    def _advance_byte_frame(self) -> None:
        if self.reduced_motion or self._petting:
            return
        if self.dashboard.byte.mood is ByteMood.RESTING:
            self._byte_frame = (self._byte_frame + 1) % 2
            self._render_byte()

    def _end_pet(self) -> None:
        self._petting = False
        self._render_byte()

    def _render_overview(self) -> None:
        self._update_static(
            "#overview",
            _overview_text(
                self.dashboard,
                cache_error=self._cache_error,
                telegram_configured=self._telegram_configured,
            ),
        )

    def action_setup_telegram(self) -> None:
        if self._telegram_setup is None:
            return
        if self._telegram_configured:
            self.notify("Telegram is already configured.", title="Telegram")
            return

        try:
            with self.suspend():
                success = self._telegram_setup()
        except Exception as exc:
            self.notify(
                _safe_tui_text(str(exc)),
                title="Telegram setup failed",
                severity="error",
            )
            return

        if self._telegram_status_loader is not None:
            try:
                self._telegram_configured = self._telegram_status_loader()
            except Exception:
                self._telegram_configured = bool(success)
        elif success:
            self._telegram_configured = True

        self._render_overview()
        if self._telegram_configured:
            self.notify("Telegram configured.", title="Telegram")
        else:
            self.notify("Telegram setup was not completed.", title="Telegram")

    def action_add_project(self) -> None:
        if self._project_adder is None:
            return
        self.push_screen(ProjectPicker(), self._project_chosen)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "add-project":
            self.action_add_project()

    def _project_chosen(self, path: Path | None) -> None:
        if path is None or self._project_adder is None:
            return
        try:
            message = self._project_adder(path)
        except Exception as exc:
            self.notify(_safe_tui_text(str(exc)), title="Project not added", severity="error")
            return
        self.notify(_safe_tui_text(message), title="Project added")
        self._show_add_project_button = False
        for button in self.query("#add-project"):
            button.add_class("hidden")
        if self._snapshot_loader is not None:
            self.set_timer(1.0, self._refresh_from_cache)

    def action_pet_byte(self) -> None:
        if not self.show_mascot:
            return
        self._petting = True
        self._render_byte()
        self.set_timer(1.5, self._end_pet)

    def action_next_project(self) -> None:
        if not self.dashboard.projects:
            return
        self._selected_project = min(
            self._selected_project + 1,
            len(self.dashboard.projects) - 1,
        )
        self.query_one("#projects", ListView).index = self._selected_project
        self._render_project_detail()

    def action_previous_project(self) -> None:
        if not self.dashboard.projects:
            return
        self._selected_project = max(self._selected_project - 1, 0)
        self.query_one("#projects", ListView).index = self._selected_project
        self._render_project_detail()

    def action_inspect_project(self) -> None:
        if not self.dashboard.projects:
            return
        self._inspect_mode = True
        self.query_one("#main").add_class("inspect")

    def action_back(self) -> None:
        if not self._inspect_mode:
            return
        self._inspect_mode = False
        self.query_one("#main").remove_class("inspect")
        self.query_one("#projects", ListView).focus()

    def action_toggle_help(self) -> None:
        self.query_one("#help", Static).toggle_class("hidden")


def run_tui(
    snapshot: Snapshot | None,
    *,
    now: datetime | None = None,
    snapshot_loader: Callable[[], Snapshot | None] | None = None,
    refresh_interval_seconds: float = 2.0,
    cache_error: bool = False,
    require_tty: bool = True,
    reduced_motion: bool = False,
    show_mascot: bool = True,
    theme: str = "dark",
    project_adder: Callable[[Path], str] | None = None,
    show_add_project_button: bool = False,
    telegram_configured: bool | None = None,
    telegram_status_loader: Callable[[], bool] | None = None,
    telegram_setup: Callable[[], bool] | None = None,
) -> int:
    """Run the interactive shell; never collect or execute a project source."""
    if require_tty and (not sys.stdout.isatty() or os.environ.get("TERM", "").lower() == "dumb"):
        print(
            "Interactive TUI unavailable in this terminal. "
            "Use byte-bot status for plain output.",
            file=sys.stderr,
        )
        return 2

    ByteTui(
        snapshot,
        now=now,
        snapshot_loader=snapshot_loader,
        refresh_interval_seconds=refresh_interval_seconds,
        cache_error=cache_error,
        reduced_motion=reduced_motion,
        show_mascot=show_mascot,
        theme=theme,
        project_adder=project_adder,
        show_add_project_button=show_add_project_button,
        telegram_configured=telegram_configured,
        telegram_status_loader=telegram_status_loader,
        telegram_setup=telegram_setup,
    ).run()
    return 0
