"""Unit and integration tests for optional clean-code gates."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ai_guard.core.fingerprint import compute_tree_fingerprint
from ai_guard.core.guardrails import (
    FileDiff,
    check_protected_files,
    expand_protected_files,
    get_protected_patterns,
)
from ai_guard.core.policy import (
    CleanCodeConfig,
    CoverageGateConfig,
    Policy,
    VultureGateConfig,
    load_policy,
)
from ai_guard.core.spec_gate import pre_edit_decision
from ai_guard.core.state import TaskState
from ai_guard.core.verify import (
    format_verify_result,
    read_report,
    report_path,
    run_verify,
)
from ai_guard.stacks import get_stack_checks
from ai_guard.stacks.python import CHECKS as PYTHON_CHECKS
from ai_guard.stacks.python import build_python_checks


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


def _write_policy(root: Path, clean_code: dict[str, object] | None = None) -> Policy:
    data: dict[str, object] = {
        "schema_version": 1,
        "engine": ">=0.1,<0.2",
        "engine_source": "git+https://github.com/OWNER/ai-dev-blueprint",
        "stacks": ["python"],
        "harnesses": [],
        "protected_files": [".blueprint.json", "pyproject.toml"],
    }
    if clean_code is not None:
        data["clean_code"] = clean_code
    (root / ".blueprint.json").write_text(json.dumps(data), encoding="utf-8")
    return load_policy(root)


class BuildPythonChecksTests(unittest.TestCase):
    def test_off_by_default_returns_standard_python_checks(self) -> None:
        self.assertEqual(build_python_checks(None), PYTHON_CHECKS)
        self.assertEqual(build_python_checks(CleanCodeConfig()), PYTHON_CHECKS)

    def test_coverage_only_replaces_pytest_and_formats_min_percent(self) -> None:
        cc_int = CleanCodeConfig(
            coverage=CoverageGateConfig(enabled=True, min_percent=80.0, source=("src", "app"))
        )
        checks_int = build_python_checks(cc_int)
        self.assertEqual(
            [c.name for c in checks_int],
            ["ruff-lint", "ruff-format", "import-linter", "pyright", "pytest-cov"],
        )
        self.assertEqual(
            checks_int[-1].argv,
            [
                "uv",
                "run",
                "pytest",
                "-q",
                "--cov=src",
                "--cov=app",
                "--cov-report=term-missing",
                "--cov-fail-under=80",
            ],
        )
        self.assertFalse(checks_int[-1].fast)

        cc_frac = CleanCodeConfig(
            coverage=CoverageGateConfig(enabled=True, min_percent=85.5, source=("src",))
        )
        self.assertIn("--cov-fail-under=85.5", build_python_checks(cc_frac)[-1].argv)

    def test_vulture_only_and_combined_with_whitelist(self) -> None:
        cc_vul = CleanCodeConfig(
            vulture=VultureGateConfig(
                enabled=True,
                paths=("src", "scripts"),
                min_confidence=75,
                whitelist="vulture_whitelist.py",
            )
        )
        checks_vul = build_python_checks(cc_vul)
        self.assertEqual(
            [c.name for c in checks_vul],
            ["ruff-lint", "ruff-format", "import-linter", "pyright", "pytest", "vulture"],
        )
        self.assertEqual(
            checks_vul[-1].argv,
            [
                "uv",
                "run",
                "vulture",
                "src",
                "scripts",
                "vulture_whitelist.py",
                "--min-confidence",
                "75",
            ],
        )
        self.assertFalse(checks_vul[-1].fast)

        cc_both = CleanCodeConfig(
            coverage=CoverageGateConfig(enabled=True),
            vulture=VultureGateConfig(enabled=True),
        )
        checks_both = build_python_checks(cc_both)
        self.assertEqual(
            [c.name for c in checks_both],
            ["ruff-lint", "ruff-format", "import-linter", "pyright", "pytest-cov", "vulture"],
        )
        self.assertEqual(
            checks_both[-1].argv,
            ["uv", "run", "vulture", "src", "--min-confidence", "80"],
        )

    def test_get_stack_checks_skips_gates_on_fast_only_and_non_python(self) -> None:
        cc = CleanCodeConfig(
            coverage=CoverageGateConfig(enabled=True),
            vulture=VultureGateConfig(enabled=True),
        )
        fast = get_stack_checks(["python"], fast_only=True, clean_code=cc)
        self.assertEqual([c.name for c in fast], ["ruff-lint", "ruff-format", "import-linter"])

        ts_only = get_stack_checks(["typescript"], clean_code=cc)
        self.assertEqual([c.name for c in ts_only], ["biome-check", "depcruise", "tsc", "vitest"])

        media_only = get_stack_checks(["media"], include_runtime=True, clean_code=cc)
        self.assertEqual([c.name for c in media_only], ["media-probe", "media-decode"])


class VultureWhitelistProtectionTests(unittest.TestCase):
    def test_whitelist_protected_across_expand_check_and_pre_edit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root)
            policy = _write_policy(
                root,
                clean_code={"vulture": {"enabled": True, "whitelist": "vulture.whitelist"}},
            )
            self.assertIn("vulture.whitelist", get_protected_patterns(policy))

            # Missing whitelist on disk does not crash expand_protected_files.
            matched_missing, unmatched_missing = expand_protected_files(
                root, get_protected_patterns(policy)
            )
            self.assertNotIn("vulture.whitelist", matched_missing)
            self.assertIn("vulture.whitelist", unmatched_missing)

            # Locked PreEdit denies even before file exists, and check_protected_files blocks diff.
            locked_decision = pre_edit_decision(
                policy,
                TaskState(phase="idle", unlocked=False),
                None,
                "vulture.whitelist",
                path_exists=False,
            )
            self.assertEqual(locked_decision.action, "deny")
            self.assertIn("ai-guard unlock", locked_decision.reason)

            (root / "vulture.whitelist").write_text("unused_hook\n", encoding="utf-8")
            matched_present, _ = expand_protected_files(root, get_protected_patterns(policy))
            self.assertIn("vulture.whitelist", matched_present)

            findings = check_protected_files(
                (FileDiff(path="vulture.whitelist", status="modified"),),
                get_protected_patterns(policy),
                mode="working",
                unlocked=False,
                repo_has_head=True,
            )
            self.assertEqual(len(findings), 1)
            self.assertEqual(findings[0].path, "vulture.whitelist")
            self.assertEqual(findings[0].rule, "protected")

            unlocked_decision = pre_edit_decision(
                policy,
                TaskState(phase="idle", unlocked=True),
                None,
                "vulture.whitelist",
                path_exists=True,
            )
            self.assertEqual(unlocked_decision.action, "neutral")


class VerifyCleanCodeIntegrationTests(unittest.TestCase):
    def test_verify_writes_report_isolates_coverage_file_and_cleans_stale_on_fail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root)
            policy = _write_policy(
                root,
                clean_code={
                    "coverage": {"enabled": True, "min_percent": 80, "source": ["src"]},
                    "vulture": {"enabled": True, "paths": ["src"], "min_confidence": 80},
                },
            )
            (root / "src").mkdir()
            (root / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
            (root / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
            _run_git(root, "add", "-A")
            _run_git(root, "commit", "-m", "initial")

            fp_before = compute_tree_fingerprint(root)
            captured_cov_env: list[str | None] = []
            real_run = subprocess.run

            def fake_subprocess(
                cmd: list[str],
                *args: object,
                env: dict[str, str] | None = None,
                **kwargs: object,
            ) -> object:
                if not cmd or cmd[0] != "/usr/bin/uv":
                    return real_run(cmd, *args, env=env, **kwargs)  # type: ignore[arg-type]
                cov_path = env.get("COVERAGE_FILE") if env else None
                captured_cov_env.append(cov_path)
                if cov_path:
                    Path(cov_path).write_text("covdata", encoding="utf-8")
                return mock.Mock(returncode=0, stdout="ok\n")

            with (
                mock.patch("shutil.which", side_effect=lambda name: "/usr/bin/uv" if name == "uv" else name),
                mock.patch("subprocess.run", side_effect=fake_subprocess),
            ):
                ok_res = run_verify(root, policy, engine_version="0.1.3")

            self.assertTrue(ok_res.passed)
            self.assertTrue(ok_res.report_written)
            self.assertFalse((root / ".coverage").exists())
            self.assertTrue((root / ".verify" / ".coverage").is_file())
            self.assertEqual(compute_tree_fingerprint(root), fp_before)
            self.assertEqual(
                read_report(root).checks,
                ("ruff-lint", "ruff-format", "import-linter", "pyright", "pytest-cov", "vulture"),
            )
            self.assertEqual(
                captured_cov_env[4],
                str((root / ".verify" / ".coverage").resolve()),
            )
            self.assertIsNone(captured_cov_env[5])

            # Failing pytest-cov deletes stale REPORT.md and prints actionable fix: hint.
            def fail_cov(argv: object, _cwd: Path) -> tuple[int, str]:
                if "--cov=src" in list(argv):  # type: ignore[arg-type]
                    return 1, "FAIL Required test coverage of 80% not reached. Total coverage: 65.00%\n"
                return 0, "ok\n"

            cov_fail = run_verify(root, policy, runner=fail_cov)
            self.assertFalse(cov_fail.passed)
            self.assertFalse(report_path(root).exists())
            cov_text = format_verify_result(cov_fail)
            self.assertIn("check failed: pytest-cov", cov_text)
            self.assertIn("fix:", cov_text)

            # Re-seed REPORT.md, then fail vulture -> deletes REPORT.md.
            run_verify(root, policy, runner=lambda _a, _c: (0, "ok"))
            self.assertTrue(report_path(root).is_file())

            def fail_vulture(argv: object, _cwd: Path) -> tuple[int, str]:
                if "vulture" in list(argv):  # type: ignore[arg-type]
                    return 1, "src/app.py:2: unused function 'dead' (80% confidence)\n"
                return 0, "ok\n"

            vul_fail = run_verify(root, policy, runner=fail_vulture)
            self.assertFalse(vul_fail.passed)
            self.assertFalse(report_path(root).exists())
            vul_text = format_verify_result(vul_fail)
            self.assertIn("check failed: vulture", vul_text)
            self.assertIn("clean_code.vulture.whitelist", vul_text)
            self.assertIn("fix:", vul_text)


if __name__ == "__main__":
    unittest.main()
