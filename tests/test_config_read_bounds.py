"""Config byte limits also apply when a file grows after its metadata check."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from byte_bot.config import _read_config_object


class ConfigReadBoundsTests(unittest.TestCase):
    def test_growth_after_fstat_is_bounded_before_json_parse(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text("{}")
            actual_fstat = os.fstat

            def grow_after_stat(fd: int) -> os.stat_result:
                metadata = actual_fstat(fd)
                with path.open("ab") as writer:
                    writer.write(b" " * 100)
                return metadata

            with (
                patch("byte_bot.config.CONFIG_MAX_BYTES", 32),
                patch("byte_bot.config.os.fstat", side_effect=grow_after_stat),
                patch("byte_bot.config.json.loads") as parse,
            ):
                with self.assertRaisesRegex(ValueError, "byte limit"):
                    _read_config_object(path)
                parse.assert_not_called()

    def test_short_reads_are_combined(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text('{"projects":[]}')
            actual_read = os.read

            def short_read(fd: int, count: int) -> bytes:
                return actual_read(fd, min(count, 2))

            with patch("byte_bot.config.os.read", side_effect=short_read):
                self.assertEqual(_read_config_object(path), {"projects": []})
