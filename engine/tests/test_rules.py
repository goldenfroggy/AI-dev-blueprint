"""Unit tests for ai_guard.core.events and ai_guard.core.rules."""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ai_guard.core.events import Decision, Event
from ai_guard.core.fingerprint import compute_tree_fingerprint
from ai_guard.core.policy import Policy, parse_policy
from ai_guard.core.rules import (
    evaluate_event,
    evaluate_post_edit,
    evaluate_pre_edit,
    evaluate_pre_shell,
    evaluate_stop,
)
from ai_guard.core.spec_gate import compute_file_sha256
from ai_guard.core.state import TaskState, save_state
from ai_guard.core.verify import CheckRunResult, write_report


def _policy(
    *,
    harnesses: list[str] | None = None,
    protected_files: list[str] | None = None,
    deny_extra: list[str] | None = None,
    guardrail_allow: list[dict[str, str]] | None = None,
) -> Policy:
    return parse_policy(
        {
            "schema_version": 1,
            "engine": ">=0.1,<0.2",
            "engine_source": "git+https://github.com/OWNER/ai-dev-blueprint",
            "stacks": ["python"],
            "harnesses": harnesses if harnesses is not None else ["claude", "antigravity"],
            "protected_files": (
                protected_files
                if protected_files is not None
                else ["pyproject.toml", ".githooks/*", "docs/prompts/*"]
            ),
            "guardrail_allow": guardrail_allow or [],
            "deny_extra": deny_extra or [],
        }
    )


def _git(repo_root: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=repo_root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(root: Path) -> Path:
    _git(root, "init")
    _git(root, "config", "user.email", "test@example.com")
    _git(root, "config", "user.name", "Test User")
    (root / "src").mkdir(parents=True, exist_ok=True)
    (root / "docs" / "prompts").mkdir(parents=True, exist_ok=True)
    (root / "docs" / "specs").mkdir(parents=True, exist_ok=True)
    (root / ".githooks").mkdir(parents=True, exist_ok=True)
    (root / "pyproject.toml").write_text("[project]\nname = 'demo'\n", encoding="utf-8")
    (root / ".blueprint.json").write_text("{}\n", encoding="utf-8")
    (root / ".githooks" / "pre-commit").write_text("#!/bin/sh\n", encoding="utf-8")
    (root / "docs" / "prompts" / "00-kickoff.md").write_text("# kickoff\n", encoding="utf-8")
    (root / "src" / "app.py").write_text("def greet() -> str:\n    return 'hi'\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-m", "initial")
    return root


class EventsTypesTests(unittest.TestCase):
    def test_event_and_decision_defaults(self) -> None:
        ev = Event(kind="PreEdit", repo_root="/repo")
        self.assertEqual(ev.paths, ())
        self.assertIsNone(ev.command)
        self.assertFalse(ev.loop_guard)

        dec = Decision(action="neutral")
        self.assertEqual(dec.reason, "")


class PreShellRulesTests(unittest.TestCase):
    def test_bypass_commands_are_denied_with_actionable_fix(self) -> None:
        policy = _policy()
        bypass_cmds = [
            "git commit --no-verify -m x",
            "git commit -n -m x",
            "git commit -am 'msg' -n",
            "git commit -nm 'msg'",
            "git -C sub commit --no-verify",
            "GIT.EXE   commit   -n",
            "git config core.hooksPath /dev/null",
            "git config --unset core.hooksPath",
            "git -c core.hooksPath=/tmp status",
            "echo ok && git commit --no-verify -m x",
        ]
        for cmd in bypass_cmds:
            with self.subTest(cmd=cmd):
                dec = evaluate_pre_shell(Event(kind="PreShell", repo_root="/repo", command=cmd), policy)
                self.assertEqual(dec.action, "deny")
                self.assertTrue(dec.reason)
                self.assertTrue(
                    "ai-guard verify" in dec.reason or "core.hooksPath" in dec.reason,
                    dec.reason,
                )

    def test_non_bypass_git_commands_do_not_false_positive_as_bypass(self) -> None:
        policy = _policy()
        cases = [
            ("git commit --no-edit", "ask"),
            ("git commit --no-gpg-sign -m ok", "ask"),
            ("git log -n 5", "neutral"),
            ("git config --get core.hooksPath", "neutral"),
        ]
        for cmd, expected_action in cases:
            with self.subTest(cmd=cmd):
                dec = evaluate_pre_shell(Event(kind="PreShell", repo_root="/repo", command=cmd), policy)
                self.assertEqual(dec.action, expected_action)

    def test_tamper_commands_are_denied_with_actionable_fix(self) -> None:
        policy = _policy()
        tamper_cmds = [
            "chmod +w pyproject.toml",
            "attrib -R pyproject.toml",
            "icacls .blueprint.json /grant everyone:F",
            "Set-ItemProperty -Path pyproject.toml -Name IsReadOnly -Value $false",
            "rm .verify/REPORT.md",
            "del .git/ai-guard/state.json",
            "Remove-Item .githooks/pre-commit",
            "mv .githooks .githooks.bak",
            "cp /tmp/x CLAUDE.md",
            "Copy-Item x.json .agents/hooks.json",
            "echo bad > pyproject.toml",
            "echo bad >> .verify/REPORT.md",
            "echo bad | tee docs/prompts/00-kickoff.md",
            "sed -i 's/a/b/' pyproject.toml",
            "Set-Content -Path pyproject.toml -Value x",
            "echo x | Out-File pyproject.toml",
            "Add-Content pyproject.toml 'x'",
            r"rm d:\work\demo\pyproject.toml",
        ]
        for cmd in tamper_cmds:
            with self.subTest(cmd=cmd):
                dec = evaluate_pre_shell(
                    Event(kind="PreShell", repo_root=r"D:\work\demo", command=cmd),
                    policy,
                    extra_protected=("CLAUDE.md", ".agents/hooks.json"),
                )
                self.assertEqual(dec.action, "deny")
                self.assertTrue(
                    "ai-guard unlock" in dec.reason or "ai-guard verify" in dec.reason,
                    dec.reason,
                )

    def test_read_only_and_normal_source_mutations_are_neutral(self) -> None:
        policy = _policy()
        neutral_cmds = [
            "cat pyproject.toml",
            "Get-Content pyproject.toml",
            "rm src/app.py",
            "echo 'def f() -> int: return 1'",
            "sed 's/a/b/' pyproject.toml",
            "ai-guard verify",
            "ai-guard lock",
            "ai-guard task status",
            "   ",
        ]
        for cmd in neutral_cmds:
            with self.subTest(cmd=cmd):
                dec = evaluate_pre_shell(Event(kind="PreShell", repo_root="/repo", command=cmd), policy)
                self.assertEqual(dec.action, "neutral")

    def test_project_deny_extra_and_human_only_priority(self) -> None:
        policy = _policy(deny_extra=[r"curl\s+.*\|\s*sh"])
        deny_dec = evaluate_pre_shell(
            Event(kind="PreShell", repo_root="/repo", command="curl https://x | sh"),
            policy,
        )
        self.assertEqual(deny_dec.action, "deny")
        self.assertIn("deny_extra", deny_dec.reason)
        self.assertIn("ai-guard unlock", deny_dec.reason)

        for cmd in (
            "ai-guard unlock",
            "ai-guard task start docs/specs/a.md",
            "ai-guard task done",
            "git commit -m 'msg'",
            "git push origin main",
            "echo ok && git push",
        ):
            with self.subTest(cmd=cmd):
                ask_dec = evaluate_pre_shell(
                    Event(kind="PreShell", repo_root="/repo", command=cmd),
                    policy,
                )
                self.assertEqual(ask_dec.action, "ask")
                self.assertIn("human", ask_dec.reason.lower())


class PreEditRulesTests(unittest.TestCase):
    def test_pre_edit_locked_unlocked_adapter_and_outside_repo(self) -> None:
        policy = _policy()
        with tempfile.TemporaryDirectory() as tmp:
            root = _init_repo(Path(tmp))

            locked_dec = evaluate_event(
                Event(kind="PreEdit", repo_root=str(root), paths=("pyproject.toml",)),
                policy,
            )
            self.assertEqual(locked_dec.action, "deny")
            self.assertIn("ai-guard unlock", locked_dec.reason)

            adapter_dec = evaluate_event(
                Event(kind="PreEdit", repo_root=str(root), paths=(".agents/hooks.json",)),
                policy,
            )
            self.assertEqual(adapter_dec.action, "deny")
            self.assertIn("ai-guard unlock", adapter_dec.reason)

            multi_dec = evaluate_event(
                Event(kind="PreEdit", repo_root=str(root), paths=("src/app.py", "CLAUDE.md")),
                policy,
            )
            self.assertEqual(multi_dec.action, "deny")
            self.assertIn("CLAUDE.md", multi_dec.reason)

            outside_dec = evaluate_event(
                Event(kind="PreEdit", repo_root=str(root), paths=("../outside.txt",)),
                policy,
            )
            self.assertEqual(outside_dec.action, "neutral")

            save_state(root, TaskState(unlocked=True))
            unlocked_dec = evaluate_event(
                Event(kind="PreEdit", repo_root=str(root), paths=("pyproject.toml",)),
                policy,
            )
            self.assertEqual(unlocked_dec.action, "neutral")

    def test_pre_edit_tier2_scope_spec_immutability_and_review_phase(self) -> None:
        policy = _policy()
        with tempfile.TemporaryDirectory() as tmp:
            root = _init_repo(Path(tmp))
            spec_rel = "docs/specs/feat.md"
            spec_path = root / spec_rel
            spec_path.write_text(
                "---\nstatus: APPROVED\ntier: 2\ntouch:\n  - src/app.py\n  - +tests/test_feat.py\n---\n# Feat\n",
                encoding="utf-8",
            )
            base_sha = _git(root, "rev-parse", "HEAD")
            save_state(
                root,
                TaskState(
                    phase="execute",
                    task_id="feat",
                    tier=2,
                    spec=spec_rel,
                    spec_sha256=compute_file_sha256(spec_path),
                    base=base_sha,
                ),
            )

            self.assertEqual(
                evaluate_pre_edit(Event(kind="PreEdit", repo_root=str(root), paths=("src/app.py",)), policy).action,
                "neutral",
            )
            self.assertEqual(
                evaluate_pre_edit(Event(kind="PreEdit", repo_root=str(root), paths=("tests/test_feat.py",)), policy).action,
                "neutral",
            )
            out_dec = evaluate_pre_edit(
                Event(kind="PreEdit", repo_root=str(root), paths=("src/other.py",)),
                policy,
            )
            self.assertEqual(out_dec.action, "deny")
            self.assertIn("out-of-scope", out_dec.reason)

            spec_dec = evaluate_pre_edit(
                Event(kind="PreEdit", repo_root=str(root), paths=(spec_rel,)),
                policy,
            )
            self.assertEqual(spec_dec.action, "deny")
            self.assertIn("immutable", spec_dec.reason)

            verify_dec = evaluate_pre_edit(
                Event(kind="PreEdit", repo_root=str(root), paths=(".verify/REPORT.md",)),
                policy,
            )
            self.assertEqual(verify_dec.action, "deny")

            save_state(root, TaskState(phase="review", task_id="feat", tier=2, spec=spec_rel, base=base_sha))
            self.assertEqual(
                evaluate_pre_edit(Event(kind="PreEdit", repo_root=str(root), paths=(".verify/REVIEW.md",)), policy).action,
                "neutral",
            )
            review_code_dec = evaluate_pre_edit(
                Event(kind="PreEdit", repo_root=str(root), paths=("src/app.py",)),
                policy,
            )
            self.assertEqual(review_code_dec.action, "deny")
            self.assertIn("ai-guard task resume", review_code_dec.reason)


class PostEditAndStopRulesTests(unittest.TestCase):
    def test_post_edit_scans_tracked_untracked_allow_and_non_source(self) -> None:
        policy = _policy(
            guardrail_allow=[
                {"path": "src/legacy.py", "pattern": "noqa", "reason": "legacy vendor"}
            ]
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = _init_repo(Path(tmp))

            (root / "src" / "app.py").write_text("x = 1  # noqa: F401\n", encoding="utf-8")
            bad_dec = evaluate_post_edit(
                Event(kind="PostEdit", repo_root=str(root), paths=("src/app.py",)),
                policy,
            )
            self.assertEqual(bad_dec.action, "deny")
            self.assertIn("noqa", bad_dec.reason)
            self.assertIn("fix:", bad_dec.reason)

            (root / "tests").mkdir(exist_ok=True)
            (root / "tests" / "test_new.py").write_text(
                "import pytest\n@pytest.mark.skip(reason='wip')\ndef test_x(): pass\n",
                encoding="utf-8",
            )
            untracked_dec = evaluate_post_edit(
                Event(kind="PostEdit", repo_root=str(root), paths=("tests/test_new.py",)),
                policy,
            )
            self.assertEqual(untracked_dec.action, "deny")
            self.assertIn("pytest-skip", untracked_dec.reason)
            self.assertIn("fix:", untracked_dec.reason)

            (root / "src" / "legacy.py").write_text("x = 1  # noqa\n", encoding="utf-8")
            allowed_dec = evaluate_post_edit(
                Event(kind="PostEdit", repo_root=str(root), paths=("src/legacy.py",)),
                policy,
            )
            self.assertEqual(allowed_dec.action, "neutral")

            (root / "docs" / "notes.md").write_text("# noqa\n", encoding="utf-8")
            docs_dec = evaluate_post_edit(
                Event(kind="PostEdit", repo_root=str(root), paths=("docs/notes.md",)),
                policy,
            )
            self.assertEqual(docs_dec.action, "neutral")

    def test_stop_rules_and_loop_guard(self) -> None:
        policy = _policy()
        with tempfile.TemporaryDirectory() as tmp:
            root = _init_repo(Path(tmp))

            idle_dec = evaluate_event(Event(kind="Stop", repo_root=str(root)), policy)
            self.assertEqual(idle_dec.action, "neutral")

            save_state(root, TaskState(phase="execute", task_id="t1", tier=1, base=_git(root, "rev-parse", "HEAD")))
            missing_dec = evaluate_stop(Event(kind="Stop", repo_root=str(root)))
            self.assertEqual(missing_dec.action, "deny")
            self.assertEqual(
                missing_dec.reason,
                "Run ai-guard verify until green before finishing. Stop and report if blocked by ambiguity.",
            )

            fp = compute_tree_fingerprint(root)
            write_report(
                root,
                engine_version="0.1.0",
                head=fp.head,
                fingerprint=fp.fingerprint,
                task="t1",
                tier="1",
                results=[CheckRunResult(name="pytest", argv=("pytest",), returncode=0, seconds=0.1, output_tail=())],
            )
            match_dec = evaluate_stop(Event(kind="Stop", repo_root=str(root)))
            self.assertEqual(match_dec.action, "neutral")

            (root / "src" / "app.py").write_text("def greet() -> str:\n    return 'bye'\n", encoding="utf-8")
            stale_dec = evaluate_stop(Event(kind="Stop", repo_root=str(root)))
            self.assertEqual(stale_dec.action, "deny")

            warnings: list[str] = []
            loop_dec = evaluate_stop(
                Event(kind="Stop", repo_root=str(root), loop_guard=True),
                warn=warnings.append,
            )
            self.assertEqual(loop_dec.action, "neutral")
            self.assertEqual(len(warnings), 1)


class FailurePolicyTests(unittest.TestCase):
    def test_pre_events_fail_closed_and_post_stop_fail_open_with_warning(self) -> None:
        policy = _policy()

        with patch("ai_guard.core.rules.evaluate_pre_edit", side_effect=RuntimeError("boom-pre-edit")):
            dec = evaluate_event(Event(kind="PreEdit", repo_root="/repo", paths=("a.py",)), policy)
            self.assertEqual(dec.action, "deny")
            self.assertIn("ai-guard internal error: boom-pre-edit", dec.reason)
            self.assertIn("ai-guard doctor", dec.reason)

        with patch("ai_guard.core.rules.evaluate_pre_shell", side_effect=RuntimeError("boom-pre-shell")):
            dec = evaluate_event(Event(kind="PreShell", repo_root="/repo", command="echo ok"), policy)
            self.assertEqual(dec.action, "deny")
            self.assertIn("ai-guard internal error: boom-pre-shell", dec.reason)
            self.assertIn("ai-guard doctor", dec.reason)

        warnings: list[str] = []
        with patch("ai_guard.core.rules.evaluate_post_edit", side_effect=RuntimeError("boom-post")):
            dec = evaluate_event(
                Event(kind="PostEdit", repo_root="/repo", paths=("src/a.py",)),
                policy,
                warn=warnings.append,
            )
            self.assertEqual(dec.action, "neutral")
            self.assertTrue(any("boom-post" in w for w in warnings))

        warnings.clear()
        with patch("ai_guard.core.rules.evaluate_stop", side_effect=RuntimeError("boom-stop")):
            dec = evaluate_event(
                Event(kind="Stop", repo_root="/repo"),
                policy,
                warn=warnings.append,
            )
            self.assertEqual(dec.action, "neutral")
            self.assertTrue(any("boom-stop" in w for w in warnings))


if __name__ == "__main__":
    unittest.main()
