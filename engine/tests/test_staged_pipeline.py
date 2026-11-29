"""Tests for the check --staged pre-commit pipeline in idle mode."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from ai_guard.core.guardrails import Finding
from ai_guard.core.policy import Policy, load_policy
from ai_guard.core.verify import format_staged_result, run_staged_pipeline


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


if __name__ == "__main__":
    unittest.main()
