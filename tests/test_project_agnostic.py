from __future__ import annotations

import re
import sys
import tempfile
import unittest
from pathlib import Path

from byte_bot.app import render_blockers, render_status
from byte_bot.config import Config, ProjectConfig


class ProjectAgnosticCompatibilityTests(unittest.TestCase):
    def test_generic_command_status_needs_no_workload_adapter(self) -> None:
        project = ProjectConfig(
            "demo",
            "Demo",
            status_command=(sys.executable, "-c", "print('READY is source text, not a verdict')"),
        )
        text = render_status(Config(projects=(project,)), clip_output=False)
        self.assertIn("Demo", text)
        self.assertIn("READY is source text, not a verdict", text)
        self.assertNotIn("Verification passed", text)

    def test_generic_journal_blockers_need_no_workload_adapter(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            journal = Path(tmp) / "events.log"
            journal.write_text("ok\nworker blocked on human input\n", encoding="utf-8")
            project = ProjectConfig("demo", "Demo", journal=journal)
            text = render_blockers(Config(projects=(project,)))
            self.assertIn("worker blocked on human input", text)

    def test_legacy_workload_name_is_absent_from_repository_content(self) -> None:
        root = Path(__file__).resolve().parents[1]
        forbidden = re.compile("tiny" + r"[\s_-]*" + "sre", re.IGNORECASE)
        ignored_dirs = {".git", ".venv", "__pycache__", ".pytest_cache", "dist"}
        matches: list[str] = []
        for path in root.rglob("*"):
            if not path.is_file() or any(part in ignored_dirs for part in path.parts):
                continue
            try:
                content = path.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            if forbidden.search(content):
                matches.append(str(path.relative_to(root)))
        self.assertEqual(matches, [], f"legacy workload name found in: {matches}")


if __name__ == "__main__":
    unittest.main()