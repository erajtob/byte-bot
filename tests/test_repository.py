from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from byte_bot.repository import observe_repository

SHA1 = "0123456789abcdef0123456789abcdef01234567"
SHA2 = "89abcdef0123456789abcdef0123456789abcdef"


class RepositoryObservationTests(unittest.TestCase):
    def test_reads_branch_and_loose_ref_without_running_git(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            git_dir = root / ".git"
            (git_dir / "refs/heads").mkdir(parents=True)
            (git_dir / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
            (git_dir / "refs/heads/main").write_text(f"{SHA1}\n", encoding="utf-8")

            result = observe_repository(str(root))

            self.assertIsNotNone(result)
            assert result is not None
            self.assertEqual(result.root, str(root.resolve()))
            self.assertEqual(result.worktree_path, str(root.resolve()))
            self.assertEqual(result.branch, "main")
            self.assertEqual(result.commit, SHA1)

    def test_reads_commit_from_bounded_packed_refs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            git_dir = root / ".git"
            git_dir.mkdir(parents=True)
            (git_dir / "HEAD").write_text(
                "ref: refs/heads/feature/demo\n",
                encoding="utf-8",
            )
            (git_dir / "packed-refs").write_text(
                f"# pack-refs\n{SHA1} refs/heads/main\n"
                f"{SHA2} refs/heads/feature/demo\n",
                encoding="utf-8",
            )

            result = observe_repository(str(root))

            self.assertIsNotNone(result)
            assert result is not None
            self.assertEqual(result.branch, "feature/demo")
            self.assertEqual(result.commit, SHA2)

    def test_linked_worktree_uses_gitdir_and_commondir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "worktree"
            root.mkdir()
            common = base / "repo.git"
            git_dir = common / "worktrees" / "worktree"
            (common / "refs/heads").mkdir(parents=True)
            git_dir.mkdir(parents=True)
            (root / ".git").write_text(
                f"gitdir: {git_dir}\n",
                encoding="utf-8",
            )
            (git_dir / "commondir").write_text("../..\n", encoding="utf-8")
            (git_dir / "HEAD").write_text(
                "ref: refs/heads/feature/worktree\n",
                encoding="utf-8",
            )
            (common / "refs/heads/feature").mkdir(parents=True)
            (common / "refs/heads/feature/worktree").write_text(
                f"{SHA1}\n",
                encoding="utf-8",
            )

            result = observe_repository(str(root))

            self.assertIsNotNone(result)
            assert result is not None
            self.assertEqual(result.branch, "feature/worktree")
            self.assertEqual(result.commit, SHA1)
            self.assertEqual(result.worktree_path, str(root.resolve()))

    def test_detached_head_keeps_commit_without_inventing_branch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            git_dir = root / ".git"
            git_dir.mkdir(parents=True)
            (git_dir / "HEAD").write_text(f"{SHA1}\n", encoding="utf-8")

            result = observe_repository(str(root))

            self.assertIsNotNone(result)
            assert result is not None
            self.assertIsNone(result.branch)
            self.assertEqual(result.commit, SHA1)

    def test_non_repository_and_relative_root_return_none(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(observe_repository(str(Path(tmp).resolve())))
        self.assertIsNone(observe_repository("relative/project"))

    def test_symlinked_git_metadata_is_not_followed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "repo"
            root.mkdir()
            target = base / "git-data"
            target.mkdir()
            (target / "HEAD").write_text(f"{SHA1}\n", encoding="utf-8")
            (root / ".git").symlink_to(target, target_is_directory=True)

            self.assertIsNone(observe_repository(str(root)))

    def test_oversized_head_fails_closed_but_retains_verified_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            git_dir = root / ".git"
            git_dir.mkdir(parents=True)
            (git_dir / "HEAD").write_text("x" * 5000, encoding="utf-8")

            result = observe_repository(str(root))

            self.assertIsNotNone(result)
            assert result is not None
            self.assertEqual(result.worktree_path, str(root.resolve()))
            self.assertIsNone(result.branch)
            self.assertIsNone(result.commit)


if __name__ == "__main__":
    unittest.main()
