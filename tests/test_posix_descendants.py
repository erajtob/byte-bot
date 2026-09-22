"""POSIX-only descendant containment tests (B06).

Windows descendant containment (Job Objects) is explicitly not implemented;
these tests skip clearly where POSIX process-group signalling is unsupported.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from byte_bot import projects
from byte_bot.projects import run_command

SKIP_POSIX_GROUP_TESTS = os.name != "posix" or not hasattr(os, "killpg") or not hasattr(
    os, "getpgid"
)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _wait_for_file(path: Path, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.is_file() and path.read_text(encoding="utf-8").strip():
            return True
        time.sleep(0.05)
    return False


def _wait_for_death(pid: int, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return True
        time.sleep(0.05)
    return not _pid_alive(pid)


@unittest.skipIf(SKIP_POSIX_GROUP_TESTS, "POSIX process-group containment unsupported")
class PosixDescendantTests(unittest.TestCase):
    def test_windows_containment_explicitly_not_implemented(self) -> None:
        self.assertFalse(projects.WINDOWS_DESCENDANT_CONTAINMENT_IMPLEMENTED)

    def test_executor_uses_new_session_on_posix(self) -> None:
        from unittest import mock

        captured: dict[str, object] = {}
        real_popen = subprocess.Popen

        def fake_popen(argv, **kwargs):  # type: ignore[no-untyped-def]
            captured.update(kwargs)
            return real_popen(argv, **kwargs)

        with mock.patch.object(projects.subprocess, "Popen", fake_popen):
            result = run_command((sys.executable, "-c", "print('ok')"), 10)
        self.assertTrue(result.ok)
        self.assertIs(captured.get("start_new_session"), True)
        self.assertIs(captured.get("shell"), False)

    def test_owned_pgid_never_returns_caller_group(self) -> None:
        proc = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(5)"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            pgid = projects._owned_pgid(proc)
            self.assertEqual(pgid, proc.pid)
            self.assertNotEqual(pgid, os.getpgrp())
        finally:
            projects._stop_child(proc, pgid)

    def test_timeout_kills_owned_child_and_descendant(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "grandchild.pid"
            code = (
                "import subprocess, sys, time\n"
                f"p = subprocess.Popen([sys.executable, '-c', "
                "'import time; time.sleep(30)'])\n"
                f"open({str(marker)!r}, 'w').write(str(p.pid))\n"
                "time.sleep(30)\n"
            )
            start = time.monotonic()
            result = run_command((sys.executable, "-c", code), 2)
            elapsed = time.monotonic() - start
            self.assertFalse(result.ok)
            self.assertIn("timed out", result.text.lower())
            self.assertLess(elapsed, 10)
            self.assertTrue(marker.is_file(), "child did not record descendant pid")
            grandchild = int(marker.read_text(encoding="utf-8").strip())
            self.assertTrue(
                _wait_for_death(grandchild, timeout=5.0),
                f"descendant {grandchild} survived timeout group kill",
            )

    def test_inherited_pipe_does_not_hang_timeout_cleanup(self) -> None:
        # Descendant inherits the executor-owned stdout/stderr pipes (no
        # redirect on the grandchild Popen) and holds them open. Cleanup must
        # still return promptly via group termination + parent pipe close.
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "grandchild.pid"
            code = (
                "import subprocess, sys, time\n"
                "p = subprocess.Popen([sys.executable, '-c', "
                "'import time; time.sleep(30)'])\n"
                f"open({str(marker)!r}, 'w').write(str(p.pid))\n"
                "sys.stdout.write('held\\n'); sys.stdout.flush()\n"
                "time.sleep(30)\n"
            )
            start = time.monotonic()
            result = run_command((sys.executable, "-c", code), 2)
            elapsed = time.monotonic() - start
            self.assertFalse(result.ok)
            self.assertIn("timed out", result.text.lower())
            self.assertLess(elapsed, 10)
            grandchild = int(marker.read_text(encoding="utf-8").strip())
            self.assertTrue(_wait_for_death(grandchild, timeout=5.0))

    def test_overflow_kills_owned_child_and_descendant(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "grandchild.pid"
            code = (
                "import subprocess, sys, time\n"
                "p = subprocess.Popen([sys.executable, '-c', "
                "'import time; time.sleep(30)'])\n"
                f"open({str(marker)!r}, 'w').write(str(p.pid))\n"
                "chunk = b'x' * 65536\n"
                "out = sys.stdout.buffer; err = sys.stderr.buffer\n"
                "for _ in range(8):\n"
                "    out.write(chunk); out.flush()\n"
                "    err.write(chunk); err.flush()\n"
                "time.sleep(20)\n"
            )
            start = time.monotonic()
            result = run_command((sys.executable, "-c", code), 10)
            elapsed = time.monotonic() - start
            self.assertFalse(result.ok)
            self.assertIn("exceed", result.text.lower())
            self.assertLess(elapsed, 10)
            self.assertTrue(_wait_for_file(marker))
            grandchild = int(marker.read_text(encoding="utf-8").strip())
            self.assertTrue(_wait_for_death(grandchild, timeout=5.0))

    def test_unrelated_sentinel_survives(self) -> None:
        sentinel = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(30)"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            self.assertTrue(_pid_alive(sentinel.pid))
            with tempfile.TemporaryDirectory() as tmp:
                marker = Path(tmp) / "grandchild.pid"
                code = (
                    "import subprocess, sys, time\n"
                    "p = subprocess.Popen([sys.executable, '-c', "
                    "'import time; time.sleep(30)'])\n"
                    f"open({str(marker)!r}, 'w').write(str(p.pid))\n"
                    "time.sleep(30)\n"
                )
                result = run_command((sys.executable, "-c", code), 2)
                self.assertFalse(result.ok)
                grandchild = int(marker.read_text(encoding="utf-8").strip())
                self.assertTrue(_wait_for_death(grandchild, timeout=5.0))
            self.assertTrue(
                _pid_alive(sentinel.pid), "unrelated sentinel was signalled"
            )
            self.assertIsNone(sentinel.poll())
        finally:
            sentinel.terminate()
            try:
                sentinel.wait(timeout=5)
            except subprocess.TimeoutExpired:
                sentinel.kill()
                sentinel.wait(timeout=5)

    def test_successful_child_with_quick_descendant_unchanged(self) -> None:
        code = (
            "import subprocess, sys\n"
            "p = subprocess.Popen([sys.executable, '-c', \"print('grand')\"])\n"
            "p.wait(timeout=10)\n"
            "print('child-ok')\n"
        )
        result = run_command((sys.executable, "-c", code), 10)
        self.assertTrue(result.ok)
        self.assertIn("child-ok", result.text)


if __name__ == "__main__":
    unittest.main()