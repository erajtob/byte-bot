"""Observed paths must never block the runner waiting for a FIFO writer."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

CHILD = """
import os
import sys
from pathlib import Path
from unittest.mock import patch
from byte_bot.adapters.codex_exec_jsonl import _read_capture, _CodexFailure
from byte_bot.projects import _open_journal_readonly
from byte_bot.config import _read_config_object
from byte_bot.structured_source import _read_snapshot_bytes, _SnapshotInvalid

path = Path(sys.argv[2])
reader = sys.argv[1]
try:
    if reader == "codex":
        _read_capture(path)
    elif reader == "journal":
        _open_journal_readonly(path)
    elif reader == "config":
        _read_config_object(path)
    else:
        # Model a regular file replaced by a FIFO immediately after lstat.
        metadata = Path(sys.argv[3]).stat()
        with patch.object(Path, "lstat", return_value=metadata):
            if reader == "config-race":
                _read_config_object(path)
            else:
                _read_snapshot_bytes(path)
except (_CodexFailure, _SnapshotInvalid, OSError, ValueError):
    sys.exit(0)
raise AssertionError("FIFO was not rejected")
"""


@unittest.skipUnless(os.name == "posix" and hasattr(os, "mkfifo"), "POSIX FIFO test")
class ObservedFileFifoTests(unittest.TestCase):
    def test_fifo_and_replacement_race_reject_without_waiting_for_writer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fifo = Path(tmp) / "source"
            regular = Path(tmp) / "regular"
            regular.write_text("{}")
            os.mkfifo(fifo)
            for reader in ("codex", "journal", "snapshot-race", "config", "config-race"):
                with self.subTest(reader=reader):
                    # A regression is killed by subprocess.run, never hangs CI.
                    result = subprocess.run(
                        [sys.executable, "-c", CHILD, reader, str(fifo), str(regular)],
                        capture_output=True,
                        text=True,
                        timeout=5,
                        check=False,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
