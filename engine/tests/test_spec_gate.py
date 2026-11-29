"""Unit and integration tests for ai_guard.core.spec_gate."""

from __future__ import annotations

import hashlib
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from ai_guard.core.policy import Policy, load_policy
from ai_guard.core.spec_gate import (
    SpecError,
    check_spec_gate,
    check_tier1_budget,
    is_path_in_touch_scope,
    load_spec,
    parse_spec,
    pre_edit_decision,
    run_task_gate,
)
from ai_guard.core.state import TaskState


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


def _write_blueprint(root: Path, *, tier1_max_lines: int = 30) -> Policy:
    data = {
        "schema_version": 1,
        "engine": ">=0.1,<0.2",
        "engine_source": "git+https://github.com/OWNER/ai-dev-blueprint",
        "stacks": ["python"],
        "harnesses": ["antigravity", "claude"],
        "protected_files": [".blueprint.json", "pyproject.toml"],
        "tier1_max_lines": tier1_max_lines,
    }
    (root / ".blueprint.json").write_text(json.dumps(data), encoding="utf-8")
    return load_policy(root)


def _head_sha(root: Path) -> str:
    return _run_git(root, "rev-parse", "HEAD").strip()


class SpecParseTests(unittest.TestCase):
    def test_valid_approved_and_draft_specs(self) -> None:
        text = (
            "---\n"
            "status: APPROVED\n"
            "tier: 2\n"
            "touch:\n"
            "  - src/app/core/auth.py\n"
            "  - +tests/test_auth.py\n"
            "---\n"
            "# Spec: Auth\n"
        )
        spec = parse_spec(text, path="docs/specs/auth.md")
        self.assertEqual(spec.status, "APPROVED")
        self.assertEqual(spec.tier, 2)
        self.assertEqual(len(spec.touch), 2)
        self.assertFalse(spec.touch[0].allow_create)
        self.assertEqual(spec.touch[0].pattern, "src/app/core/auth.py")
        self.assertTrue(spec.touch[1].allow_create)
        self.assertEqual(spec.touch[1].pattern, "tests/test_auth.py")

        draft = parse_spec(text.replace("APPROVED", "DRAFT"))
        self.assertEqual(draft.status, "DRAFT")

    def test_invalid_spec_frontmatter_raises_spec_error(self) -> None:
        bad_cases = [
            "no frontmatter\n",
            "---\nstatus: UNKNOWN\ntier: 2\ntouch:\n  - a.py\n---\n",
            "---\nstatus: APPROVED\ntier: 1\ntouch:\n  - a.py\n---\n",
            "---\nstatus: APPROVED\ntier: 2\ntouch:\n---\n",
            "---\nstatus: APPROVED\ntier: 2\ntouch: a.py\n---\n",
            "---\nstatus: APPROVED\ntier: 2\ntouch:\n  - +\n---\n",
        ]
        for raw in bad_cases:
            with self.subTest(raw=raw):
                with self.assertRaises(SpecError):
                    parse_spec(raw)


class SpecGateTests(unittest.TestCase):
    def test_touch_scope_plus_prefix_and_mid_task_commit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root)
            policy = _write_blueprint(root)
            (root / "src" / "app" / "core").mkdir(parents=True)
            (root / "src" / "app" / "core" / "auth.py").write_text("x = 1\n", encoding="utf-8")
            (root / "src" / "app" / "core" / "other.py").write_text("y = 1\n", encoding="utf-8")
            (root / "docs" / "specs").mkdir(parents=True)
            spec_file = root / "docs" / "specs" / "auth.md"
            spec_text = (
                "---\n"
                "status: APPROVED\n"
                "tier: 2\n"
                "touch:\n"
                "  - src/app/core/auth.py\n"
                "  - +tests/test_auth.py\n"
                "---\n"
                "# Spec: Auth\n"
            )
            spec_file.write_text(spec_text, encoding="utf-8")
            _run_git(root, "add", "-A")
            _run_git(root, "commit", "-m", "initial")

            base = _head_sha(root)
            spec_sha = hashlib.sha256(spec_file.read_bytes()).hexdigest()
            state = TaskState(
                phase="execute",
                task_id="20261129-01-auth",
                tier=2,
                spec="docs/specs/auth.md",
                spec_sha256=spec_sha,
                base=base,
            )

            # Modify auth.py + create tests/test_auth.py + write .verify/REPORT.md -> pass
            (root / "src" / "app" / "core" / "auth.py").write_text("x = 2\n", encoding="utf-8")
            (root / "tests").mkdir()
            (root / "tests" / "test_auth.py").write_text("def test_ok(): pass\n", encoding="utf-8")
            (root / ".verify").mkdir()
            (root / ".verify" / "REPORT.md").write_text("ignored\n", encoding="utf-8")
            self.assertEqual(run_task_gate(root, policy, state), ())

            # Commit mid-task: still passes against original base
            _run_git(root, "add", "src/app/core/auth.py", "tests/test_auth.py")
            _run_git(root, "commit", "-m", "wip")
            self.assertEqual(run_task_gate(root, policy, state), ())

            # Create new file in non-+ scope -> out-of-scope with fix hint
            (root / "src" / "app" / "core" / "new.py").write_text("z = 1\n", encoding="utf-8")
            findings = check_spec_gate(root, state)
            self.assertEqual(len(findings), 1)
            self.assertEqual(findings[0].path, "src/app/core/new.py")
            self.assertIn("out-of-scope", findings[0].message)
            self.assertIsNotNone(findings[0].hint)
            self.assertIn("spec touch", findings[0].hint or "")
            (root / "src" / "app" / "core" / "new.py").unlink()

            # Creating a brand-new file matching a non-+ glob fails scope gate
            self.assertFalse(
                is_path_in_touch_scope(
                    "src/app/core/auth.py",
                    load_spec(root, "docs/specs/auth.md").touch,
                    is_new=True,
                )
            )
            self.assertTrue(
                is_path_in_touch_scope(
                    "tests/test_auth.py",
                    load_spec(root, "docs/specs/auth.md").touch,
                    is_new=True,
                )
            )

    def test_approved_spec_modified_and_branch_switch_notice(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root)
            policy = _write_blueprint(root)
            (root / "docs" / "specs").mkdir(parents=True)
            spec_file = root / "docs" / "specs" / "auth.md"
            spec_file.write_text(
                "---\nstatus: APPROVED\ntier: 2\ntouch:\n  - +src/a.py\n---\n",
                encoding="utf-8",
            )
            _run_git(root, "add", "-A")
            _run_git(root, "commit", "-m", "c1")
            c1 = _head_sha(root)

            (root / "README.md").write_text("hi\n", encoding="utf-8")
            _run_git(root, "add", "README.md")
            _run_git(root, "commit", "-m", "c2")
            c2 = _head_sha(root)

            # Edit approved spec during execute (even corrupting its frontmatter)
            spec_sha = hashlib.sha256(spec_file.read_bytes()).hexdigest()
            spec_file.write_text("broken spec", encoding="utf-8")
            state = TaskState(
                phase="execute",
                task_id="t1",
                tier=2,
                spec="docs/specs/auth.md",
                spec_sha256=spec_sha,
                base=c2,
            )
            findings = run_task_gate(root, policy, state)
            modified_finding = next(
                f for f in findings if f.message == "approved spec modified"
            )
            self.assertIsNotNone(modified_finding.hint)
            self.assertIn("git checkout", modified_finding.hint or "")

            # Branch switch: reset HEAD to c1 while base=c2 -> non-blocking notice
            _run_git(root, "checkout", c1)
            findings_branch = run_task_gate(root, policy, state)
            self.assertTrue(
                any(f.notice and f.rule == "task-base" for f in findings_branch)
            )


class Tier1BudgetTests(unittest.TestCase):
    def test_tier1_budget_counts_tracked_untracked_and_ignores_binary_and_verify(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root)
            policy = _write_blueprint(root, tier1_max_lines=30)
            (root / "src").mkdir()
            (root / "src" / "a.py").write_text("line = 1\n", encoding="utf-8")
            _run_git(root, "add", "-A")
            _run_git(root, "commit", "-m", "initial")

            base = _head_sha(root)
            state = TaskState(phase="execute", task_id="t1", tier=1, base=base)

            # 30 lines untracked + binary file + .verify/ file -> within 30
            (root / "src" / "u.py").write_text(
                "".join(f"x_{i} = {i}\n" for i in range(30)),
                encoding="utf-8",
            )
            (root / "src" / "blob.bin").write_bytes(b"\x00\x01\x02\n" * 50)
            (root / ".verify").mkdir()
            (root / ".verify" / "scratch.txt").write_text("line\n" * 100, encoding="utf-8")
            self.assertEqual(check_tier1_budget(root, policy, state), ())

            # Modify tracked a.py (+1/-1 or +1) -> 31+ lines -> fail
            (root / "src" / "a.py").write_text("line = 1\nline = 2\n", encoding="utf-8")
            findings = check_tier1_budget(root, policy, state)
            self.assertEqual(len(findings), 1)
            self.assertEqual(findings[0].rule, "tier1-budget")
            self.assertIn("exceeds Tier 1 budget (31 > 30): write a Spec", findings[0].message)
            self.assertIsNotNone(findings[0].hint)
            self.assertIn("task start", findings[0].hint or "")


class PreEditDecisionTests(unittest.TestCase):
    def test_pre_edit_rules_across_phases_and_tiers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            policy = _write_blueprint(root)

        spec = parse_spec(
            "---\nstatus: APPROVED\ntier: 2\ntouch:\n  - src/a.py\n  - +tests/test_a.py\n---\n",
            path="docs/specs/a.md",
        )

        # Idle
        idle = TaskState(phase="idle", unlocked=False)
        self.assertEqual(
            pre_edit_decision(policy, idle, None, "pyproject.toml", path_exists=True).action,
            "deny",
        )
        self.assertEqual(
            pre_edit_decision(
                policy, idle, None, "CLAUDE.md", path_exists=True, extra_protected=["CLAUDE.md"]
            ).action,
            "deny",
        )
        self.assertEqual(
            pre_edit_decision(policy, idle, None, ".verify/REPORT.md", path_exists=False).action,
            "deny",
        )
        self.assertEqual(
            pre_edit_decision(policy, idle, None, "src/a.py", path_exists=True).action,
            "neutral",
        )
        idle_unlocked = TaskState(phase="idle", unlocked=True)
        self.assertEqual(
            pre_edit_decision(policy, idle_unlocked, None, "pyproject.toml", path_exists=True).action,
            "neutral",
        )

        # Execute Tier 1
        t1 = TaskState(phase="execute", tier=1, unlocked=False)
        self.assertEqual(
            pre_edit_decision(policy, t1, None, "pyproject.toml", path_exists=True).action,
            "deny",
        )
        self.assertEqual(
            pre_edit_decision(policy, t1, None, "src/anything.py", path_exists=False).action,
            "neutral",
        )

        # Execute Tier 2
        t2 = TaskState(phase="execute", tier=2, spec="docs/specs/a.md", unlocked=False)
        self.assertEqual(
            pre_edit_decision(policy, t2, spec, "docs/specs/a.md", path_exists=True).action,
            "deny",
        )
        self.assertEqual(
            pre_edit_decision(policy, t2, spec, "src/a.py", path_exists=True).action,
            "neutral",
        )
        # Existing file missing -> requires +glob
        self.assertEqual(
            pre_edit_decision(policy, t2, spec, "src/a.py", path_exists=False).action,
            "deny",
        )
        self.assertEqual(
            pre_edit_decision(policy, t2, spec, "tests/test_a.py", path_exists=False).action,
            "neutral",
        )
        self.assertEqual(
            pre_edit_decision(policy, t2, spec, "src/other.py", path_exists=True).action,
            "deny",
        )

        # Review phase
        rev = TaskState(phase="review", tier=2, spec="docs/specs/a.md", unlocked=True)
        self.assertEqual(
            pre_edit_decision(policy, rev, spec, ".verify/REVIEW.md", path_exists=False).action,
            "neutral",
        )
        self.assertEqual(
            pre_edit_decision(policy, rev, spec, "src/a.py", path_exists=True).action,
            "deny",
        )
        self.assertEqual(
            pre_edit_decision(policy, rev, spec, ".verify/REPORT.md", path_exists=True).action,
            "deny",
        )


if __name__ == "__main__":
    unittest.main()
