"""Unit and integration tests for ai_guard.core.task."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import stat
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from ai_guard import cli
from ai_guard.core.fingerprint import compute_tree_fingerprint
from ai_guard.core.lock import is_file_writable, unlock_repo
from ai_guard.core.policy import Policy, load_policy
from ai_guard.core.review import review_bundle_path, review_path
from ai_guard.core.spec_gate import SpecError
from ai_guard.core.state import TaskState, load_state, save_state, state_path
from ai_guard.core.task import (
    task_done,
    task_resume,
    task_review,
    task_start,
    task_status,
)
from ai_guard.core.verify import report_path, write_report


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
    _run_git(root, "config", "core.hooksPath", ".githooks")


def _write_blueprint(root: Path) -> Policy:
    data = {
        "schema_version": 1,
        "engine": ">=0.1,<0.2",
        "engine_source": "git+https://github.com/OWNER/ai-dev-blueprint",
        "stacks": ["python"],
        "harnesses": [],
        "protected_files": [".blueprint.json", "pyproject.toml"],
    }
    (root / ".blueprint.json").write_text(json.dumps(data), encoding="utf-8")
    return load_policy(root)


def _make_tree_writable(root: Path) -> None:
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            path = Path(dirpath) / name
            try:
                os.chmod(path, stat.S_IREAD | stat.S_IWRITE | 0o644)
            except OSError:
                pass


def _write_spec(root: Path, *, status: str = "APPROVED", name: str = "feat.md") -> Path:
    (root / "docs" / "specs").mkdir(parents=True, exist_ok=True)
    spec = root / "docs" / "specs" / name
    spec.write_text(
        f"---\nstatus: {status}\ntier: 2\ntouch:\n  - src/a.py\n  - +tests/test_a.py\n---\n# Feat\n",
        encoding="utf-8",
    )
    return spec


class TaskStartPreconditionsTests(unittest.TestCase):
    def test_start_rejects_no_head_dirty_tree_draft_and_active_task(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            try:
                _init_repo(root)
                policy = _write_blueprint(root)
                spec = _write_spec(root, status="DRAFT")

                # 1) No HEAD commit
                no_head = task_start(root, policy, micro=True)
                self.assertFalse(no_head.passed)
                self.assertIn("initial commit required", no_head.message)

                (root / "pyproject.toml").write_text("name='demo'\n", encoding="utf-8")
                (root / "src").mkdir()
                (root / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
                _run_git(root, "add", "-A")
                _run_git(root, "commit", "-m", "initial")

                # 2) Dirty working tree (untracked non-ignored file) -> blocked
                (root / "scratch.txt").write_text("dirty\n", encoding="utf-8")
                dirty = task_start(root, policy, micro=True)
                self.assertFalse(dirty.passed)
                self.assertIn("commit or stash first", dirty.message)
                (root / "scratch.txt").unlink()

                # .verify/** is ignored by dirty check
                (root / ".verify").mkdir()
                (root / ".verify" / "note.txt").write_text("ok\n", encoding="utf-8")

                # 3) DRAFT spec rejected
                draft = task_start(root, policy, spec_path="docs/specs/feat.md")
                self.assertFalse(draft.passed)
                self.assertIn("DRAFT", draft.message)

                # 4) Invalid spec raises SpecError (CLI maps to exit 3)
                bad_spec = root / "docs" / "specs" / "bad.md"
                bad_spec.write_text("not frontmatter", encoding="utf-8")
                _run_git(root, "add", "docs/specs/bad.md")
                _run_git(root, "commit", "-m", "add invalid spec")
                with self.assertRaises(SpecError):
                    task_start(root, policy, spec_path="docs/specs/bad.md")
                _run_git(root, "rm", "docs/specs/bad.md")
                _run_git(root, "commit", "-m", "remove invalid spec")

                # 5) Valid APPROVED spec starts execute phase and locks protected files
                spec.write_text(
                    spec.read_text(encoding="utf-8").replace("DRAFT", "APPROVED"),
                    encoding="utf-8",
                )
                _run_git(root, "add", "docs/specs/feat.md")
                _run_git(root, "commit", "-m", "approve spec")

                fixed_now = datetime(2026, 11, 29, 22, 0, tzinfo=timezone.utc)
                started = task_start(
                    root,
                    policy,
                    spec_path="docs/specs/feat.md",
                    executor="anthropic/claude-x",
                    now=fixed_now,
                )
                self.assertTrue(started.passed)
                assert started.state is not None
                self.assertEqual(started.state.phase, "execute")
                self.assertEqual(started.state.tier, 2)
                self.assertEqual(started.state.task_id, "20261129-2200-feat")
                self.assertEqual(
                    started.state.spec_sha256,
                    hashlib.sha256(spec.read_bytes()).hexdigest(),
                )
                self.assertEqual(started.state.executor, "anthropic/claude-x")
                self.assertFalse(is_file_writable(root / "pyproject.toml"))

                # 6) Second start while active fails
                second = task_start(root, policy, micro=True)
                self.assertFalse(second.passed)
                self.assertIn("task already active", second.message)
            finally:
                _make_tree_writable(root)


class TaskLifecycleTests(unittest.TestCase):
    def test_tier2_review_resume_done_and_abort_transitions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            try:
                _init_repo(root)
                policy = _write_blueprint(root)
                (root / "pyproject.toml").write_text("name='demo'\n", encoding="utf-8")
                (root / "src").mkdir()
                (root / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
                _write_spec(root, status="APPROVED")
                _run_git(root, "add", "-A")
                _run_git(root, "commit", "-m", "initial")

                start_res = task_start(
                    root,
                    policy,
                    spec_path="docs/specs/feat.md",
                    executor="anthropic/claude-x",
                )
                self.assertTrue(start_res.passed)

                # task review fails without REPORT.md
                no_rep = task_review(root)
                self.assertFalse(no_rep.passed)
                self.assertIn("REPORT.md", no_rep.message)

                # Modify in-scope and write matching REPORT.md
                (root / "src" / "a.py").write_text("x = 2\n", encoding="utf-8")
                fp = compute_tree_fingerprint(root)
                write_report(
                    root,
                    engine_version="0.1.0",
                    head=fp.head,
                    fingerprint=fp.fingerprint,
                    task=start_res.state.task_id,  # type: ignore[union-attr]
                    tier="2",
                    results=(),
                )
                # Plant stale REVIEW.md to verify task review deletes it
                review_path(root).write_text("stale", encoding="utf-8")

                rev_res = task_review(root)
                self.assertTrue(rev_res.passed)
                self.assertTrue(review_bundle_path(root).is_file())
                self.assertFalse(review_path(root).exists())
                self.assertEqual(load_state(root).phase, "review")

                # Sneak edit invalidates task review re-run
                (root / "src" / "a.py").write_text("x = 3\n", encoding="utf-8")
                stale_rev = task_review(root)
                self.assertFalse(stale_rev.passed)
                self.assertIn("fingerprint mismatch", stale_rev.message)

                # task resume -> execute
                resumed = task_resume(root)
                self.assertTrue(resumed.passed)
                self.assertEqual(load_state(root).phase, "execute")
                self.assertFalse(task_resume(root).passed)

                # task done without commit -> blocked
                no_commit = task_done(root)
                self.assertFalse(no_commit.passed)
                self.assertIn("no commit since task start", no_commit.message)

                # Commit, then leave dirty file -> blocked
                _run_git(root, "add", "src/a.py")
                _run_git(root, "commit", "-m", "implement feat")
                (root / "extra.txt").write_text("dirty\n", encoding="utf-8")
                dirty_done = task_done(root)
                self.assertFalse(dirty_done.passed)
                (root / "extra.txt").unlink()

                # Clean commit -> task done succeeds, cleans .verify/*, stays locked
                review_path(root).write_text("passed", encoding="utf-8")
                done_res = task_done(root)
                self.assertTrue(done_res.passed)
                self.assertEqual(load_state(root).phase, "idle")
                self.assertFalse(load_state(root).unlocked)
                self.assertFalse(is_file_writable(root / "pyproject.toml"))
                self.assertEqual(list((root / ".verify").iterdir()), [])
            finally:
                _make_tree_writable(root)

    def test_micro_abort_corrupt_recovery_and_branch_switch_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            try:
                _init_repo(root)
                policy = _write_blueprint(root)
                (root / "pyproject.toml").write_text("name='demo'\n", encoding="utf-8")
                (root / "src").mkdir()
                (root / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
                _run_git(root, "add", "-A")
                _run_git(root, "commit", "-m", "c1")
                c1 = _run_git(root, "rev-parse", "HEAD").strip()

                (root / "src" / "a.py").write_text("x = 2\n", encoding="utf-8")
                _run_git(root, "add", "-A")
                _run_git(root, "commit", "-m", "c2")

                micro = task_start(root, policy, micro=True)
                self.assertTrue(micro.passed)
                assert micro.state is not None
                self.assertEqual(micro.state.tier, 1)
                self.assertFalse(task_review(root).passed)

                # Switch HEAD to c1 (not descendant of base c2) -> task status warns
                unlock_repo(root, policy)
                _run_git(root, "checkout", c1)
                st = task_status(root)
                self.assertTrue(st.passed)
                self.assertIn("phase: execute", st.message)
                self.assertNotIn("worktree: managed", st.message)
                self.assertTrue(any("not a descendant" in w for w in st.warnings))

                save_state(
                    root,
                    TaskState(
                        phase="execute",
                        task_id=micro.state.task_id,
                        tier=1,
                        base=c1,
                        unlocked=True,
                        worktree=True,
                        worktree_branch="task/demo",
                    ),
                )
                st_wt = task_status(root)
                self.assertIn("worktree: managed", st_wt.message)
                self.assertIn("branch: task/demo", st_wt.message)

                # task done --abort preserves unlocked=True and does not revert code
                (root / "src" / "a.py").write_text("x = 99\n", encoding="utf-8")
                aborted = task_done(root, abort=True)
                self.assertTrue(aborted.passed)
                self.assertEqual(load_state(root), TaskState(unlocked=True))
                self.assertEqual(
                    (root / "src" / "a.py").read_text(encoding="utf-8"),
                    "x = 99\n",
                )

                # Corrupt state.json -> task done --abort still recovers cleanly
                save_state(root, TaskState(phase="execute"))
                state_path(root).write_text("{corrupt", encoding="utf-8")
                aborted_corrupt = task_done(root, abort=True)
                self.assertTrue(aborted_corrupt.passed)
                self.assertEqual(load_state(root), TaskState(unlocked=False))
            finally:
                _make_tree_writable(root)


def _run_cli(cwd: Path, argv: list[str]) -> tuple[int, str, str]:
    prev = Path.cwd()
    stdout = io.StringIO()
    stderr = io.StringIO()
    os.chdir(cwd)
    try:
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = cli.main(argv)
    finally:
        os.chdir(prev)
    return code, stdout.getvalue(), stderr.getvalue()


class S3ExitScenarioTests(unittest.TestCase):
    def test_s3_end_to_end_six_step_workflow(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            try:
                _init_repo(root)
                _write_blueprint(root)
                (root / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
                (root / "src").mkdir()
                (root / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
                _write_spec(root, status="APPROVED", name="auth.md")
                _run_git(root, "add", "-A")
                _run_git(root, "commit", "-m", "initial")

                # 1. task start an approved spec
                code, out, err = _run_cli(
                    root,
                    ["task", "start", "docs/specs/auth.md", "--executor", "anthropic/claude-x"],
                )
                self.assertEqual(code, cli.EXIT_OK, err)
                self.assertIn("Started task", out)
                self.assertFalse(is_file_writable(root / "pyproject.toml"))

                # 2. Out-of-scope edit fails verify; revert + in-scope edit passes verify
                (root / "src" / "sneaky.py").write_text("y = 1\n", encoding="utf-8")
                with mock.patch(
                    "ai_guard.core.verify._default_runner", return_value=(0, "ok")
                ):
                    code, out, _err = _run_cli(root, ["verify"])
                self.assertEqual(code, cli.EXIT_FAIL)
                self.assertIn("out-of-scope: src/sneaky.py", out)
                self.assertFalse(report_path(root).exists())

                (root / "src" / "sneaky.py").unlink()
                (root / "src" / "a.py").write_text("x = 2\n", encoding="utf-8")
                (root / "tests").mkdir()
                (root / "tests" / "test_a.py").write_text("def test_ok(): pass\n", encoding="utf-8")
                with mock.patch(
                    "ai_guard.core.verify._default_runner", return_value=(0, "ok")
                ):
                    code, out, _err = _run_cli(root, ["verify"])
                self.assertEqual(code, cli.EXIT_OK)
                self.assertIn("REPORT.md written", out)
                self.assertTrue(report_path(root).is_file())

                # 3. task review writes the bundle
                code, out, err = _run_cli(root, ["task", "review"])
                self.assertEqual(code, cli.EXIT_OK, err)
                self.assertIn("REVIEW_BUNDLE.md", out)
                bundle_text = review_bundle_path(root).read_text(encoding="utf-8")
                self.assertEqual(load_state(root).phase, "review")

                # Extract fingerprint from bundle
                fp_line = next(
                    line for line in bundle_text.splitlines() if line.startswith("fingerprint: ")
                )
                bundle_fp = fp_line.split()[1]

                # 4. Stage changes + REVIEW.md with wrong diff_sha256 -> pre-commit rejects
                _run_git(root, "add", "src/a.py", "tests/test_a.py")
                review_path(root).write_text(
                    "---\nverdict: pass\nreviewer: openai/gpt\ndiff_sha256: deadbeef\n---\n## Findings\n",
                    encoding="utf-8",
                )
                with mock.patch(
                    "ai_guard.core.verify._default_runner", return_value=(0, "ok")
                ):
                    code, out, _err = _run_cli(root, ["check", "--staged"])
                self.assertEqual(code, cli.EXIT_FAIL)
                self.assertIn("diff_sha256", out)

                # 5. Correct REVIEW.md passes check --staged; commit changes
                review_path(root).write_text(
                    f"---\nverdict: pass\nreviewer: openai/gpt\ndiff_sha256: {bundle_fp}\n---\n## Findings\nOK\n",
                    encoding="utf-8",
                )
                with mock.patch(
                    "ai_guard.core.verify._default_runner", return_value=(0, "ok")
                ):
                    code, out, _err = _run_cli(root, ["check", "--staged"])
                self.assertEqual(code, cli.EXIT_OK)
                self.assertIn("0 findings", out)
                _run_git(root, "commit", "-m", "feat: auth")

                # 6. task done clears .verify/ and returns to idle
                code, out, err = _run_cli(root, ["task", "done"])
                self.assertEqual(code, cli.EXIT_OK, err)
                self.assertIn("phase=idle", out)
                self.assertEqual(load_state(root).phase, "idle")
                self.assertFalse(load_state(root).unlocked)
                self.assertEqual(list((root / ".verify").iterdir()), [])
                self.assertFalse(is_file_writable(root / "pyproject.toml"))
            finally:
                _make_tree_writable(root)


if __name__ == "__main__":
    unittest.main()
