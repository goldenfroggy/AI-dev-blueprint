"""Unit and git integration tests for ai_guard.core.ci."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ai_guard import cli
from ai_guard.core.ci import build_ci_diff_range, format_ci_result, run_ci
from ai_guard.core.gitutil import EMPTY_TREE_SHA, GitError
from ai_guard.core.guardrails import Finding
from ai_guard.core.policy import Policy, load_policy
from ai_guard.core.verify import report_path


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


def _write_blueprint(root: Path, stacks: list[str] | None = None) -> Policy:
    data = {
        "schema_version": 1,
        "engine": ">=0.1,<0.2",
        "engine_source": "git+https://github.com/OWNER/ai-dev-blueprint",
        "stacks": ["python"] if stacks is None else stacks,
        "harnesses": [],
        "protected_files": [".blueprint.json", "pyproject.toml"],
    }
    (root / ".blueprint.json").write_text(json.dumps(data), encoding="utf-8")
    return load_policy(root)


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


class CiTests(unittest.TestCase):
    def test_diff_range_uses_two_dot_for_empty_tree_and_three_dot_for_refs(
        self,
    ) -> None:
        self.assertEqual(
            build_ci_diff_range(EMPTY_TREE_SHA), f"{EMPTY_TREE_SHA}..HEAD"
        )
        self.assertEqual(build_ci_diff_range("origin/main"), "origin/main...HEAD")

    def test_empty_tree_base_scans_whole_tree_runs_all_checks_without_hooks_or_report(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root)
            # Intentionally leave core.hooksPath unset (CI does not set it).
            policy = _write_blueprint(root, stacks=["python"])
            (root / "src").mkdir()
            (root / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
            (root / "pyproject.toml").write_text("name = 'demo'\n", encoding="utf-8")
            _run_git(root, "add", "-A")
            _run_git(root, "commit", "-m", "initial")

            ran_cmds: list[list[str]] = []

            def fake_runner(argv: object, _cwd: Path) -> tuple[int, str]:
                ran_cmds.append(list(argv))  # type: ignore[arg-type]
                return 0, "ok"

            summary_file = root / "step_summary.md"
            res = run_ci(
                root,
                policy,
                base=EMPTY_TREE_SHA,
                runner=fake_runner,
                step_summary_path=summary_file,
            )
            self.assertTrue(res.passed)
            self.assertEqual(res.diff_range, f"{EMPTY_TREE_SHA}..HEAD")
            self.assertEqual(len(ran_cmds), 5)
            self.assertFalse(report_path(root).exists())
            self.assertEqual(
                {n.path for n in res.protected_notices},
                {".blueprint.json", "pyproject.toml"},
            )
            self.assertTrue(res.summary_written)
            summary_text = summary_file.read_text(encoding="utf-8")
            self.assertIn("pyproject.toml", summary_text)
            self.assertIn(".blueprint.json", summary_text)

    def test_pr_with_noqa_fails_and_protected_only_passes_with_summary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root)
            policy = _write_blueprint(root, stacks=["python"])
            (root / "src").mkdir()
            (root / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
            (root / "pyproject.toml").write_text("v = 1\n", encoding="utf-8")
            _run_git(root, "add", "-A")
            _run_git(root, "commit", "-m", "base")
            base_sha = _run_git(root, "rev-parse", "HEAD").strip()

            # Commit modifying pyproject.toml only -> passes and writes GITHUB_STEP_SUMMARY.
            (root / "pyproject.toml").write_text("v = 2\n", encoding="utf-8")
            _run_git(root, "add", "pyproject.toml")
            _run_git(root, "commit", "-m", "update pyproject")

            summary_file = root / "gh_summary.md"
            with mock.patch.dict(
                os.environ, {"GITHUB_STEP_SUMMARY": str(summary_file)}
            ), mock.patch(
                "ai_guard.core.verify._default_runner", return_value=(0, "ok")
            ):
                code, stdout, stderr = _run_cli(root, ["ci", "--base", base_sha])
            self.assertEqual(code, cli.EXIT_OK)
            self.assertEqual(stderr, "")
            self.assertIn("[protected] (notice)", stdout)
            self.assertIn("pyproject.toml", summary_file.read_text(encoding="utf-8"))

            # Commit adding # noqa -> CLI exits 1.
            (root / "src" / "app.py").write_text("x = 1  # noqa\n", encoding="utf-8")
            _run_git(root, "add", "src/app.py")
            _run_git(root, "commit", "-m", "add noqa")

            with mock.patch(
                "ai_guard.core.verify._default_runner", return_value=(0, "ok")
            ):
                code, stdout, _stderr = _run_cli(root, ["ci", "--base", base_sha])
            self.assertEqual(code, cli.EXIT_FAIL)
            self.assertIn("[noqa]", stdout)
            self.assertIn("ci failed", stdout)

    def test_missing_base_ref_raises_git_error_and_cli_exits_three(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root)
            policy = _write_blueprint(root, stacks=[])
            (root / "README.md").write_text("hi\n", encoding="utf-8")
            _run_git(root, "add", "-A")
            _run_git(root, "commit", "-m", "base")

            with self.assertRaises(GitError) as ctx:
                run_ci(root, policy, base="missing-ref")
            self.assertIn("base not found", str(ctx.exception))

            code, _stdout, stderr = _run_cli(root, ["ci", "--base", "missing-ref"])
            self.assertEqual(code, cli.EXIT_CONFIG)
            self.assertIn("base not found", stderr)

    def test_step_aggregation_with_stubbed_drift_range_and_stack(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root)
            policy = _write_blueprint(root, stacks=["python"])

            drift_fail = run_ci(
                root,
                policy,
                base="main",
                adapter_drift_check=lambda _r, _p: [
                    Finding(rule="adapter-drift", message="drift", path="CLAUDE.md")
                ],
                range_checker=lambda _r, _p, _dr: (),
                runner=lambda _a, _c: (0, "ok"),
            )
            self.assertFalse(drift_fail.passed)
            self.assertIn("[adapter-drift]", format_ci_result(drift_fail))

            stack_fail = run_ci(
                root,
                policy,
                base="main",
                range_checker=lambda _r, _p, _dr: (),
                runner=lambda argv, _c: (
                    (1, "test failed") if "pytest" in list(argv) else (0, "ok")
                ),
            )
            self.assertFalse(stack_fail.passed)
            self.assertIn("pytest", format_ci_result(stack_fail))

    def test_ci_wires_clean_code_gates_when_enabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root)
            (root / ".blueprint.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "engine": ">=0.1,<0.2",
                        "engine_source": "git+https://github.com/OWNER/ai-dev-blueprint",
                        "stacks": ["python"],
                        "harnesses": [],
                        "protected_files": [".blueprint.json", "pyproject.toml"],
                        "clean_code": {
                            "coverage": {"enabled": True, "min_percent": 90, "source": ["src"]},
                            "vulture": {"enabled": True, "paths": ["src"], "min_confidence": 85},
                        },
                    }
                ),
                encoding="utf-8",
            )
            policy = load_policy(root)
            ran: list[list[str]] = []

            def pass_runner(argv: object, _c: Path) -> tuple[int, str]:
                ran.append(list(argv))  # type: ignore[arg-type]
                return 0, "ok"

            ok_res = run_ci(
                root,
                policy,
                base="main",
                range_checker=lambda _r, _p, _dr: (),
                runner=pass_runner,
            )
            self.assertTrue(ok_res.passed)
            self.assertEqual(
                [r.name for r in ok_res.stack_result.results],
                ["ruff-lint", "ruff-format", "import-linter", "pyright", "pytest-cov", "vulture"],
            )
            self.assertIn("--cov-fail-under=90", ran[4])

            fail_vul = run_ci(
                root,
                policy,
                base="main",
                range_checker=lambda _r, _p, _dr: (),
                runner=lambda argv, _c: (
                    (1, "src/a.py:1: unused function 'dead'")
                    if "vulture" in list(argv)
                    else (0, "ok")
                ),
            )
            self.assertFalse(fail_vul.passed)
            formatted = format_ci_result(fail_vul)
            self.assertIn("check failed: vulture", formatted)
            self.assertIn("fix:", formatted)

    def test_ci_head_ref_runs_autonomous_pr_gate_and_passes_through_human_pr(
        self,
    ) -> None:
        from ai_guard.core.fingerprint import compute_range_fingerprint

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root)
            (root / ".blueprint.json").write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "engine": ">=0.1.6,<0.2",
                        "engine_source": "git+https://github.com/OWNER/ai-dev-blueprint",
                        "stacks": [],
                        "harnesses": [],
                        "protected_files": [".blueprint.json", "pyproject.toml"],
                        "autonomy": {
                            "enabled": True,
                            "base": "main",
                            "branch_prefix": "ai/",
                            "review_gates": ["ci"],
                            "executor": "anthropic/claude-sonnet-4",
                        },
                    }
                ),
                encoding="utf-8",
            )
            policy = load_policy(root)
            (root / "pyproject.toml").write_text("v = 1\n", encoding="utf-8")
            (root / "docs" / "specs").mkdir(parents=True)
            (root / "docs" / "specs" / "feat.md").write_text(
                "---\nstatus: APPROVED\ntier: 2\ntouch:\n  - +src/feat.py\n---\n# Feat\n",
                encoding="utf-8",
            )
            _run_git(root, "add", "-A")
            _run_git(root, "commit", "-m", "base")
            _run_git(root, "branch", "-M", "main")

            _run_git(root, "checkout", "-b", "ai/t1")
            (root / "src").mkdir()
            (root / "src" / "feat.py").write_text("x = 1\n", encoding="utf-8")
            _run_git(root, "add", "-A")
            _run_git(root, "commit", "-m", "feat")
            fp = compute_range_fingerprint(root, "main", "HEAD").fingerprint
            _run_git(
                root,
                "commit",
                "--amend",
                "-m",
                (
                    "auto(t1): Feat\n\n"
                    "AI-Task: t1\n"
                    "AI-Spec: docs/specs/feat.md\n"
                    "AI-Executor: anthropic/claude-sonnet-4\n"
                    "AI-Reviewer: ci-pending\n"
                    f"AI-Fingerprint: {fp}"
                ),
            )

            # Valid ai/* PR passes via CLI (--head-ref and GITHUB_HEAD_REF)
            code, stdout, stderr = _run_cli(
                root, ["ci", "--base", "main", "--head-ref", "ai/t1"]
            )
            self.assertEqual(code, cli.EXIT_OK, stdout + stderr)
            self.assertIn("ci passed:", stdout)

            with mock.patch.dict(os.environ, {"GITHUB_HEAD_REF": "ai/t1"}, clear=False):
                code_env, stdout_env, _err = _run_cli(root, ["ci", "--base", "main"])
            self.assertEqual(code_env, cli.EXIT_OK, stdout_env)

            # Tamper with commit trailers -> ai-guard ci fails with fix:
            _run_git(root, "commit", "--amend", "-m", "tampered without trailers")
            code_bad, stdout_bad, _err = _run_cli(
                root, ["ci", "--base", "main", "--head-ref", "ai/t1"]
            )
            self.assertEqual(code_bad, cli.EXIT_FAIL)
            self.assertIn("[auto-trailer]", stdout_bad)
            self.assertIn("fix:", stdout_bad)

            # Same commit on a human branch passes autonomous gate
            code_human, stdout_human, _err = _run_cli(
                root, ["ci", "--base", "main", "--head-ref", "feat/human"]
            )
            self.assertEqual(code_human, cli.EXIT_OK, stdout_human)


if __name__ == "__main__":
    unittest.main()
