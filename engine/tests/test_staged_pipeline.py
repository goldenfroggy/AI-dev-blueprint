"""Tests for the check --staged pre-commit pipeline in idle mode."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from ai_guard.core.fingerprint import compute_tree_fingerprint
from ai_guard.core.guardrails import Finding
from ai_guard.core.policy import Policy, load_policy
from ai_guard.core.review import review_path
from ai_guard.core.state import TaskState, save_state
from ai_guard.core.verify import (
    format_staged_result,
    run_staged_pipeline,
    write_report,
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


def _init_repo(root: Path, *, set_hooks: bool = True) -> None:
    _run_git(root, "init")
    _run_git(root, "config", "user.name", "Test User")
    _run_git(root, "config", "user.email", "test@example.com")
    _run_git(root, "config", "commit.gpgsign", "false")
    if set_hooks:
        _run_git(root, "config", "core.hooksPath", ".githooks")


def _write_blueprint(root: Path) -> Policy:
    data = {
        "schema_version": 1,
        "engine": ">=0.1,<0.2",
        "engine_source": "git+https://github.com/OWNER/ai-dev-blueprint",
        "stacks": ["python"],
        "harnesses": ["antigravity", "claude"],
        "protected_files": [".blueprint.json", "pyproject.toml"],
    }
    (root / ".blueprint.json").write_text(json.dumps(data), encoding="utf-8")
    return load_policy(root)


class StagedPipelineTests(unittest.TestCase):
    def test_idle_partial_commit_allowed_and_runs_only_fast_checks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root)
            policy = _write_blueprint(root)
            (root / "src").mkdir()
            (root / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
            (root / "src" / "b.py").write_text("y = 1\n", encoding="utf-8")
            _run_git(root, "add", "-A")
            _run_git(root, "commit", "-m", "initial")

            # Stage clean change to a.py; leave unstaged change in b.py and untracked c.py.
            (root / "src" / "a.py").write_text("x = 2\n", encoding="utf-8")
            _run_git(root, "add", "src/a.py")
            (root / "src" / "b.py").write_text("y = 2\n", encoding="utf-8")
            (root / "src" / "c.py").write_text("z = 3\n", encoding="utf-8")

            ran_cmds: list[list[str]] = []

            def fake_runner(argv: object, _cwd: Path) -> tuple[int, str]:
                ran_cmds.append(list(argv))  # type: ignore[arg-type]
                return 0, "ok"

            res = run_staged_pipeline(root, policy, runner=fake_runner)
            self.assertTrue(res.passed)
            self.assertEqual(
                [c.name for c in res.stack_result.results],  # type: ignore[union-attr]
                ["ruff-lint", "ruff-format", "import-linter"],
            )
            self.assertEqual(len(ran_cmds), 3)
            self.assertEqual(format_staged_result(res), "0 findings (0 allowed)")

    def test_staged_guardrail_and_hooks_failures_fail_fast_before_stack_checks(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root, set_hooks=False)
            policy = _write_blueprint(root)
            (root / "src").mkdir()
            (root / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
            _run_git(root, "add", "-A")
            _run_git(root, "commit", "-m", "initial")

            runner_calls = 0

            def spy_runner(_argv: object, _cwd: Path) -> tuple[int, str]:
                nonlocal runner_calls
                runner_calls += 1
                return 0, "ok"

            # 1) Missing hooksPath fails fast.
            res_hooks = run_staged_pipeline(root, policy, runner=spy_runner)
            self.assertFalse(res_hooks.passed)
            self.assertIsNone(res_hooks.stack_result)
            self.assertEqual(runner_calls, 0)
            self.assertIn("[hooks-path]", format_staged_result(res_hooks))

            # 2) Staged # noqa fails fast.
            _run_git(root, "config", "core.hooksPath", ".githooks")
            (root / "src" / "a.py").write_text("x = 2  # noqa\n", encoding="utf-8")
            _run_git(root, "add", "src/a.py")
            res_noqa = run_staged_pipeline(root, policy, runner=spy_runner)
            self.assertFalse(res_noqa.passed)
            self.assertIsNone(res_noqa.stack_result)
            self.assertEqual(runner_calls, 0)
            self.assertIn("[noqa]", format_staged_result(res_noqa))

            # 3) Staged .verify/REPORT.md fails fast.
            (root / "src" / "a.py").write_text("x = 2\n", encoding="utf-8")
            _run_git(root, "add", "src/a.py")
            (root / ".verify").mkdir()
            (root / ".verify" / "REPORT.md").write_text("report\n", encoding="utf-8")
            _run_git(root, "add", "-f", ".verify/REPORT.md")
            res_verify = run_staged_pipeline(root, policy, runner=spy_runner)
            self.assertFalse(res_verify.passed)
            self.assertIsNone(res_verify.stack_result)
            self.assertEqual(runner_calls, 0)
            self.assertIn("[verify-staged]", format_staged_result(res_verify))

    def test_adapter_drift_hook_and_fast_check_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root)
            policy = _write_blueprint(root)
            (root / "src").mkdir()
            (root / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
            _run_git(root, "add", "-A")
            _run_git(root, "commit", "-m", "initial")

            runner_calls = 0

            def spy_runner(_argv: object, _cwd: Path) -> tuple[int, str]:
                nonlocal runner_calls
                runner_calls += 1
                return 1, "E501 line too long\n"

            drift_res = run_staged_pipeline(
                root,
                policy,
                adapter_drift_check=lambda _r, _p: [
                    Finding(rule="adapter-drift", message="CLAUDE.md modified", path="CLAUDE.md")
                ],
                runner=spy_runner,
            )
            self.assertFalse(drift_res.passed)
            self.assertIsNone(drift_res.stack_result)
            self.assertEqual(runner_calls, 0)
            self.assertIn("[adapter-drift]", format_staged_result(drift_res))

            fast_fail = run_staged_pipeline(root, policy, runner=spy_runner)
            self.assertFalse(fast_fail.passed)
            self.assertIsNotNone(fast_fail.stack_result)
            self.assertEqual(runner_calls, 1)
            out = format_staged_result(fast_fail)
            self.assertIn("ruff-lint", out)
            self.assertIn("E501 line too long", out)

    def test_task_mode_clean_worktree_attestation_forged_report_and_review_gate(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root)
            policy = _write_blueprint(root)
            (root / "src").mkdir()
            (root / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
            _run_git(root, "add", "-A")
            _run_git(root, "commit", "-m", "initial")
            base = _run_git(root, "rev-parse", "HEAD").strip()

            save_state(
                root,
                TaskState(
                    phase="execute",
                    task_id="t1",
                    tier=1,
                    base=base,
                    executor="anthropic/claude",
                ),
            )

            # 1) Unstaged leftover or untracked file fails before fast checks
            (root / "src" / "a.py").write_text("x = 2\n", encoding="utf-8")
            _run_git(root, "add", "src/a.py")
            (root / "src" / "a.py").write_text("x = 3\n", encoding="utf-8")
            (root / "extra.txt").write_text("leftover\n", encoding="utf-8")
            runner_calls = 0

            def ok_runner(_argv: object, _cwd: Path) -> tuple[int, str]:
                nonlocal runner_calls
                runner_calls += 1
                return 0, "ok"

            dirty_res = run_staged_pipeline(root, policy, runner=ok_runner)
            self.assertFalse(dirty_res.passed)
            self.assertEqual(runner_calls, 0)
            dirty_out = format_staged_result(dirty_res)
            self.assertIn("commit all changes in task mode", dirty_out)
            self.assertIn("fix: Stage all intended changes", dirty_out)

            (root / "extra.txt").unlink()
            _run_git(root, "add", "src/a.py")

            # 2) Missing REPORT.md fails after fast checks
            no_rep = run_staged_pipeline(root, policy, runner=ok_runner)
            self.assertFalse(no_rep.passed)
            self.assertEqual(runner_calls, 3)
            no_rep_out = format_staged_result(no_rep)
            self.assertIn("REPORT.md missing", no_rep_out)
            self.assertIn("fix: Run 'ai-guard verify'", no_rep_out)

            # 3) Mismatched REPORT.md fingerprint fails
            fp = compute_tree_fingerprint(root)
            write_report(
                root,
                engine_version="0.1.0",
                head=fp.head,
                fingerprint="wrong" * 10,
                task="t1",
                tier="1",
                results=(),
            )
            mismatch = run_staged_pipeline(root, policy, runner=ok_runner)
            self.assertFalse(mismatch.passed)
            self.assertIn("fingerprint mismatch: run ai-guard verify", format_staged_result(mismatch))

            # 4) Forged REPORT.md with valid fingerprint but failing Ruff fails at step 6
            write_report(
                root,
                engine_version="0.1.0",
                head=fp.head,
                fingerprint=fp.fingerprint,
                task="t1",
                tier="1",
                results=(),
            )
            forged = run_staged_pipeline(
                root, policy, runner=lambda _a, _c: (1, "F401 unused")
            )
            self.assertFalse(forged.passed)
            self.assertIn("ruff-lint", format_staged_result(forged))

            # 5) Tier 1 matching REPORT.md passes without REVIEW.md
            t1_pass = run_staged_pipeline(root, policy, runner=ok_runner)
            self.assertTrue(t1_pass.passed)

            # 6) Tier 2 checks REVIEW.md (missing, wrong hash, fail, pass + cross-vendor)
            save_state(
                root,
                TaskState(
                    phase="review",
                    task_id="t2",
                    tier=2,
                    spec="docs/specs/x.md",
                    base=base,
                    executor="anthropic/claude",
                ),
            )
            no_rev = run_staged_pipeline(root, policy, runner=ok_runner)
            self.assertFalse(no_rev.passed)
            self.assertIn("REVIEW.md missing", format_staged_result(no_rev))

            review_path(root).write_text(
                f"---\nverdict: pass\nreviewer: openai/gpt\ndiff_sha256: bad\n---\n",
                encoding="utf-8",
            )
            bad_hash = run_staged_pipeline(root, policy, runner=ok_runner)
            self.assertFalse(bad_hash.passed)
            self.assertIn("diff_sha256", format_staged_result(bad_hash))

            review_path(root).write_text(
                f"---\nverdict: fail\nreviewer: openai/gpt\ndiff_sha256: {fp.fingerprint}\n---\n",
                encoding="utf-8",
            )
            fail_verdict = run_staged_pipeline(root, policy, runner=ok_runner)
            self.assertFalse(fail_verdict.passed)
            self.assertIn("fail", format_staged_result(fail_verdict))

            # Same-vendor pass emits notice but still passes
            review_path(root).write_text(
                f"---\nverdict: pass\nreviewer: anthropic/claude-opus\ndiff_sha256: {fp.fingerprint}\n---\n",
                encoding="utf-8",
            )
            same_vendor_pass = run_staged_pipeline(root, policy, runner=ok_runner)
            self.assertTrue(same_vendor_pass.passed)
            self.assertIn("notice", format_staged_result(same_vendor_pass))

            # Cross-vendor pass -> completely clean
            review_path(root).write_text(
                f"---\nverdict: pass\nreviewer: openai/gpt\ndiff_sha256: {fp.fingerprint}\n---\n",
                encoding="utf-8",
            )
            clean_pass = run_staged_pipeline(root, policy, runner=ok_runner)
            self.assertTrue(clean_pass.passed)
            self.assertEqual(format_staged_result(clean_pass), "0 findings (0 allowed)")


if __name__ == "__main__":
    unittest.main()
