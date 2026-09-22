from __future__ import annotations

import io
import multiprocessing
import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from byte_bot.storage import (
    LOCK_FILENAME,
    STATE_MAX_BYTES,
    StateCorruptError,
    StateLockedError,
    StateTooLargeError,
    UnsafePathError,
    acquire_state_lock,
    ensure_private_dir,
    load_json,
    read_private_token,
    state_lock_path,
    write_private_json,
    write_private_text,
)


class StorageTests(unittest.TestCase):
    def test_private_writes_are_mode_600(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "token"
            write_private_text(path, "secret\n")
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(read_private_token(path), "secret")

    def test_token_rejects_group_readable_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "token"
            path.write_text("secret\n", encoding="utf-8")
            os.chmod(path, 0o640)
            with self.assertRaises(PermissionError):
                read_private_token(path)

    def test_json_write_round_trip_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            write_private_json(path, {"hello": "world"})
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)


def _holder_target(state_file: str, ready: object, done: object) -> None:
    from byte_bot.storage import acquire_state_lock as _acquire

    lock = _acquire(Path(state_file))
    try:
        ready.set()  # type: ignore[attr-defined]
        done.wait(timeout=15)  # type: ignore[attr-defined]
    finally:
        lock.release()


class WriterLockTests(unittest.TestCase):
    def test_lock_path_lives_in_state_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.json"
            self.assertEqual(state_lock_path(state_file), Path(tmp) / LOCK_FILENAME)
            self.assertEqual(state_lock_path(state_file).name, LOCK_FILENAME)

    def test_acquire_releases_on_exit_and_reacquires(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.json"
            with acquire_state_lock(state_file), self.assertRaises(StateLockedError):
                acquire_state_lock(state_file)
            # Released via context manager: reacquire works.
            with acquire_state_lock(state_file):
                pass

    def test_two_process_contention(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.json"
            ctx = multiprocessing.get_context("fork")
            ready = ctx.Event()
            done = ctx.Event()
            proc = ctx.Process(target=_holder_target, args=(str(state_file), ready, done))
            proc.start()
            try:
                self.assertTrue(ready.wait(timeout=15), "child never acquired lock")
                with self.assertRaises(StateLockedError) as raised:
                    acquire_state_lock(state_file)
                self.assertIn("stop the runner", str(raised.exception).lower())
            finally:
                done.set()
                proc.join(timeout=15)
                if proc.is_alive():
                    proc.terminate()
                    proc.join(timeout=5)
            self.assertEqual(proc.exitcode, 0)
            # After the holder exits, the directory is writable again.
            with acquire_state_lock(state_file):
                pass

    def test_crash_then_reacquire(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.json"
            script = (
                "import time, sys; from pathlib import Path; "
                "from byte_bot.storage import acquire_state_lock; "
                "lock = acquire_state_lock(Path(sys.argv[1])); "
                "time.sleep(30)"
            )
            proc = subprocess.Popen(
                [sys.executable, "-c", script, str(state_file)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                deadline = time.monotonic() + 10
                held = False
                while time.monotonic() < deadline:
                    time.sleep(0.1)
                    try:
                        with acquire_state_lock(state_file):
                            continue
                    except StateLockedError:
                        held = True
                        break
                self.assertTrue(held, "child never owned the lock")
                proc.kill()
                proc.wait(timeout=10)
                time.sleep(0.2)
                # OS lock semantics release the dead holder: no stale PID cleanup.
                with acquire_state_lock(state_file):
                    pass
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=10)

    def test_lock_only_touches_owned_state_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state_file = root / "state" / "state.json"
            journal = root / "agent-events.log"
            journal.write_text("untrusted agent line\n", encoding="utf-8")
            before = journal.read_bytes()
            journal_stat = journal.stat()
            with acquire_state_lock(state_file):
                lock = state_lock_path(state_file)
                self.assertEqual(lock.parent, state_file.parent)
                self.assertTrue(lock.is_file())
                self.assertEqual(journal.read_bytes(), before)
                self.assertEqual(journal.stat().st_mtime_ns, journal_stat.st_mtime_ns)
            # No lock file was created next to the monitored journal.
            self.assertFalse((journal.parent / LOCK_FILENAME).exists())

    def test_windows_gap_is_honest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.json"
            with patch("os.name", "nt"), self.assertRaises(RuntimeError) as raised:
                acquire_state_lock(state_file)
            self.assertIn("windows", str(raised.exception).lower())


class PrivatePathValidationTests(unittest.TestCase):
    def test_symlink_state_file_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            real = root / "real.json"
            write_private_json(real, {"a": 1})
            link = root / "state.json"
            os.symlink(real, link)
            with self.assertRaises(UnsafePathError):
                load_json(link, {})
            with self.assertRaises(UnsafePathError):
                write_private_json(link, {"a": 2})
            with self.assertRaises(UnsafePathError):
                read_private_token(link)
            self.assertEqual(load_json(real), {"a": 1})

    def test_symlink_ancestor_dir_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            real_root = root / "real-root"
            real_root.mkdir(mode=0o700)
            alias = root / "alias"
            os.symlink(real_root, alias)
            state_file = alias / "nested" / "state.json"
            with self.assertRaises(UnsafePathError):
                write_private_text(state_file, "x")
            self.assertFalse((real_root / "nested").exists())

    def test_symlink_parent_dir_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            real_dir = root / "real-state"
            real_dir.mkdir()
            linked_dir = root / "linked-state"
            os.symlink(real_dir, linked_dir)
            state_file = linked_dir / "state.json"
            with self.assertRaises(UnsafePathError):
                write_private_text(state_file, "x")
            with self.assertRaises(UnsafePathError):
                ensure_private_dir(linked_dir)
            with self.assertRaises(UnsafePathError):
                acquire_state_lock(state_file)

    def test_symlink_lock_file_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "state.json"
            target = Path(tmp) / "elsewhere.lock"
            target.write_text("x", encoding="utf-8")
            os.chmod(target, 0o600)
            link = Path(tmp) / LOCK_FILENAME
            os.symlink(target, link)
            with self.assertRaises(UnsafePathError):
                acquire_state_lock(state_file)

    def test_nonregular_state_file_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state.json"
            state_dir.mkdir()
            with self.assertRaises((UnsafePathError, PermissionError, ValueError)):
                load_json(state_dir, {})

    def test_group_readable_state_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            write_private_json(path, {"a": 1})
            os.chmod(path, 0o640)
            with self.assertRaises(PermissionError):
                load_json(path, {})
            with self.assertRaises(PermissionError):
                write_private_json(path, {"a": 2})
            # Failed mutation left the original bytes intact.
            self.assertIn('"a"', path.read_text(encoding="utf-8"))

    def test_world_readable_dir_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_file = Path(tmp) / "sub" / "state.json"
            write_private_json(state_file, {"a": 1})
            os.chmod(state_file.parent, 0o755)
            with self.assertRaises(PermissionError):
                ensure_private_dir(state_file.parent)
            with self.assertRaises(PermissionError):
                write_private_text(state_file, "replacement")

    def test_wrong_ownership_rejected_with_patched_stat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            write_private_json(path, {"a": 1})
            real_uid = path.stat().st_uid
            fake_uid = real_uid + 1 if real_uid < 60000 else real_uid - 1
            with patch("os.geteuid", return_value=fake_uid):
                with self.assertRaises(PermissionError):
                    load_json(path, {})
                with self.assertRaises(PermissionError):
                    ensure_private_dir(path.parent)
            # Real owner still passes.
            self.assertEqual(load_json(path), {"a": 1})

    def test_fifo_state_rejected(self) -> None:
        fifo = None
        with tempfile.TemporaryDirectory() as tmp:
            fifo = Path(tmp) / "state.json"
            try:
                os.mkfifo(fifo)
            except (AttributeError, OSError, NotImplementedError):
                self.skipTest("fifo not available")
            with self.assertRaises((UnsafePathError, PermissionError, ValueError)):
                load_json(fifo, {})


class CorruptOversizeTests(unittest.TestCase):
    def _write_raw_private(self, path: Path, data: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        path.write_bytes(data)
        os.chmod(path, 0o600)

    def test_corrupt_json_preserved_for_explicit_repair(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            self._write_raw_private(path, b"{not valid json!!!")
            before = path.read_bytes()
            with self.assertRaises(StateCorruptError):
                load_json(path, {})
            with self.assertRaises(ValueError):
                load_json(path, {})
            self.assertEqual(path.read_bytes(), before)

    def test_non_object_json_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            self._write_raw_private(path, b"[1, 2, 3]\n")
            before = path.read_bytes()
            with self.assertRaises(StateCorruptError):
                load_json(path, {})
            self.assertEqual(path.read_bytes(), before)

    def test_oversize_state_rejected_boundedly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            payload = b'{"k": "' + b"x" * 3000 + b'"}\n'
            self.assertGreater(len(payload), 1024)
            self._write_raw_private(path, payload)
            before = path.read_bytes()
            with self.assertRaises(StateTooLargeError):
                load_json(path, {}, max_bytes=1024)
            with self.assertRaises(ValueError):
                load_json(path, {}, max_bytes=1024)
            self.assertEqual(path.read_bytes(), before)

    def test_default_state_ceiling_is_five_mib(self) -> None:
        self.assertEqual(STATE_MAX_BYTES, 5 * 1024 * 1024)

    def test_token_oversize_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "telegram.token"
            self._write_raw_private(path, b"x" * 5000)
            with self.assertRaises(StateTooLargeError):
                read_private_token(path, max_bytes=1024)


class AtomicWriteTests(unittest.TestCase):
    def test_replace_failure_leaves_original_intact(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            write_private_json(path, {"version": 1})
            before = path.read_bytes()
            with (
                patch("os.replace", side_effect=OSError("disk full")),
                self.assertRaises(OSError),
            ):
                write_private_json(path, {"version": 2})
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(load_json(path), {"version": 1})
            leftovers = [p.name for p in Path(tmp).iterdir() if p.name.startswith(".state")]
            self.assertEqual(leftovers, [])

    def test_fsync_failure_leaves_original_intact(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "token"
            write_private_text(path, "original\n")
            before = path.read_bytes()
            with (
                patch("os.fsync", side_effect=OSError("io error")),
                self.assertRaises(OSError),
            ):
                write_private_text(path, "replacement\n")
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(read_private_token(path), "original")

    def test_write_failure_cleans_temp_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            write_private_json(path, {"kept": True})
            before = path.read_bytes()
            real_replace = os.replace

            def _fail_once(src: str, dst: str) -> None:
                raise OSError("simulated crash before commit")

            with (
                patch("os.replace", side_effect=_fail_once),
                self.assertRaises(OSError),
            ):
                write_private_text(path, "new\n")
            self.assertEqual(path.read_bytes(), before)
            self.assertTrue(real_replace is not None)
            names = sorted(p.name for p in Path(tmp).iterdir())
            self.assertEqual(names, ["state.json"])


class SetupRunLockTests(unittest.TestCase):
    def _patch_state_env(self, tmp: str) -> tuple[Path, Path, Path]:
        import byte_bot.cli as cli

        cfg = Path(tmp) / "config.json"
        token_file = Path(tmp) / "telegram.token"
        state_file = Path(tmp) / "state.json"
        cfg.write_text('{"schema": 1, "projects": []}', encoding="utf-8")
        patches = [
            patch.object(cli, "bootstrap_config", return_value=cfg),
            patch.object(cli, "token_path", return_value=token_file),
            patch.object(cli, "state_path", return_value=state_file),
        ]
        for entered in patches:
            entered.start()
            self.addCleanup(entered.stop)
        return cfg, token_file, state_file

    def test_setup_refused_while_runner_holds_lock(self) -> None:
        import byte_bot.cli as cli

        with tempfile.TemporaryDirectory() as tmp:
            _, token_file, state_file = self._patch_state_env(tmp)
            write_private_json(state_file, {"schema": 1})
            holder = acquire_state_lock(state_file)
            try:
                with (
                    patch.object(
                        cli.TelegramClient, "get_me", side_effect=AssertionError("network used")
                    ),
                    patch("byte_bot.cli.getpass.getpass", return_value="TOKEN"),
                    redirect_stdout(io.StringIO()),
                    redirect_stderr(io.StringIO()) as err,
                ):
                    rc = cli._setup(False)
                self.assertEqual(rc, 1)
                self.assertIn("stop the runner", err.getvalue().lower())
                self.assertFalse(token_file.exists())
            finally:
                holder.release()

    def test_setup_succeeds_then_lock_released(self) -> None:
        import byte_bot.cli as cli

        class _Me:
            def get_me(self) -> dict:
                return {"id": 111, "username": "bot"}

        with tempfile.TemporaryDirectory() as tmp:
            _, token_file, state_file = self._patch_state_env(tmp)
            with (
                patch.object(cli, "TelegramClient", return_value=_Me()),
                patch("byte_bot.cli.getpass.getpass", return_value="TOKEN-1"),
                redirect_stdout(io.StringIO()),
                redirect_stderr(io.StringIO()),
            ):
                self.assertEqual(cli._setup(False), 0)
            self.assertEqual(token_file.read_text(encoding="utf-8").strip(), "TOKEN-1")
            # Normal exit released the writer lock.
            with acquire_state_lock(state_file):
                pass

    def test_run_refused_while_setup_holds_lock(self) -> None:
        import byte_bot.cli as cli

        with tempfile.TemporaryDirectory() as tmp:
            _, _, state_file = self._patch_state_env(tmp)
            holder = acquire_state_lock(state_file)
            try:
                constructed: list[bool] = []

                class _App:
                    def __init__(self, *args: object, **kwargs: object) -> None:
                        constructed.append(True)

                with (
                    patch.object(cli, "ByteApp", _App),
                    redirect_stdout(io.StringIO()),
                    redirect_stderr(io.StringIO()) as err,
                ):
                    rc = cli._run()
                self.assertEqual(rc, 1)
                self.assertEqual(constructed, [])
                self.assertIn("stop the runner", err.getvalue().lower())
            finally:
                holder.release()


if __name__ == "__main__":
    unittest.main()