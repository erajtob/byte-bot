from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from byte_bot.projects import (
    JOURNAL_MAX_READ_BYTES,
    JOURNAL_MAX_RECORD_BYTES,
    JOURNAL_MAX_RECORDS,
    JournalCursor,
    baseline_journal_cursor,
    read_journal,
    read_new_journal,
    tail_lines,
)


def _bump_mtime(path: Path, delta_ns: int = 2_000_000_000) -> None:
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns + delta_ns, stat.st_mtime_ns + delta_ns))


class JournalBoundsTests(unittest.TestCase):
    def test_large_newline_free_tail_is_bounded(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            journal = Path(tmp) / "events.log"
            journal.write_bytes(b"x" * (600 * 1024))
            lines = tail_lines(journal, 20)
            self.assertLessEqual(len(lines), 20)
            total = sum(len(line.encode("utf-8")) for line in lines)
            self.assertLessEqual(total, JOURNAL_MAX_READ_BYTES)
            for line in lines:
                self.assertLessEqual(len(line.encode("utf-8")), JOURNAL_MAX_RECORD_BYTES)

    def test_large_newline_free_incremental_is_bounded(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            journal = Path(tmp) / "events.log"
            journal.write_bytes(b"y" * (600 * 1024))
            pos, lines = read_new_journal(journal, 0)
            self.assertEqual(lines, [])
            self.assertGreater(pos, 0)
            self.assertLessEqual(pos, journal.stat().st_size)
            # New typed path must rebaseline rather than replay the backlog.
            result = read_journal(journal, JournalCursor(offset=0))
            self.assertTrue(result.reset)
            self.assertLessEqual(
                sum(len(line.encode("utf-8")) for line in result.lines),
                JOURNAL_MAX_READ_BYTES,
            )
            self.assertLessEqual(len(result.lines), JOURNAL_MAX_RECORDS)
            self.assertLessEqual(result.cursor.offset, journal.stat().st_size)

    def test_normal_append(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            journal = Path(tmp) / "events.log"
            journal.write_text("alpha\n", encoding="utf-8")
            cursor = baseline_journal_cursor(journal)
            self.assertEqual(cursor.offset, journal.stat().st_size)
            with journal.open("a", encoding="utf-8") as handle:
                handle.write("beta\ngamma\n")
            result = read_journal(journal, cursor)
            self.assertFalse(result.reset)
            self.assertIsNone(result.error)
            self.assertEqual(result.lines, ["beta", "gamma"])
            self.assertEqual(result.cursor.offset, journal.stat().st_size)
            # Legacy wrapper agrees on the same append.
            journal2 = Path(tmp) / "legacy.log"
            journal2.write_text("one\n", encoding="utf-8")
            pos = journal2.stat().st_size
            with journal2.open("a", encoding="utf-8") as handle:
                handle.write("two\n")
            new_pos, lines = read_new_journal(journal2, pos)
            self.assertEqual(lines, ["two"])
            self.assertGreater(new_pos, pos)

    def test_partial_line_carried_across_reads(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            journal = Path(tmp) / "events.log"
            journal.write_text("part", encoding="utf-8")
            pos, lines = read_new_journal(journal, 0)
            self.assertEqual(lines, [])
            self.assertEqual(pos, 0)
            with journal.open("a", encoding="utf-8") as handle:
                handle.write("ial\nnext\n")
            pos2, lines2 = read_new_journal(journal, pos)
            self.assertEqual(lines2, ["partial", "next"])
            self.assertEqual(pos2, journal.stat().st_size)
            # Typed cursor behaves the same.
            journal3 = Path(tmp) / "typed.log"
            journal3.write_text("part", encoding="utf-8")
            cursor = JournalCursor(offset=0)
            first = read_journal(journal3, cursor)
            self.assertEqual(first.lines, [])
            self.assertEqual(first.cursor.offset, 0)
            with journal3.open("a", encoding="utf-8") as handle:
                handle.write("ial\nnext\n")
            second = read_journal(journal3, first.cursor)
            self.assertEqual(second.lines, ["partial", "next"])

    def test_split_multibyte_utf8_across_reads(self) -> None:
        emoji = "\U0001F600".encode("utf-8")
        with tempfile.TemporaryDirectory() as tmp:
            journal = Path(tmp) / "events.log"
            journal.write_bytes(b"msg " + emoji[:2])
            pos, lines = read_new_journal(journal, 0)
            self.assertEqual(lines, [])
            self.assertEqual(pos, 0)
            with journal.open("ab") as handle:
                handle.write(emoji[2:] + b"\n")
            pos2, lines2 = read_new_journal(journal, pos)
            self.assertEqual(lines2, ["msg \U0001F600"])
            self.assertEqual(pos2, journal.stat().st_size)
            self.assertNotIn("\ufffd", lines2[0])

    def test_rotation_rename_rebaselines_without_replay(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            journal = Path(tmp) / "events.log"
            journal.write_text("old-one\nold-two\n", encoding="utf-8")
            cursor = baseline_journal_cursor(journal)
            rotated = Path(tmp) / "events.log.1"
            journal.rename(rotated)
            journal.write_text("new-one\n", encoding="utf-8")
            result = read_journal(journal, cursor)
            self.assertTrue(result.reset)
            self.assertEqual(result.lines, ["new-one"])
            self.assertEqual(result.cursor.offset, journal.stat().st_size)
            self.assertNotIn("old-one", result.lines)
            # Legacy offset beyond the new smaller file rebaselines to end.
            pos, lines = read_new_journal(journal, cursor.offset)
            self.assertEqual(lines, [])
            self.assertEqual(pos, journal.stat().st_size)

    def test_truncation_rebaselines_without_replay(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            journal = Path(tmp) / "events.log"
            journal.write_text("a\nb\nc\nd\ne\n", encoding="utf-8")
            cursor = baseline_journal_cursor(journal)
            with journal.open("w", encoding="utf-8") as handle:
                handle.write("fresh\n")
            result = read_journal(journal, cursor)
            self.assertTrue(result.reset)
            self.assertEqual(result.lines, ["fresh"])
            self.assertEqual(result.cursor.offset, journal.stat().st_size)

    def test_same_size_replacement_detected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            journal = Path(tmp) / "events.log"
            journal.write_text("AAAA\n", encoding="utf-8")
            cursor = baseline_journal_cursor(journal)
            self.assertEqual(cursor.offset, 5)
            journal.write_text("BBBB\n", encoding="utf-8")
            _bump_mtime(journal)
            self.assertEqual(journal.stat().st_size, cursor.size)
            result = read_journal(journal, cursor)
            self.assertTrue(result.reset)
            self.assertEqual(result.lines, ["BBBB"])
            self.assertEqual(result.cursor.offset, journal.stat().st_size)

    def test_record_count_and_byte_bounds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            journal = Path(tmp) / "events.log"
            with journal.open("w", encoding="utf-8") as handle:
                for index in range(2000):
                    handle.write(f"line-{index:04d}\n")
            pos, lines = read_new_journal(journal, 0)
            # One bounded batch keeps the newest records and reports the end.
            self.assertEqual(len(lines), JOURNAL_MAX_RECORDS)
            self.assertEqual(lines[0], "line-1500")
            self.assertEqual(lines[-1], "line-1999")
            total = sum(len(line.encode("utf-8")) for line in lines)
            self.assertLessEqual(total, JOURNAL_MAX_READ_BYTES + JOURNAL_MAX_RECORD_BYTES)
            self.assertEqual(pos, journal.stat().st_size)

    def test_long_line_record_bound(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            journal = Path(tmp) / "events.log"
            journal.write_text("z" * (JOURNAL_MAX_RECORD_BYTES + 100) + "\n", encoding="utf-8")
            pos, lines = read_new_journal(journal, 0)
            self.assertEqual(len(lines), 1)
            self.assertLessEqual(len(lines[0].encode("utf-8")), JOURNAL_MAX_RECORD_BYTES)
            self.assertEqual(pos, journal.stat().st_size)

    def test_error_fails_safe_without_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            journal = Path(tmp) / "events.log"
            journal.write_text("kept\n", encoding="utf-8")
            before = journal.read_bytes()
            with patch.object(Path, "open", side_effect=PermissionError("denied")):
                self.assertEqual(tail_lines(journal, 5), [])
                pos, lines = read_new_journal(journal, 0)
                self.assertEqual((pos, lines), (0, []))
                cursor = baseline_journal_cursor(journal)
                _ = cursor  # baseline also reads; failure path covered below
            # read_journal open failure returns typed error and same cursor.
            # Use an unread offset so the read path actually opens the file.
            cursor = JournalCursor(offset=0)
            with patch(
                "byte_bot.projects.os.open",
                side_effect=PermissionError("denied"),
            ):
                result = read_journal(journal, cursor)
                self.assertEqual(result.lines, [])
                self.assertIsNotNone(result.error)
                self.assertEqual(result.cursor, cursor)
            self.assertEqual(journal.read_bytes(), before)
            # Directory input fails safe.
            directory = Path(tmp)
            self.assertEqual(tail_lines(directory, 5), [])
            pos, lines = read_new_journal(directory, 0)
            self.assertEqual(lines, [])
            missing = Path(tmp) / "absent.log"
            result = read_journal(missing, JournalCursor(offset=0))
            self.assertEqual(result.lines, [])
            self.assertIsNotNone(result.error)

    def test_runtime_symlink_replacement_is_not_followed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            journal = root / "events.log"
            journal.write_text("safe\n", encoding="utf-8")
            cursor = baseline_journal_cursor(journal)
            original = root / "events.original"
            journal.rename(original)
            other = root / "other.log"
            other.write_text("PRIVATE OTHER FILE\n", encoding="utf-8")
            try:
                journal.symlink_to(other)
            except OSError as exc:
                self.skipTest(f"symlink unavailable: {exc}")

            result = read_journal(journal, cursor)

            self.assertEqual(result.lines, [])
            self.assertIsNotNone(result.error)
            self.assertEqual(result.cursor, cursor)
            self.assertEqual(baseline_journal_cursor(journal), JournalCursor())
            self.assertEqual(
                other.read_text(encoding="utf-8"),
                "PRIVATE OTHER FILE\n",
            )


    def test_cursor_roundtrip(self) -> None:
        cursor = JournalCursor(offset=3, dev=1, ino=2, size=10, mtime_ns=4, ctime_ns=5)
        restored = JournalCursor.from_dict(cursor.to_dict())
        self.assertEqual(restored, cursor)
        with self.assertRaises(ValueError):
            JournalCursor.from_dict({"offset": -1})


if __name__ == "__main__":
    unittest.main()