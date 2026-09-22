from __future__ import annotations

import inspect
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from byte_bot.config import ProjectConfig
from byte_bot.projects import (
    MAX_COMMAND_INPUT_BYTES,
    MAX_COMMAND_OUTPUT_BYTES,
    _child_env,
    blocker_lines,
    clean_text,
    read_new_journal,
    run_command,
    run_command_input,
    tail_lines,
)


class ProjectTests(unittest.TestCase):
    def test_command_uses_exact_argv(self) -> None:
        result = run_command((sys.executable, "-c", "print('hello')"), 2)
        self.assertTrue(result.ok)
        self.assertEqual(result.text, "hello")

    def test_command_failure_is_structured(self) -> None:
        result = run_command((sys.executable, "-c", "raise SystemExit(7)"), 2)
        self.assertFalse(result.ok)
        self.assertEqual(result.returncode, 7)

    def test_command_input_passes_data_on_stdin(self) -> None:
        result = run_command_input(
            (sys.executable, "-c", "import sys; print(sys.stdin.read().upper())"),
            2,
            "journal data",
        )
        self.assertTrue(result.ok)
        self.assertEqual(result.text, "JOURNAL DATA")

    def test_clean_text_strips_csi(self) -> None:
        self.assertEqual(clean_text("\x1b[31mred\x1b[0m"), "red")
        self.assertEqual(clean_text("\x9b31mred\x9b0m"), "red")

    def test_clean_text_strips_osc_title_and_clipboard(self) -> None:
        self.assertEqual(clean_text("before\x1b]0;owned\x07after"), "beforeafter")
        self.assertEqual(clean_text("a\x1b]52;c;payload\x1b\\b"), "ab")
        self.assertEqual(clean_text("a\x9d52;c;payload\x9cb"), "ab")

    def test_clean_text_strips_unsafe_controls_and_preserves_safe_text(self) -> None:
        raw = "snowman ☃\x00\x07\r\t café\nnext"
        self.assertEqual(clean_text(raw), "snowman ☃\t café\nnext")

    def test_clean_text_handles_malformed_escape_fragments_safely(self) -> None:
        self.assertEqual(clean_text("safe\x1b[31"), "safe")
        self.assertEqual(clean_text("left\x1b🙂right"), "left🙂right")
        self.assertEqual(clean_text("left\x1bcright"), "leftright")

    def test_clean_text_strips_string_controls_without_raw_fallback(self) -> None:
        self.assertEqual(clean_text("before\x1bPprivate data\x1b\\after"), "beforeafter")
        self.assertEqual(clean_text("before\x1b]unterminated private data"), "before")

    def test_tail_and_blocker_markers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            journal = Path(tmp) / "events.log"
            journal.write_text("one\ntwo blocked\nthree\nowner.decision four\n", encoding="utf-8")
            self.assertEqual(tail_lines(journal, 2), ["three", "owner.decision four"])
            project = ProjectConfig("p", "Project", journal=journal)
            self.assertEqual(blocker_lines(project), ["two blocked", "owner.decision four"])

    def test_read_new_journal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            journal = Path(tmp) / "events.log"
            journal.write_text("first\n", encoding="utf-8")
            position = journal.stat().st_size
            with journal.open("a", encoding="utf-8") as handle:
                handle.write("second\n")
            new_position, lines = read_new_journal(journal, position)
            self.assertGreater(new_position, position)
            self.assertEqual(lines, ["second"])


class BoundedCommandTests(unittest.TestCase):
    def test_ordinary_stdin_receives_eof(self) -> None:
        argv = (
            sys.executable,
            "-c",
            "import sys; data = sys.stdin.read(); print('EOF' if data == '' else 'HAS')",
        )
        result = run_command(argv, 10)
        self.assertTrue(result.ok)
        self.assertEqual(result.text, "EOF")

    def test_empty_formatter_input_gives_child_eof(self) -> None:
        argv = (
            sys.executable,
            "-c",
            "import sys; data = sys.stdin.read(); print('EOF' if data == '' else 'HAS')",
        )
        result = run_command_input(argv, 10, "")
        self.assertTrue(result.ok)
        self.assertEqual(result.text, "EOF")

    def test_metacharacters_stay_literal_argv(self) -> None:
        literal = "a;$(rm -rf /)`x` | cat & <> * ? ! 'q' \"dq\" \\ done"
        argv = (sys.executable, "-c", "import sys; print(sys.argv[1])", literal)
        result = run_command(argv, 10)
        self.assertTrue(result.ok)
        self.assertEqual(result.text, literal)

    def test_signatures_expose_no_shell_cwd_or_env_knobs(self) -> None:
        self.assertEqual(list(inspect.signature(run_command).parameters), ["argv", "timeout"])
        self.assertEqual(
            list(inspect.signature(run_command_input).parameters),
            ["argv", "timeout", "input_text"],
        )

    def test_popen_uses_exact_argv_shell_false_devnull_minimal_env(self) -> None:
        argv = ("prog", "a;evil $(x)", "plain")
        with (
            mock.patch.dict(
                os.environ,
                {"TELEGRAM_BOT_TOKEN": "s3cr3t", "BYTE_BOT_X": "y"},
                clear=False,
            ),
            mock.patch(
                "byte_bot.projects.subprocess.Popen", side_effect=FileNotFoundError
            ) as fake,
        ):
            result = run_command(argv, 5)
        self.assertFalse(result.ok)
        self.assertIn("not found", result.text.lower())
        _, kwargs = fake.call_args
        self.assertEqual(list(fake.call_args[0][0]), list(argv))
        self.assertIs(kwargs["shell"], False)
        self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
        self.assertIsNone(kwargs["cwd"])
        env = kwargs["env"]
        self.assertNotIn("TELEGRAM_BOT_TOKEN", env)
        self.assertNotIn("BYTE_BOT_X", env)
        self.assertIn("PATH", env)

    def test_child_env_allowlist_excludes_secrets(self) -> None:
        marker = "zz-secret-marker-9f8e7d"
        with mock.patch.dict(
            os.environ,
            {"BYTE_BOT_TEST_SECRET_XYZ": marker, "TELEGRAM_BOT_TOKEN": marker},
            clear=False,
        ):
            allowed = _child_env()
            self.assertNotIn("BYTE_BOT_TEST_SECRET_XYZ", allowed)
            self.assertNotIn("TELEGRAM_BOT_TOKEN", allowed)
            self.assertIn("PATH", allowed)
            argv = (
                sys.executable,
                "-c",
                "import json, os; print(json.dumps(dict(os.environ)))",
            )
            result = run_command(argv, 10)
        self.assertTrue(result.ok)
        self.assertNotIn(marker, result.text)
        self.assertIn("PATH", result.text)

    def test_combined_cap_enforced_while_process_alive(self) -> None:
        code = """import sys
import time
chunk = b"x" * 65536
out = sys.stdout.buffer
err = sys.stderr.buffer
for _ in range(8):
    out.write(chunk)
    out.flush()
    err.write(chunk)
    err.flush()
time.sleep(20)
"""
        start = time.monotonic()
        result = run_command((sys.executable, "-c", code), 10)
        elapsed = time.monotonic() - start
        self.assertFalse(result.ok)
        self.assertIsNone(result.returncode)
        self.assertIn("exceed", result.text.lower())
        self.assertIn("256 KiB", result.text)
        self.assertLess(elapsed, 10)

    def test_combined_cap_counts_both_streams(self) -> None:
        per_stream = MAX_COMMAND_OUTPUT_BYTES // 2 + 1024
        code = (
            f"import sys; sys.stdout.buffer.write(b'o' * {per_stream}); "
            f"sys.stdout.buffer.flush(); "
            f"sys.stderr.buffer.write(b'e' * {per_stream}); "
            f"sys.stderr.buffer.flush()"
        )
        result = run_command((sys.executable, "-c", code), 10)
        self.assertFalse(result.ok)
        self.assertIsNone(result.returncode)
        self.assertIn("exceed", result.text.lower())

    def test_single_stream_overflow(self) -> None:
        code = "import sys; sys.stdout.buffer.write(b'y' * 524288)"
        result = run_command((sys.executable, "-c", code), 10)
        self.assertFalse(result.ok)
        self.assertIsNone(result.returncode)
        self.assertIn("256 KiB", result.text)

    def test_missing_executable_is_structured(self) -> None:
        result = run_command(("byte_bot-definitely-missing-binary-xyz",), 5)
        self.assertFalse(result.ok)
        self.assertIsNone(result.returncode)
        self.assertIn("not found", result.text.lower())

    def test_timeout_is_structured(self) -> None:
        argv = (sys.executable, "-c", "import time; time.sleep(30)")
        start = time.monotonic()
        result = run_command(argv, 1)
        elapsed = time.monotonic() - start
        self.assertFalse(result.ok)
        self.assertIsNone(result.returncode)
        self.assertIn("timed out", result.text.lower())
        self.assertLess(elapsed, 10)

    def test_nonzero_exit_reports_sanitized_detail(self) -> None:
        argv = (
            sys.executable,
            "-c",
            "import sys; sys.stderr.write('boom\\x1b[31m\\n'); raise SystemExit(7)",
        )
        result = run_command(argv, 10)
        self.assertFalse(result.ok)
        self.assertEqual(result.returncode, 7)
        self.assertIn("exit 7", result.text)
        self.assertIn("boom", result.text)
        self.assertNotIn("\x1b", result.text)

    def test_formatter_stdin_is_bounded(self) -> None:
        big = "A" * (MAX_COMMAND_INPUT_BYTES + 50000)
        argv = (sys.executable, "-c", "import sys; print(len(sys.stdin.read()))")
        result = run_command_input(argv, 15, big)
        self.assertTrue(result.ok)
        self.assertEqual(result.text, str(MAX_COMMAND_INPUT_BYTES))