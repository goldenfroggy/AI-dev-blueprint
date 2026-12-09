"""Unit and git integration tests for ai_guard.core.fingerprint."""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ai_guard.core.fingerprint import compute_range_fingerprint, compute_tree_fingerprint
from ai_guard.core.gitutil import (
    EMPTY_TREE_SHA,
    ZERO_SHA,
    hash_object_stdin_paths,
    ls_tree_blobs,
)


def _run_git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-c", "core.quotePath=false", *args],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return result.stdout


def _init_repo(root: Path) -> None:
    _run_git(root, "init")
    _run_git(root, "config", "user.name", "Test User")
    _run_git(root, "config", "user.email", "test@example.com")
    _run_git(root, "config", "commit.gpgsign", "false")


class FingerprintTests(unittest.TestCase):
    def test_no_head_uses_zero_sha_and_is_staging_stable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root)
            (root / "src").mkdir()
            (root / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")

            before = compute_tree_fingerprint(root)
            self.assertEqual(before.head, ZERO_SHA)
            self.assertEqual(before.paths, ("src/a.py",))

            _run_git(root, "add", "-A")
            after = compute_tree_fingerprint(root)
            self.assertEqual(after, before)

    def test_staging_stability_edits_untracked_deletions_and_ignores(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root)
            (root / ".gitignore").write_text(".verify/\n*.log\n", encoding="utf-8")
            (root / "src").mkdir()
            (root / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
            (root / "src" / "b.py").write_text("y = 2\n", encoding="utf-8")
            _run_git(root, "add", "-A")
            _run_git(root, "commit", "-m", "initial")

            head_sha = _run_git(root, "rev-parse", "HEAD").strip()
            clean1 = compute_tree_fingerprint(root)
            clean2 = compute_tree_fingerprint(root)
            self.assertEqual(clean1.head, head_sha)
            self.assertEqual(clean1.paths, ())
            self.assertEqual(clean1, clean2)

            # Ignored and .verify files do not affect fingerprint.
            (root / ".verify").mkdir()
            (root / ".verify" / "REPORT.md").write_text("stale\n", encoding="utf-8")
            (root / "debug.log").write_text("ignored\n", encoding="utf-8")
            self.assertEqual(compute_tree_fingerprint(root), clean1)

            # One-byte edit changes fingerprint and remains identical after git add -A.
            (root / "src" / "a.py").write_text("x = 2\n", encoding="utf-8")
            edited = compute_tree_fingerprint(root)
            self.assertNotEqual(edited.fingerprint, clean1.fingerprint)
            self.assertEqual(edited.paths, ("src/a.py",))

            # Untracked file changes fingerprint.
            (root / "src" / "c.py").write_text("z = 3\n", encoding="utf-8")
            with_untracked = compute_tree_fingerprint(root)
            self.assertNotEqual(with_untracked.fingerprint, edited.fingerprint)
            self.assertEqual(with_untracked.paths, ("src/a.py", "src/c.py"))

            # Deleted tracked file changes fingerprint.
            (root / "src" / "b.py").unlink()
            with_deleted = compute_tree_fingerprint(root)
            self.assertNotEqual(with_deleted.fingerprint, with_untracked.fingerprint)
            self.assertEqual(
                with_deleted.paths, ("src/a.py", "src/b.py", "src/c.py")
            )

            # Staging everything keeps the exact same fingerprint.
            _run_git(root, "add", "-A")
            after_add = compute_tree_fingerprint(root)
            self.assertEqual(after_add, with_deleted)

    def test_hashes_all_existing_files_in_one_process(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root)
            (root / "a.txt").write_text("a\n", encoding="utf-8")
            (root / "b.txt").write_text("b\n", encoding="utf-8")
            with mock.patch(
                "ai_guard.core.fingerprint.hash_object_stdin_paths",
                wraps=hash_object_stdin_paths,
            ) as spy:
                fp = compute_tree_fingerprint(root)
            self.assertEqual(spy.call_count, 1)
            self.assertEqual(fp.paths, ("a.txt", "b.txt"))

    def test_range_fingerprint_matches_tree_fingerprint_on_single_commit_and_supports_multi_commit(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root)
            (root / ".gitignore").write_text(".verify/\n", encoding="utf-8")
            (root / "src").mkdir()
            (root / "src" / "keep.py").write_text("k = 1\n", encoding="utf-8")
            (root / "src" / "drop.py").write_text("d = 1\n", encoding="utf-8")
            _run_git(root, "add", "-A")
            _run_git(root, "commit", "-m", "base")
            _run_git(root, "branch", "-M", "main")
            base_sha = _run_git(root, "rev-parse", "HEAD").strip()

            _run_git(root, "checkout", "-b", "ai/t1")
            (root / "src" / "keep.py").write_text("k = 2\n", encoding="utf-8")
            (root / "src" / "add.py").write_text("a = 1\n", encoding="utf-8")
            (root / "src" / "drop.py").unlink()
            (root / ".verify").mkdir()
            (root / ".verify" / "REPORT.md").write_text("report\n", encoding="utf-8")

            pre_commit = compute_tree_fingerprint(root)
            _run_git(root, "add", "-A")
            _run_git(root, "commit", "-m", "single commit")

            with mock.patch(
                "ai_guard.core.fingerprint.ls_tree_blobs",
                wraps=ls_tree_blobs,
            ) as spy_ls:
                single_range = compute_range_fingerprint(root, "main", "HEAD")

            self.assertEqual(spy_ls.call_count, 1)
            self.assertEqual(single_range.head, base_sha)
            self.assertEqual(single_range.fingerprint, pre_commit.fingerprint)
            self.assertEqual(single_range.paths, pre_commit.paths)

            # Advance main; merge-base remains base_sha.
            _run_git(root, "checkout", "main")
            (root / "OTHER.md").write_text("main moved\n", encoding="utf-8")
            _run_git(root, "add", "OTHER.md")
            _run_git(root, "commit", "-m", "main advance")

            # Add second commit on ai/t1 -> range fingerprint covers cumulative diff from base_sha.
            _run_git(root, "checkout", "ai/t1")
            (root / "src" / "second.py").write_text("s = 2\n", encoding="utf-8")
            _run_git(root, "add", "src/second.py")
            _run_git(root, "commit", "-m", "second commit")

            multi_range = compute_range_fingerprint(root, "main", "HEAD")
            self.assertEqual(multi_range.head, base_sha)
            self.assertNotEqual(multi_range.fingerprint, single_range.fingerprint)
            self.assertEqual(
                multi_range.paths,
                ("src/add.py", "src/drop.py", "src/keep.py", "src/second.py"),
            )

            # Empty-tree base works cleanly.
            empty_range = compute_range_fingerprint(root, EMPTY_TREE_SHA, "HEAD")
            self.assertEqual(empty_range.head, EMPTY_TREE_SHA)
            self.assertIn("src/second.py", empty_range.paths)


if __name__ == "__main__":
    unittest.main()
