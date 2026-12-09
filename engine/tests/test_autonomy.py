"""Unit tests for ai_guard.core.autonomy and autonomous state persistence."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from ai_guard.core.autonomy import (
    AUTONOMY_DISABLED_MESSAGE,
    append_auto_log,
    auto_log_path,
    auto_next,
    auto_resume,
    auto_review,
    auto_ship,
    auto_start,
    auto_status,
    auto_stop,
    check_run_budget,
    check_task_budget,
    find_cross_vendor_reviewer,
    find_protected_touch_overlaps,
    globs_overlap,
    park_task_stuck,
    parse_reviewer_stdout,
)
from ai_guard.core.backlog import BacklogError
from ai_guard.core.ci_review import RemoteProbeError, verify_autonomous_pr
from ai_guard.core.events import Event
from ai_guard.core.fingerprint import compute_range_fingerprint, compute_tree_fingerprint
from ai_guard.core.gitutil import ZERO_SHA, add_worktree, get_head_sha
from ai_guard.core.guardrails import check_pre_push, has_blocking_findings
from ai_guard.core.policy import Policy, parse_policy
from ai_guard.core.review import (
    ReviewError,
    check_review_gate,
    read_review_verdict,
    review_bundle_path,
    review_path,
)
from ai_guard.core.rules import evaluate_pre_edit
from ai_guard.core.spec_gate import TouchRule
from ai_guard.core.state import (
    AutoState,
    AutoTaskRecord,
    StateError,
    TaskState,
    auto_state_path,
    auto_stop_path,
    clear_auto_stop,
    is_auto_stop_set,
    load_auto_state,
    load_state,
    read_auto_stop_reason,
    save_auto_state,
    save_state,
    write_auto_stop,
)
from ai_guard.core.verify import CheckRunResult, write_report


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
    (root / "README.md").write_text("init\n", encoding="utf-8")
    _run_git(root, "add", "README.md")
    _run_git(root, "commit", "-m", "initial")


def _make_writable_tree(root: Path) -> None:
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            try:
                os.chmod(Path(dirpath) / name, 0o644)
            except OSError:
                pass


def _write_spec(
    root: Path,
    rel_path: str,
    *,
    status: str = "APPROVED",
    touch: list[str] | None = None,
) -> Path:
    full = root / rel_path
    full.parent.mkdir(parents=True, exist_ok=True)
    touch_lines = "\n".join(f"  - {item}" for item in (touch or ["src/app.py"]))
    full.write_text(
        f"---\nstatus: {status}\ntier: 2\ntouch:\n{touch_lines}\n---\n# Spec\n",
        encoding="utf-8",
    )
    return full


def _make_policy(
    *,
    enabled: bool = True,
    backlog: str = "docs/BACKLOG.md",
    executor: str | None = "anthropic/claude-sonnet-4",
    reviewers: dict[str, list[str]] | None = None,
    review_gates: list[str] | None = None,
    harnesses: list[str] | None = None,
    protected_files: list[str] | None = None,
    budgets: dict[str, int] | None = None,
    merge: str = "manual",
    pr_comment: bool = True,
    issue_on_stuck: bool = False,
) -> Policy:
    autonomy_block: dict[str, object] = {
        "enabled": enabled,
        "backlog": backlog,
        "merge": merge,
        "executor": executor,
        "review_gates": review_gates if review_gates is not None else ["local"],
        "reviewers": (
            reviewers
            if reviewers is not None
            else {"openai/gpt-5": ["codex", "exec"]}
        ),
        "budgets": budgets
        if budgets is not None
        else {
            "max_run_tasks": 4,
            "max_run_consecutive_failures": 2,
        },
        "notifications": {"pr_comment": pr_comment, "issue_on_stuck": issue_on_stuck},
    }
    return parse_policy(
        {
            "schema_version": 1,
            "engine": ">=0.1.6,<0.2",
            "engine_source": "git+https://github.com/OWNER/ai-dev-blueprint",
            "stacks": ["python"],
            "harnesses": harnesses if harnesses is not None else ["claude"],
            "protected_files": (
                protected_files
                if protected_files is not None
                else [".blueprint.json", "pyproject.toml", ".github/workflows/*"]
            ),
            "autonomy": autonomy_block,
        }
    )


class AutoStatePersistenceTests(unittest.TestCase):
    def test_auto_state_roundtrip_defaults_and_stop_sentinel(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            _init_repo(root)

            self.assertEqual(load_auto_state(root), AutoState())
            self.assertFalse(is_auto_stop_set(root))
            self.assertIsNone(read_auto_stop_reason(root))

            state = AutoState(
                schema=1,
                active=True,
                stopped=False,
                run_id="run-001",
                run_started="2026-12-08T12:00:00+00:00",
                executor="anthropic/claude-sonnet-4",
                run_tasks_completed=1,
                run_consecutive_failures=0,
                active_task_id="20261208-1205-feat",
                active_spec="docs/specs/feat.md",
                active_worktree=str(root.parent / "wt"),
                active_branch="ai/20261208-1205-feat",
                tasks={
                    "docs/specs/done.md": AutoTaskRecord(
                        status="done",
                        task_id="20261208-1201-done",
                        branch="ai/20261208-1201-done",
                        iterations=2,
                        tokens_reported=1234,
                        pr_url="https://github.com/OWNER/REPO/pull/1",
                    ),
                    "docs/specs/feat.md": AutoTaskRecord(
                        status="in_progress",
                        task_id="20261208-1205-feat",
                        iterations=1,
                    ),
                },
            )
            saved = save_auto_state(root, state)
            self.assertEqual(saved, auto_state_path(root))
            self.assertEqual(load_auto_state(root), state)

            stop_file = write_auto_stop(
                root, "pause requested", timestamp="2026-12-08T12:10:00+00:00"
            )
            self.assertEqual(stop_file, auto_stop_path(root))
            self.assertTrue(is_auto_stop_set(root))
            self.assertEqual(
                read_auto_stop_reason(root),
                "2026-12-08T12:10:00+00:00 pause requested",
            )
            self.assertTrue(clear_auto_stop(root))
            self.assertFalse(clear_auto_stop(root))
            self.assertFalse(is_auto_stop_set(root))

    def test_auto_state_and_log_resolve_across_linked_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            main_root = base / "repo"
            main_root.mkdir()
            _init_repo(main_root)

            head_sha = get_head_sha(main_root)
            assert head_sha is not None
            wt_root = add_worktree(
                main_root,
                base / "repo-worktrees" / "t1",
                "ai/t1",
                head_sha,
            ).resolve()

            save_auto_state(wt_root, AutoState(active=True, run_id="r-shared"))
            self.assertEqual(auto_state_path(wt_root), auto_state_path(main_root))
            self.assertEqual(auto_stop_path(wt_root), auto_stop_path(main_root))
            self.assertEqual(load_auto_state(main_root).run_id, "r-shared")

            log_path = append_auto_log(
                wt_root,
                run_id="r-shared",
                event="test_event",
                spec="docs/specs/a.md",
                task_id="t1",
                detail="ok",
                tokens=42,
            )
            self.assertEqual(log_path, auto_log_path(main_root, "r-shared"))
            self.assertEqual(
                log_path,
                main_root / ".verify" / "auto" / "run-r-shared.jsonl",
            )
            lines = log_path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 1)
            parsed = json.loads(lines[0])
            self.assertEqual(parsed["event"], "test_event")
            self.assertEqual(parsed["tokens"], 42)

    def test_corrupt_auto_state_raises_state_error_with_fix_hint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            _init_repo(root)
            apath = auto_state_path(root)
            apath.parent.mkdir(parents=True, exist_ok=True)

            bad_payloads = [
                "{bad json",
                json.dumps([1, 2]),
                json.dumps({"schema": 2}),
                json.dumps({"schema": True}),
                json.dumps({"schema": 1, "active": "yes"}),
                json.dumps({"schema": 1, "stopped": 1}),
                json.dumps({"schema": 1, "run_tasks_completed": -1}),
                json.dumps({"schema": 1, "run_tasks_completed": True}),
                json.dumps({"schema": 1, "run_id": 123}),
                json.dumps({"schema": 1, "tasks": []}),
                json.dumps({"schema": 1, "tasks": {"docs/specs/a.md": {"status": "bogus"}}}),
                json.dumps(
                    {
                        "schema": 1,
                        "tasks": {"docs/specs/a.md": {"status": "stuck", "iterations": -2}},
                    }
                ),
            ]
            for payload in bad_payloads:
                with self.subTest(payload=payload):
                    apath.write_text(payload, encoding="utf-8")
                    with self.assertRaises(StateError) as ctx:
                        load_auto_state(root)
                    self.assertIn("ai-guard auto stop", str(ctx.exception))


class AutoCommandsTests(unittest.TestCase):
    def test_auto_status_works_when_disabled_and_merges_backlog_and_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            _init_repo(root)

            disabled_res = auto_status(root, _make_policy(enabled=False))
            self.assertTrue(disabled_res.passed)
            self.assertIn("enabled: false", disabled_res.message)
            self.assertIn("active: false", disabled_res.message)
            self.assertIn("kill_switch_file: absent", disabled_res.message)
            self.assertIn("backlog: docs/BACKLOG.md (missing)", disabled_res.message)

            (root / "docs").mkdir(parents=True)
            (root / "docs" / "BACKLOG.md").write_text(
                "- [x] docs/specs/done.md\n"
                "- [ ] docs/specs/stuck.md\n"
                "- [ ] docs/specs/pending.md\n",
                encoding="utf-8",
            )
            save_auto_state(
                root,
                AutoState(
                    active=True,
                    run_id="r42",
                    run_tasks_completed=1,
                    run_consecutive_failures=1,
                    active_spec="docs/specs/stuck.md",
                    active_worktree=str(root.parent / "wt-stuck"),
                    active_branch="ai/t-stuck",
                    tasks={
                        "docs/specs/stuck.md": AutoTaskRecord(
                            status="stuck",
                            reason="review failed twice",
                        ),
                        "docs/specs/removed.md": AutoTaskRecord(status="needs_human"),
                    },
                ),
            )

            enabled_res = auto_status(root, _make_policy(enabled=True))
            self.assertTrue(enabled_res.passed)
            self.assertIn("enabled: true", enabled_res.message)
            self.assertIn("run_id: r42", enabled_res.message)
            self.assertIn("run_tasks_completed: 1/4", enabled_res.message)
            self.assertIn("run_consecutive_failures: 1/2", enabled_res.message)
            self.assertIn("- docs/specs/done.md: done (checked)", enabled_res.message)
            self.assertIn("- docs/specs/stuck.md: stuck (review failed twice)", enabled_res.message)
            self.assertIn("- docs/specs/pending.md: pending", enabled_res.message)
            self.assertIn("- docs/specs/removed.md: needs_human [not in backlog]", enabled_res.message)

            (root / "docs" / "BACKLOG.md").write_text("- [?] docs/specs/bad.md\n", encoding="utf-8")
            warn_res = auto_status(root, _make_policy(enabled=True))
            self.assertTrue(warn_res.passed)
            self.assertTrue(any("warning:" in w for w in warn_res.warnings))

    def test_auto_stop_creates_kill_switch_preserves_state_and_recovers_corrupt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            _init_repo(root)

            # Works even when auto-state.json does not exist yet
            res1 = auto_stop(root, reason="manual halt")
            self.assertTrue(res1.passed)
            self.assertTrue(is_auto_stop_set(root))
            self.assertIn("manual halt", read_auto_stop_reason(root) or "")
            loaded1 = load_auto_state(root)
            self.assertFalse(loaded1.active)
            self.assertTrue(loaded1.stopped)
            self.assertEqual(loaded1.stop_reason, "manual halt")
            self.assertTrue(auto_log_path(root, None).is_file())

            # Preserves existing tasks/worktree metadata on stop
            clear_auto_stop(root)
            save_auto_state(
                root,
                AutoState(
                    active=True,
                    run_id="r9",
                    active_spec="docs/specs/a.md",
                    active_worktree="/tmp/wt",
                    active_branch="ai/t9",
                    tasks={"docs/specs/a.md": AutoTaskRecord(status="in_progress")},
                ),
            )
            res2 = auto_stop(root)
            self.assertTrue(res2.passed)
            loaded2 = load_auto_state(root)
            self.assertFalse(loaded2.active)
            self.assertTrue(loaded2.stopped)
            self.assertEqual(loaded2.active_worktree, "/tmp/wt")
            self.assertEqual(loaded2.active_branch, "ai/t9")
            self.assertIn("docs/specs/a.md", loaded2.tasks)

            # Corrupt auto-state.json is recovered safely by auto_stop
            auto_state_path(root).write_text("{broken", encoding="utf-8")
            res3 = auto_stop(root, reason="reset corrupt")
            self.assertTrue(res3.passed)
            self.assertTrue(any("corrupt" in w for w in res3.warnings))
            self.assertTrue(load_auto_state(root).stopped)

    def test_auto_resume_requires_enabled_and_state_and_resets_stuck_spec(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            _init_repo(root)

            disabled = auto_resume(root, _make_policy(enabled=False))
            self.assertFalse(disabled.passed)
            self.assertEqual(disabled.message, AUTONOMY_DISABLED_MESSAGE)

            enabled_policy = _make_policy(enabled=True)
            no_state = auto_resume(root, enabled_policy)
            self.assertFalse(no_state.passed)
            self.assertIn("ai-guard auto start", no_state.message)

            save_auto_state(
                root,
                AutoState(
                    active=False,
                    stopped=True,
                    stop_reason="budget",
                    run_id="r5",
                    run_consecutive_failures=2,
                    tasks={
                        "docs/specs/stuck.md": AutoTaskRecord(
                            status="stuck",
                            iterations=4,
                            consecutive_failures=3,
                            reason="review failed",
                        ),
                        "docs/specs/done.md": AutoTaskRecord(status="done"),
                    },
                ),
            )
            write_auto_stop(root, "budget")

            bad_spec = auto_resume(root, enabled_policy, spec="docs/specs/unknown.md")
            self.assertFalse(bad_spec.passed)
            self.assertIn("not tracked", bad_spec.message)

            done_spec = auto_resume(root, enabled_policy, spec="docs/specs/done.md")
            self.assertFalse(done_spec.passed)
            self.assertIn("cannot be reset", done_spec.message)

            resumed = auto_resume(root, enabled_policy, spec="docs/specs/stuck.md")
            self.assertTrue(resumed.passed)
            self.assertFalse(is_auto_stop_set(root))
            loaded = load_auto_state(root)
            self.assertTrue(loaded.active)
            self.assertFalse(loaded.stopped)
            self.assertIsNone(loaded.stop_reason)
            self.assertEqual(loaded.run_consecutive_failures, 0)
            stuck_rec = loaded.tasks["docs/specs/stuck.md"]
            self.assertEqual(stuck_rec.status, "pending")
            self.assertEqual(stuck_rec.iterations, 0)
            self.assertEqual(stuck_rec.consecutive_failures, 0)
            self.assertIsNone(stuck_rec.reason)

            # Plain resume without --spec also clears stop state
            auto_stop(root, reason="pause")
            plain_resume = auto_resume(root, enabled_policy)
            self.assertTrue(plain_resume.passed)
            self.assertFalse(is_auto_stop_set(root))
            self.assertTrue(load_auto_state(root).active)


class GlobOverlapTests(unittest.TestCase):
    def test_globs_overlap_and_protected_touch_detection(self) -> None:
        self.assertTrue(globs_overlap("pyproject.toml", "pyproject.toml"))
        self.assertTrue(globs_overlap("**", ".blueprint.json"))
        self.assertTrue(globs_overlap(".github/**", ".github/workflows/*"))
        self.assertTrue(globs_overlap("src/**", "src/**/*.csproj"))
        self.assertTrue(globs_overlap("docs/prompts/*.md", "docs/prompts/02-*"))
        self.assertTrue(globs_overlap("CLAUDE.md", "CLAUDE.md"))
        self.assertTrue(globs_overlap(".claude/**", ".claude/settings.json"))

        self.assertFalse(globs_overlap("src/app.py", "src/**/*.csproj"))
        self.assertFalse(globs_overlap("src/*.py", "src/*.ts"))
        self.assertFalse(globs_overlap("src/**", ".blueprint.json"))
        self.assertFalse(globs_overlap("tests/test_feat.py", ".github/workflows/*"))

        rules = (
            TouchRule(pattern="src/app.py", allow_create=False, raw="src/app.py"),
            TouchRule(pattern=".github/**", allow_create=True, raw="+.github/**"),
            TouchRule(pattern="CLAUDE.md", allow_create=False, raw="CLAUDE.md"),
        )
        overlaps = find_protected_touch_overlaps(
            rules,
            (".blueprint.json", ".github/workflows/*", "CLAUDE.md"),
        )
        self.assertEqual(
            overlaps,
            (
                ("+.github/**", ".github/workflows/*"),
                ("CLAUDE.md", "CLAUDE.md"),
            ),
        )


def _patch_healthy_remote() -> contextlib.ExitStack:
    stack = contextlib.ExitStack()
    stack.enter_context(
        mock.patch(
            "ai_guard.core.ci_review.check_github_base_protection",
            return_value=(True, "ok", None),
        )
    )
    stack.enter_context(
        mock.patch(
            "ai_guard.core.ci_review.check_remote_autonomy_pause",
            return_value=(False, None, None),
        )
    )
    return stack


class AutoStartAndNextTests(unittest.TestCase):
    def test_auto_start_preconditions_and_history_preservation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, _patch_healthy_remote():
            base = Path(tmp).resolve()
            root = base / "repo"
            root.mkdir()
            _init_repo(root)

            disabled = auto_start(root, _make_policy(enabled=False))
            self.assertFalse(disabled.passed)
            self.assertEqual(disabled.message, AUTONOMY_DISABLED_MESSAGE)

            policy = _make_policy(enabled=True)
            # Missing backlog propagates BacklogError -> CLI exit 3
            with self.assertRaises(BacklogError):
                auto_start(root, policy)

            (root / "docs").mkdir(parents=True)
            (root / "docs" / "BACKLOG.md").write_text("- [ ] docs/specs/a.md\n", encoding="utf-8")
            (root / ".blueprint.json").write_text("{}\n", encoding="utf-8")
            _run_git(root, "add", "docs/BACKLOG.md", ".blueprint.json")
            _run_git(root, "commit", "-m", "add backlog")

            # Dirty working tree fails
            (root / "dirty.txt").write_text("x\n", encoding="utf-8")
            dirty_res = auto_start(root, policy)
            self.assertFalse(dirty_res.passed)
            self.assertIn("fix:", dirty_res.message)
            (root / "dirty.txt").unlink()

            # Missing executor fails
            no_exec_policy = _make_policy(enabled=True, executor=None)
            no_exec_res = auto_start(root, no_exec_policy)
            self.assertFalse(no_exec_res.passed)
            self.assertIn("--executor", no_exec_res.message)

            # Local gate requires cross-vendor reviewer
            same_vendor_policy = _make_policy(
                enabled=True,
                executor="anthropic/claude-sonnet-4",
                reviewers={"anthropic/claude-opus-4": ["claude", "-p"]},
                review_gates=["local"],
            )
            self.assertIsNone(find_cross_vendor_reviewer(same_vendor_policy, "anthropic/claude-sonnet-4"))
            same_vendor_res = auto_start(root, same_vendor_policy)
            self.assertFalse(same_vendor_res.passed)
            self.assertIn("cross-vendor reviewer", same_vendor_res.message)
            self.assertIn("fix:", same_vendor_res.message)

            # CI-only gate succeeds with empty reviewers
            ci_only_policy = _make_policy(
                enabled=True,
                executor="anthropic/claude-sonnet-4",
                reviewers={},
                review_gates=["ci"],
            )
            ci_res = auto_start(root, ci_only_policy, now=datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc))
            self.assertTrue(ci_res.passed)
            auto_stop(root, reason="reset")

            # Linked worktree rejected
            head_sha = get_head_sha(root)
            assert head_sha is not None
            wt_root = add_worktree(root, base / "wt-check", "ai/check", head_sha)
            wt_res = auto_start(wt_root, policy)
            self.assertFalse(wt_res.passed)
            self.assertIn("linked worktree", wt_res.message)
            self.assertIn("fix:", wt_res.message)

            # Preserves prior task history and clears AUTO_STOP
            save_auto_state(
                root,
                AutoState(
                    active=False,
                    stopped=True,
                    stop_reason="old",
                    run_id="20261208-120000",
                    tasks={"docs/specs/prev.md": AutoTaskRecord(status="done")},
                ),
            )
            write_auto_stop(root, "old")
            started = auto_start(
                root,
                policy,
                executor="openai/gpt-5",
                now=datetime(2026, 12, 8, 13, 0, tzinfo=timezone.utc),
            )
            # openai/gpt-5 has only openai/gpt-5 reviewer -> fails cross-vendor check
            self.assertFalse(started.passed)
            self.assertIn("cross-vendor", started.message)

            started_ok = auto_start(
                root,
                policy,
                executor="anthropic/claude-sonnet-4",
                now=datetime(2026, 12, 8, 13, 0, tzinfo=timezone.utc),
            )
            self.assertTrue(started_ok.passed)
            self.assertFalse(is_auto_stop_set(root))
            loaded = load_auto_state(root)
            self.assertTrue(loaded.active)
            self.assertFalse(loaded.stopped)
            self.assertEqual(loaded.run_id, "20261208-130000")
            self.assertEqual(loaded.executor, "anthropic/claude-sonnet-4")
            self.assertIn("docs/specs/prev.md", loaded.tasks)
            self.assertTrue(auto_log_path(root, loaded.run_id).is_file())

            # Starting again while active fails
            dup_res = auto_start(root, policy)
            self.assertFalse(dup_res.passed)
            self.assertIn("already active", dup_res.message)

    def test_auto_next_worktree_dependencies_needs_human_and_completion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, _patch_healthy_remote():
            base = Path(tmp).resolve()
            root = base / "repo"
            root.mkdir()
            try:
                _init_repo(root)
                policy = _make_policy(enabled=True)

                disabled = auto_next(root, _make_policy(enabled=False))
                self.assertFalse(disabled.passed)
                self.assertEqual(disabled.message, AUTONOMY_DISABLED_MESSAGE)

                no_session = auto_next(root, policy)
                self.assertFalse(no_session.passed)
                self.assertIn("ai-guard auto start", no_session.message)

                # Create specs:
                # 1. draft.md -> DRAFT -> needs_human
                # 2. prot.md -> APPROVED but touches .github/** -> needs_human
                # 3. dep_target.md -> APPROVED depends on ready.md (not ready yet)
                # 4. ready.md -> APPROVED non-protected -> picked first!
                # 5. manual.md -> APPROVED NOT in BACKLOG.md -> ignored
                _write_spec(root, "docs/specs/draft.md", status="DRAFT", touch=["src/a.py"])
                _write_spec(root, "docs/specs/prot.md", status="APPROVED", touch=["+.github/**"])
                _write_spec(root, "docs/specs/adapter_prot.md", status="APPROVED", touch=[".claude/settings.json"])
                _write_spec(root, "docs/specs/dep_target.md", status="APPROVED", touch=["src/dep.py"])
                _write_spec(root, "docs/specs/ready.md", status="APPROVED", touch=["+src/ready.py"])
                _write_spec(root, "docs/specs/manual.md", status="APPROVED", touch=["src/manual.py"])
                (root / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
                (root / ".blueprint.json").write_text("{}\n", encoding="utf-8")
                (root / "docs" / "BACKLOG.md").write_text(
                    "- [ ] docs/specs/draft.md\n"
                    "- [ ] docs/specs/prot.md\n"
                    "- [ ] docs/specs/adapter_prot.md\n"
                    "- [ ] docs/specs/dep_target.md (depends: docs/specs/ready.md)\n"
                    "- [ ] docs/specs/ready.md\n",
                    encoding="utf-8",
                )
                _run_git(root, "add", "-A")
                _run_git(root, "commit", "-m", "add specs and backlog")

                t0 = datetime(2026, 12, 8, 14, 0, tzinfo=timezone.utc)
                start_res = auto_start(root, policy, now=t0)
                self.assertTrue(start_res.passed, start_res.message)

                next_res = auto_next(root, policy, now=t0)
                self.assertTrue(next_res.passed, next_res.message)
                self.assertIn("docs/specs/ready.md", next_res.message)
                self.assertIn("next: cd", next_res.message)

                loaded = load_auto_state(root)
                self.assertEqual(loaded.tasks["docs/specs/draft.md"].status, "needs_human")
                self.assertEqual(loaded.tasks["docs/specs/prot.md"].status, "needs_human")
                self.assertIn("protected", loaded.tasks["docs/specs/prot.md"].reason or "")
                self.assertEqual(loaded.tasks["docs/specs/adapter_prot.md"].status, "needs_human")
                self.assertEqual(loaded.active_spec, "docs/specs/ready.md")
                self.assertIsNotNone(loaded.active_worktree)
                wt_root = Path(loaded.active_worktree or "").resolve()
                self.assertTrue(wt_root.is_dir())
                self.assertEqual(wt_root.parent, base / "repo-worktrees")
                self.assertTrue((loaded.active_branch or "").startswith("ai/"))
                self.assertNotIn("docs/specs/manual.md", loaded.tasks)

                wt_state = load_state(wt_root)
                self.assertEqual(wt_state.phase, "execute")
                self.assertEqual(wt_state.tier, 2)
                self.assertTrue(wt_state.auto)
                self.assertTrue(wt_state.worktree)
                self.assertEqual(wt_state.worktree_branch, loaded.active_branch)

                # Active task already in progress blocks second auto_next
                dup_next = auto_next(root, policy, now=t0)
                self.assertFalse(dup_next.passed)
                self.assertIn("already in progress", dup_next.message)

                # Simulate ready.md completed -> dep_target.md becomes ready with -2 collision suffix if same timestamp
                tasks = dict(loaded.tasks)
                tasks["docs/specs/ready.md"] = replace(
                    tasks["docs/specs/ready.md"], status="done"
                )
                save_auto_state(
                    root,
                    replace(
                        loaded,
                        run_tasks_completed=1,
                        active_task_id=None,
                        active_spec=None,
                        active_worktree=None,
                        active_branch=None,
                        tasks=tasks,
                    ),
                )

                # Verify dep_target runs now
                next_dep = auto_next(root, policy, now=t0)
                self.assertTrue(next_dep.passed, next_dep.message)
                loaded2 = load_auto_state(root)
                self.assertEqual(loaded2.active_spec, "docs/specs/dep_target.md")

                # When all remaining items are needs_human, auto_next returns False with summary
                tasks2 = dict(loaded2.tasks)
                tasks2["docs/specs/dep_target.md"] = replace(
                    tasks2["docs/specs/dep_target.md"], status="done"
                )
                save_auto_state(
                    root,
                    replace(
                        loaded2,
                        run_tasks_completed=2,
                        active_task_id=None,
                        active_spec=None,
                        active_worktree=None,
                        active_branch=None,
                        tasks=tasks2,
                    ),
                )
                blocked_res = auto_next(root, policy, now=t0)
                self.assertFalse(blocked_res.passed)
                self.assertIn("needs_human", blocked_res.message)

                # Mark remaining done -> queue complete sets active=False
                tasks3 = dict(load_auto_state(root).tasks)
                for key in ("docs/specs/draft.md", "docs/specs/prot.md", "docs/specs/adapter_prot.md"):
                    tasks3[key] = AutoTaskRecord(status="done")
                save_auto_state(root, replace(load_auto_state(root), tasks=tasks3))
                done_res = auto_next(root, policy, now=t0)
                self.assertTrue(done_res.passed)
                self.assertIn("queue complete", done_res.message.lower())
                self.assertFalse(load_auto_state(root).active)
            finally:
                _make_writable_tree(base)

    def test_auto_next_branch_collision_suffix_and_run_budget_stop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, _patch_healthy_remote():
            base = Path(tmp).resolve()
            root = base / "repo"
            root.mkdir()
            try:
                _init_repo(root)
                _write_spec(root, "docs/specs/feat.md", status="APPROVED", touch=["src/a.py"])
                (root / ".blueprint.json").write_text("{}\n", encoding="utf-8")
                (root / "docs" / "BACKLOG.md").write_text("- [ ] docs/specs/feat.md\n", encoding="utf-8")
                _run_git(root, "add", "-A")
                _run_git(root, "commit", "-m", "init")

                t0 = datetime(2026, 12, 8, 15, 0, tzinfo=timezone.utc)
                _run_git(root, "branch", "ai/20261208-1500-feat")

                policy = _make_policy(
                    enabled=True,
                    budgets={
                        "max_run_tasks": 1,
                        "max_run_minutes": 10,
                        "max_run_consecutive_failures": 2,
                    },
                )
                self.assertTrue(auto_start(root, policy, now=t0).passed)
                res = auto_next(root, policy, now=t0)
                self.assertTrue(res.passed, res.message)
                loaded = load_auto_state(root)
                self.assertEqual(loaded.active_branch, "ai/20261208-1500-feat-2")

                # Finish task and hit max_run_tasks on next auto_next
                tasks = dict(loaded.tasks)
                tasks["docs/specs/feat.md"] = replace(tasks["docs/specs/feat.md"], status="done")
                save_auto_state(
                    root,
                    replace(
                        loaded,
                        run_tasks_completed=1,
                        active_task_id=None,
                        active_spec=None,
                        active_worktree=None,
                        active_branch=None,
                        tasks=tasks,
                    ),
                )
                budget_res = auto_next(root, policy, now=t0)
                self.assertFalse(budget_res.passed)
                self.assertIn("run task budget reached", budget_res.message)
                self.assertTrue(is_auto_stop_set(root))
                self.assertTrue(load_auto_state(root).stopped)
            finally:
                _make_writable_tree(base)


class BudgetsAndStuckParkingTests(unittest.TestCase):
    def test_budget_checks_and_park_task_stuck_with_gh_mock(self) -> None:
        policy = _make_policy(
            enabled=True,
            budgets={
                "max_task_iterations": 2,
                "max_task_minutes": 30,
                "max_task_consecutive_failures": 2,
                "max_run_tasks": 5,
                "max_run_minutes": 60,
                "max_run_consecutive_failures": 2,
            },
            issue_on_stuck=True,
        )
        t0 = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
        self.assertIsNone(
            check_task_budget(
                AutoTaskRecord(status="in_progress", iterations=2, started=t0.isoformat()),
                policy,
                now=t0 + timedelta(minutes=10),
            )
        )
        self.assertIn(
            "iteration",
            check_task_budget(
                AutoTaskRecord(status="in_progress", iterations=3, started=t0.isoformat()),
                policy,
                now=t0,
            )
            or "",
        )
        self.assertIn(
            "wall-clock",
            check_task_budget(
                AutoTaskRecord(status="in_progress", iterations=0, started=t0.isoformat()),
                policy,
                now=t0 + timedelta(minutes=30),
            )
            or "",
        )
        self.assertIn(
            "wall-clock",
            check_run_budget(
                AutoState(active=True, run_started=t0.isoformat()),
                policy,
                now=t0 + timedelta(minutes=60),
            )
            or "",
        )

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            root = base / "repo"
            root.mkdir()
            _init_repo(root)
            head_sha = get_head_sha(root)
            assert head_sha is not None
            wt_root = add_worktree(root, base / "repo-worktrees" / "t1", "ai/t1", head_sha)
            (wt_root / "wip.txt").write_text("keep me\n", encoding="utf-8")

            save_auto_state(
                root,
                AutoState(
                    active=True,
                    run_id="r-stuck",
                    run_started=t0.isoformat(),
                    run_consecutive_failures=0,
                    active_task_id="t1",
                    active_spec="docs/specs/a.md",
                    active_worktree=str(wt_root),
                    active_branch="ai/t1",
                    tasks={
                        "docs/specs/a.md": AutoTaskRecord(
                            status="in_progress",
                            task_id="t1",
                            branch="ai/t1",
                            worktree=str(wt_root),
                            started=t0.isoformat(),
                            iterations=3,
                        )
                    },
                ),
            )

            # 1st failure: gh missing -> warning, task stuck, worktree preserved, session stays active
            with mock.patch("shutil.which", return_value=None):
                state1, warns1 = park_task_stuck(
                    wt_root,
                    policy,
                    spec="docs/specs/a.md",
                    reason="iteration budget exceeded",
                    now=t0 + timedelta(minutes=5),
                )
            self.assertTrue(any("gh CLI not found" in w and "fix:" in w for w in warns1))
            self.assertEqual(state1.tasks["docs/specs/a.md"].status, "stuck")
            self.assertEqual(state1.run_consecutive_failures, 1)
            self.assertTrue(state1.active)
            self.assertFalse(is_auto_stop_set(root))
            self.assertTrue((wt_root / "wip.txt").is_file())

            # 2nd failure: gh succeeds -> captures issue_url and triggers max_run_consecutive_failures stop
            save_auto_state(
                root,
                replace(
                    state1,
                    active_task_id="t2",
                    active_spec="docs/specs/b.md",
                    active_worktree=str(wt_root),
                    active_branch="ai/t2",
                ),
            )
            fake_proc = subprocess.CompletedProcess(
                args=["gh"],
                returncode=0,
                stdout="https://github.com/OWNER/REPO/issues/42\n",
                stderr="",
            )
            real_run = subprocess.run

            def _fake_subprocess_run(cmd: object, *args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
                if isinstance(cmd, (list, tuple)) and cmd and cmd[0] == "/usr/bin/gh":
                    return fake_proc
                return real_run(cmd, *args, **kwargs)  # type: ignore[arg-type]

            with (
                mock.patch("shutil.which", return_value="/usr/bin/gh"),
                mock.patch("subprocess.run", side_effect=_fake_subprocess_run),
            ):
                state2, warns2 = park_task_stuck(
                    root,
                    policy,
                    spec="docs/specs/b.md",
                    reason="task failed",
                    now=t0 + timedelta(minutes=10),
                )
            self.assertEqual(warns2, ())
            self.assertEqual(
                state2.tasks["docs/specs/b.md"].issue_url,
                "https://github.com/OWNER/REPO/issues/42",
            )
            self.assertFalse(state2.active)
            self.assertTrue(state2.stopped)
            self.assertTrue(is_auto_stop_set(root))


def _write_fake_reviewer_script(path: Path) -> Path:
    path.write_text(
        "import os, re, sys\n"
        "from pathlib import Path\n"
        "bundle_arg = sys.argv[1] if len(sys.argv) > 1 else None\n"
        "bundle = Path(bundle_arg).read_text(encoding='utf-8') if bundle_arg else sys.stdin.read()\n"
        "mode = os.environ.get('FAKE_REVIEW_MODE', 'pass')\n"
        "if mode == 'nonzero':\n"
        "    sys.stderr.write('simulated reviewer failure\\n')\n"
        "    sys.exit(2)\n"
        "if mode == 'bad_fm':\n"
        "    sys.stdout.write('not valid frontmatter\\n')\n"
        "    sys.exit(0)\n"
        "if mode == 'bad_verdict':\n"
        "    m = re.search(r'^fingerprint:\\s*(\\S+)', bundle, re.M)\n"
        "    fp = m.group(1) if m else 'missing'\n"
        "    sys.stdout.write(f'---\\nverdict: maybe\\nreviewer: openai/gpt-5\\ndiff_sha256: {fp}\\n---\\n## Findings\\n')\n"
        "    sys.exit(0)\n"
        "if mode == 'wrong_fp':\n"
        "    sys.stdout.write('---\\nverdict: pass\\nreviewer: openai/gpt-5\\ndiff_sha256: deadbeef\\n---\\n## Findings\\nNone.\\n')\n"
        "    sys.exit(0)\n"
        "if mode == 'same_vendor':\n"
        "    m = re.search(r'^fingerprint:\\s*(\\S+)', bundle, re.M)\n"
        "    fp = m.group(1) if m else 'missing'\n"
        "    sys.stdout.write(f'---\\nverdict: pass\\nreviewer: anthropic/claude-opus-4\\ndiff_sha256: {fp}\\n---\\n## Findings\\nNone.\\n')\n"
        "    sys.exit(0)\n"
        "m = re.search(r'^fingerprint:\\s*(\\S+)', bundle, re.M)\n"
        "fp = m.group(1) if m else 'missing'\n"
        "if mode == 'fail':\n"
        "    sys.stdout.write(f'---\\nverdict: fail\\nreviewer: openai/gpt-5\\ndiff_sha256: {fp}\\n---\\n## Findings\\n- Missing edge case test\\n')\n"
        "    sys.exit(0)\n"
        "out = f'---\\nverdict: pass\\nreviewer: openai/gpt-5\\ndiff_sha256: {fp}\\n---\\n## Findings\\nNo blocking issues.\\n'\n"
        "if mode == 'fenced':\n"
        "    out = f'```markdown\\n{out}```\\n'\n"
        "sys.stdout.write(out)\n",
        encoding="utf-8",
    )
    return path


def _setup_auto_review_worktree(
    base: Path,
    *,
    reviewers: dict[str, list[str]] | None = None,
    review_gates: list[str] | None = None,
    budgets: dict[str, int] | None = None,
    issue_on_stuck: bool = False,
) -> tuple[Path, Path, Policy]:
    root = base / "repo"
    root.mkdir()
    _init_repo(root)
    _write_spec(root, "docs/specs/feat.md", status="APPROVED", touch=["+src/feat.py"])
    (root / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
    (root / ".blueprint.json").write_text("{}\n", encoding="utf-8")
    (root / "docs" / "BACKLOG.md").write_text("- [ ] docs/specs/feat.md\n", encoding="utf-8")
    _run_git(root, "add", "-A")
    _run_git(root, "commit", "-m", "init backlog and spec")

    policy = _make_policy(
        enabled=True,
        executor="anthropic/claude-sonnet-4",
        reviewers=reviewers,
        review_gates=review_gates,
        budgets=budgets,
        issue_on_stuck=issue_on_stuck,
    )
    t0 = datetime.now(timezone.utc)
    with _patch_healthy_remote():
        start_res = auto_start(root, policy, now=t0)
        assert start_res.passed, start_res.message
        next_res = auto_next(root, policy, now=t0)
        assert next_res.passed, next_res.message
    wt_root = Path(load_auto_state(root).active_worktree or "").resolve()
    (wt_root / "src").mkdir(exist_ok=True)
    (wt_root / "src" / "feat.py").write_text("def feat() -> int:\n    return 1\n", encoding="utf-8")
    return root, wt_root, policy


def _write_fresh_report(wt_root: Path) -> str:
    fp = compute_tree_fingerprint(wt_root)
    write_report(
        wt_root,
        engine_version="0.1.6.dev0",
        head=fp.head,
        fingerprint=fp.fingerprint,
        task=load_state(wt_root).task_id or "t1",
        tier="2",
        results=[
            CheckRunResult(
                name="pytest",
                argv=("pytest",),
                returncode=0,
                seconds=0.1,
                output_tail=(),
            )
        ],
    )
    return fp.fingerprint


class AutoReviewTests(unittest.TestCase):
    def test_parse_reviewer_stdout_validation_and_fences(self) -> None:
        raw = "---\nverdict: pass\nreviewer: openai/gpt-5\ndiff_sha256: abc123\n---\n## Findings\nOK.\n"
        parsed = parse_reviewer_stdout(
            f"```markdown\n{raw}```\n",
            expected_fingerprint="abc123",
            configured_reviewer="openai/gpt-5",
            executor="anthropic/claude-sonnet-4",
        )
        self.assertEqual(parsed.verdict, "pass")
        self.assertEqual(parsed.reviewer, "openai/gpt-5")
        self.assertEqual(parsed.diff_sha256, "abc123")

        # Missing reviewer in stdout defaults to configured cross-vendor reviewer
        no_rev = parse_reviewer_stdout(
            "---\nverdict: pass\ndiff_sha256: abc123\n---\n## Findings\nOK.\n",
            expected_fingerprint="abc123",
            configured_reviewer="openai/gpt-5",
            executor="anthropic/claude-sonnet-4",
        )
        self.assertEqual(no_rev.reviewer, "openai/gpt-5")

        for bad in (
            "",
            "plain text without frontmatter",
            "---\nverdict: unknown\ndiff_sha256: abc123\n---\n",
            "---\nverdict: pass\ndiff_sha256: wrong\n---\n",
            "---\nverdict: pass\nreviewer: anthropic/claude-opus-4\ndiff_sha256: abc123\n---\n",
        ):
            with self.subTest(bad=bad), self.assertRaises(ReviewError):
                parse_reviewer_stdout(
                    bad,
                    expected_fingerprint="abc123",
                    configured_reviewer="openai/gpt-5",
                    executor="anthropic/claude-sonnet-4",
                )

    def test_auto_review_preconditions_ci_only_and_vendor_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            root = base / "disabled_repo"
            root.mkdir()
            _init_repo(root)

            disabled = auto_review(root, _make_policy(enabled=False))
            self.assertFalse(disabled.passed)
            self.assertEqual(disabled.message, AUTONOMY_DISABLED_MESSAGE)

            enabled_policy = _make_policy(enabled=True)
            inactive = auto_review(root, enabled_policy)
            self.assertFalse(inactive.passed)
            self.assertIn("ai-guard auto start", inactive.message)

            # Active session in main checkout (not auto worktree) fails closed
            (root / "docs").mkdir(exist_ok=True)
            (root / "docs" / "BACKLOG.md").write_text("- [ ] docs/specs/feat.md\n", encoding="utf-8")
            _write_spec(root, "docs/specs/feat.md", status="APPROVED", touch=["+src/feat.py"])
            _run_git(root, "add", "-A")
            _run_git(root, "commit", "-m", "add spec")
            with _patch_healthy_remote():
                self.assertTrue(auto_start(root, enabled_policy).passed)
            not_wt = auto_review(root, enabled_policy)
            self.assertFalse(not_wt.passed)
            self.assertIn("active autonomous worktree", not_wt.message)
            self.assertIn("fix:", not_wt.message)

            # Stopped session / AUTO_STOP fails closed
            auto_stop(root, reason="kill switch")
            stopped = auto_review(root, enabled_policy)
            self.assertFalse(stopped.passed)
            self.assertIn("stopped", stopped.message)
            self.assertIn("fix:", stopped.message)

        # CI-only review_gates skips local reviewer cleanly
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            try:
                root, wt_root, _ = _setup_auto_review_worktree(
                    base,
                    reviewers={},
                    review_gates=["ci"],
                )
                ci_policy = _make_policy(
                    enabled=True,
                    executor="anthropic/claude-sonnet-4",
                    reviewers={},
                    review_gates=["ci"],
                )
                ci_res = auto_review(wt_root, ci_policy)
                self.assertTrue(ci_res.passed, ci_res.message)
                self.assertIn("local review gate skipped", ci_res.message)
                self.assertIn("ai-guard/review", ci_res.message)
                self.assertFalse(review_path(wt_root).exists())
                log_lines = auto_log_path(root, load_auto_state(root).run_id).read_text(encoding="utf-8").splitlines()
                self.assertTrue(any(json.loads(line)["event"] == "auto_review_skipped" for line in log_lines))
            finally:
                _make_writable_tree(base)

        # Same-vendor reviewer and missing REPORT.md fail closed without leaving phase=review on config error
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            try:
                _root, wt_root, _ = _setup_auto_review_worktree(
                    base,
                    reviewers={"openai/gpt-5": ["codex", "exec"]},
                )
                same_vendor_policy = _make_policy(
                    enabled=True,
                    executor="anthropic/claude-sonnet-4",
                    reviewers={"anthropic/claude-opus-4": ["claude", "-p"]},
                    review_gates=["local"],
                )
                sv_res = auto_review(wt_root, same_vendor_policy)
                self.assertFalse(sv_res.passed)
                self.assertIn("cross-vendor reviewer", sv_res.message)
                self.assertIn("fix:", sv_res.message)
                self.assertEqual(load_state(wt_root).phase, "execute")

                missing_rep = auto_review(wt_root, _make_policy(enabled=True))
                self.assertFalse(missing_rep.passed)
                self.assertIn("REPORT.md", missing_rep.message)
                self.assertIn("fix:", missing_rep.message)
            finally:
                _make_writable_tree(base)

    def test_auto_review_stdin_and_bundle_path_placeholder_write_review_and_lock_pre_edit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            try:
                fake_script = _write_fake_reviewer_script(base / "fake_reviewer.py")
                root, wt_root, policy = _setup_auto_review_worktree(
                    base,
                    reviewers={"openai/gpt-5": [sys.executable, str(fake_script)]},
                )
                fp = _write_fresh_report(wt_root)

                # Seed prior consecutive_failures=2 to confirm passing review resets it to 0
                pre_auto = load_auto_state(root)
                tasks = dict(pre_auto.tasks)
                tasks["docs/specs/feat.md"] = replace(
                    tasks["docs/specs/feat.md"],
                    consecutive_failures=2,
                )
                save_auto_state(root, replace(pre_auto, tasks=tasks))

                with mock.patch.dict(os.environ, {"FAKE_REVIEW_MODE": "pass"}, clear=False):
                    res = auto_review(wt_root, policy)
                self.assertTrue(res.passed, res.message)
                self.assertIn("openai/gpt-5", res.message)
                self.assertIn("ai-guard auto ship", res.message)
                self.assertTrue(review_bundle_path(wt_root).is_file())
                self.assertTrue(review_path(wt_root).is_file())

                verdict = read_review_verdict(wt_root)
                self.assertEqual(verdict.verdict, "pass")
                self.assertEqual(verdict.reviewer, "openai/gpt-5")
                self.assertEqual(verdict.diff_sha256, fp)

                wt_state = load_state(wt_root)
                self.assertEqual(wt_state.phase, "review")
                self.assertTrue(wt_state.auto)
                self.assertEqual(check_review_gate(wt_root, wt_state, fp), ())

                after_auto = load_auto_state(root)
                self.assertEqual(after_auto.tasks["docs/specs/feat.md"].consecutive_failures, 0)

                # PreEdit denies agent edits to .verify/REVIEW.md while state.auto == True
                pre_edit_dec = evaluate_pre_edit(
                    Event(kind="PreEdit", repo_root=str(wt_root), paths=(".verify/REVIEW.md",)),
                    policy,
                )
                self.assertEqual(pre_edit_dec.action, "deny")
                self.assertIn("ai-guard auto review", pre_edit_dec.reason)

                # Placeholder {bundle_path} + fenced markdown stdout also succeeds
                placeholder_policy = _make_policy(
                    enabled=True,
                    executor="anthropic/claude-sonnet-4",
                    reviewers={
                        "openai/gpt-5": [sys.executable, str(fake_script), "{bundle_path}"]
                    },
                )
                with mock.patch.dict(os.environ, {"FAKE_REVIEW_MODE": "fenced"}, clear=False):
                    res2 = auto_review(wt_root, placeholder_policy)
                self.assertTrue(res2.passed, res2.message)
                self.assertEqual(read_review_verdict(wt_root).verdict, "pass")
            finally:
                _make_writable_tree(base)

    def test_auto_review_failures_resume_then_park_stuck_with_gh_issue(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            try:
                fake_script = _write_fake_reviewer_script(base / "fake_reviewer.py")
                root, wt_root, policy = _setup_auto_review_worktree(
                    base,
                    reviewers={"openai/gpt-5": [sys.executable, str(fake_script)]},
                    budgets={
                        "max_task_consecutive_failures": 3,
                        "max_run_consecutive_failures": 5,
                    },
                    issue_on_stuck=True,
                )
                _write_fresh_report(wt_root)

                # 1st failure: verdict=fail -> does not write REVIEW.md, increments failures to 1, calls task_resume
                with mock.patch.dict(os.environ, {"FAKE_REVIEW_MODE": "fail"}, clear=False):
                    fail_res = auto_review(wt_root, policy)
                self.assertFalse(fail_res.passed)
                self.assertIn("Missing edge case test", fail_res.message)
                self.assertIn("fix:", fail_res.message)
                self.assertFalse(review_path(wt_root).exists())
                self.assertEqual(load_state(wt_root).phase, "execute")
                self.assertEqual(load_auto_state(root).tasks["docs/specs/feat.md"].consecutive_failures, 1)

                # 2nd failure: wrong fingerprint -> increments to 2, calls task_resume
                with mock.patch.dict(os.environ, {"FAKE_REVIEW_MODE": "wrong_fp"}, clear=False):
                    fp_res = auto_review(wt_root, policy)
                self.assertFalse(fp_res.passed)
                self.assertIn("diff_sha256", fp_res.message)
                self.assertEqual(load_state(wt_root).phase, "execute")
                self.assertEqual(load_auto_state(root).tasks["docs/specs/feat.md"].consecutive_failures, 2)

                # 3rd failure hits max_task_consecutive_failures=3 -> skips task_resume, parks stuck, preserves worktree
                fake_proc = subprocess.CompletedProcess(
                    args=["gh"],
                    returncode=0,
                    stdout="https://github.com/OWNER/REPO/issues/99\n",
                    stderr="",
                )
                real_run = subprocess.run
                real_which = shutil.which

                def _fake_which(name: str) -> str | None:
                    if name == "gh":
                        return "/usr/bin/gh"
                    return real_which(name)

                def _fake_run(cmd: object, *args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
                    if isinstance(cmd, (list, tuple)) and cmd and cmd[0] == "/usr/bin/gh":
                        return fake_proc
                    return real_run(cmd, *args, **kwargs)  # type: ignore[arg-type]

                with (
                    mock.patch.dict(os.environ, {"FAKE_REVIEW_MODE": "nonzero"}, clear=False),
                    mock.patch("shutil.which", side_effect=_fake_which),
                    mock.patch("subprocess.run", side_effect=_fake_run),
                ):
                    stuck_res = auto_review(wt_root, policy)
                self.assertFalse(stuck_res.passed)
                self.assertIn("stuck", stuck_res.message)
                self.assertIn("fix:", stuck_res.message)
                self.assertEqual(load_state(wt_root).phase, "review")
                self.assertTrue((wt_root / "src" / "feat.py").is_file())
                final_auto = load_auto_state(root)
                rec = final_auto.tasks["docs/specs/feat.md"]
                self.assertEqual(rec.status, "stuck")
                self.assertEqual(rec.consecutive_failures, 3)
                self.assertEqual(rec.issue_url, "https://github.com/OWNER/REPO/issues/99")
                self.assertIsNone(final_auto.active_spec)
            finally:
                _make_writable_tree(base)

    def test_auto_review_missing_cli_timeout_bad_output_and_pre_budget_breach(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            try:
                fake_script = _write_fake_reviewer_script(base / "fake_reviewer.py")
                root, wt_root, policy = _setup_auto_review_worktree(
                    base,
                    reviewers={"openai/gpt-5": [sys.executable, str(fake_script)]},
                    budgets={
                        "max_task_consecutive_failures": 10,
                        "max_run_consecutive_failures": 10,
                        "reviewer_timeout_seconds": 5,
                    },
                )
                _write_fresh_report(wt_root)

                # Missing reviewer CLI on PATH
                missing_policy = _make_policy(
                    enabled=True,
                    executor="anthropic/claude-sonnet-4",
                    reviewers={"openai/gpt-5": ["nonexistent-reviewer-cli-xyz"]},
                    budgets={"max_task_consecutive_failures": 10},
                )
                miss_res = auto_review(wt_root, missing_policy)
                self.assertFalse(miss_res.passed)
                self.assertIn("not found on PATH", miss_res.message)
                self.assertIn("fix:", miss_res.message)
                self.assertEqual(load_state(wt_root).phase, "execute")

                # TimeoutExpired (only fail on reviewer invocation, allow git subprocesses)
                real_run = subprocess.run

                def _timeout_reviewer_run(
                    cmd: object, *args: object, **kwargs: object
                ) -> subprocess.CompletedProcess[str]:
                    if isinstance(cmd, (list, tuple)) and any(str(fake_script) in str(arg) for arg in cmd):
                        raise subprocess.TimeoutExpired(cmd=list(cmd), timeout=5)
                    return real_run(cmd, *args, **kwargs)  # type: ignore[arg-type]

                with mock.patch("subprocess.run", side_effect=_timeout_reviewer_run):
                    to_res = auto_review(wt_root, policy)
                self.assertFalse(to_res.passed)
                self.assertIn("timed out", to_res.message)
                self.assertIn("fix:", to_res.message)

                # Malformed stdout & spoofed same-vendor front-matter
                for mode in ("bad_fm", "bad_verdict", "same_vendor"):
                    with self.subTest(mode=mode), mock.patch.dict(
                        os.environ, {"FAKE_REVIEW_MODE": mode}, clear=False
                    ):
                        bad_res = auto_review(wt_root, policy)
                        self.assertFalse(bad_res.passed)
                        self.assertIn("invalid reviewer output", bad_res.message)
                        self.assertIn("fix:", bad_res.message)
                        self.assertFalse(review_path(wt_root).exists())

                # Pre-existing run/task budget breach parks stuck before running reviewer
                pre_auto = load_auto_state(root)
                save_auto_state(
                    root,
                    replace(pre_auto, run_tasks_completed=policy.autonomy.budgets.max_run_tasks),
                )
                budget_res = auto_review(wt_root, policy)
                self.assertFalse(budget_res.passed)
                self.assertIn("budget", budget_res.message)
                self.assertEqual(load_auto_state(root).tasks["docs/specs/feat.md"].status, "stuck")
            finally:
                _make_writable_tree(base)


def _setup_auto_ship_repo(
    base: Path,
    *,
    merge: str = "auto",
    pr_comment: bool = True,
    issue_on_stuck: bool = True,
    review_gates: list[str] | None = None,
    reviewers: dict[str, list[str]] | None = None,
    spec_title: str = "Feature Alpha",
    touch: list[str] | None = None,
) -> tuple[Path, Path, Path, Policy]:
    remote = base / "remote.git"
    _run_git(base, "init", "--bare", str(remote))
    _run_git(remote, "symbolic-ref", "HEAD", "refs/heads/main")

    root = base / "repo"
    root.mkdir()
    _init_repo(root)
    _run_git(root, "branch", "-M", "main")
    _run_git(root, "config", "core.hooksPath", ".githooks")
    _run_git(root, "remote", "add", "origin", str(remote))

    (root / "docs" / "specs").mkdir(parents=True, exist_ok=True)
    touch_lines = "\n".join(f"  - {item}" for item in (touch or ["+src/feat.py"]))
    (root / "docs" / "specs" / "feat.md").write_text(
        f"---\nstatus: APPROVED\ntier: 2\ntouch:\n{touch_lines}\n---\n# {spec_title}\n",
        encoding="utf-8",
    )
    (root / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
    (root / ".blueprint.json").write_text("{}\n", encoding="utf-8")
    (root / "docs" / "BACKLOG.md").write_text("- [ ] docs/specs/feat.md\n", encoding="utf-8")
    (root / "src").mkdir(exist_ok=True)
    (root / "src" / "base.py").write_text("base = 1\n", encoding="utf-8")
    _run_git(root, "add", "-A")
    _run_git(root, "commit", "-m", "init repo")
    _run_git(root, "push", "-u", "origin", "main")

    policy = _make_policy(
        enabled=True,
        executor="anthropic/claude-sonnet-4",
        harnesses=[],
        reviewers=reviewers if reviewers is not None else {"openai/gpt-5": ["codex", "exec"]},
        review_gates=review_gates if review_gates is not None else ["local"],
        merge=merge,
        pr_comment=pr_comment,
        issue_on_stuck=issue_on_stuck,
    )
    t0 = datetime.now(timezone.utc)
    with _patch_healthy_remote():
        start_res = auto_start(root, policy, now=t0)
        assert start_res.passed, start_res.message
        next_res = auto_next(root, policy, now=t0)
        assert next_res.passed, next_res.message
    wt_root = Path(load_auto_state(root).active_worktree or "").resolve()
    (wt_root / "src").mkdir(exist_ok=True)
    (wt_root / "src" / "feat.py").write_text("def feat() -> int:\n    return 42\n", encoding="utf-8")
    return remote, root, wt_root, policy


def _pass_verify_runner(_argv: object, _cwd: Path) -> tuple[int, str]:
    return 0, "ok"


def _fail_verify_runner(_argv: object, _cwd: Path) -> tuple[int, str]:
    return 1, "simulated test failure"


class AutoShipTests(unittest.TestCase):
    def test_auto_ship_preconditions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, _patch_healthy_remote():
            base = Path(tmp).resolve()
            try:
                _remote, root, wt_root, policy = _setup_auto_ship_repo(base)

                disabled = auto_ship(wt_root, _make_policy(enabled=False))
                self.assertFalse(disabled.passed)
                self.assertEqual(disabled.message, AUTONOMY_DISABLED_MESSAGE)

                not_wt = auto_ship(root, policy)
                self.assertFalse(not_wt.passed)
                self.assertIn("active autonomous worktree", not_wt.message)
                self.assertIn("fix:", not_wt.message)

                missing_rep = auto_ship(wt_root, policy)
                self.assertFalse(missing_rep.passed)
                self.assertIn("REPORT.md", missing_rep.message)
                self.assertIn("fix:", missing_rep.message)

                _write_fresh_report(wt_root)
                missing_rev = auto_ship(wt_root, policy)
                self.assertFalse(missing_rev.passed)
                self.assertIn("REVIEW.md", missing_rev.message)
                self.assertIn("fix:", missing_rev.message)

                auto_stop(root, reason="halt")
                stopped = auto_ship(wt_root, policy)
                self.assertFalse(stopped.passed)
                self.assertIn("stopped", stopped.message)
                self.assertIn("fix:", stopped.message)
            finally:
                _make_writable_tree(base)

    def test_auto_ship_happy_path_trailers_pr_merge_comment_and_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, _patch_healthy_remote():
            base = Path(tmp).resolve()
            try:
                remote, root, wt_root, policy = _setup_auto_ship_repo(
                    base, merge="auto", pr_comment=True
                )
                fp = _write_fresh_report(wt_root)
                save_state(wt_root, replace(load_state(wt_root), phase="review"))
                (wt_root / ".verify" / "REVIEW.md").write_text(
                    f"---\nverdict: pass\nreviewer: openai/gpt-5\ndiff_sha256: {fp}\n---\n## Findings\nClean.\n",
                    encoding="utf-8",
                )
                save_auto_state(
                    root,
                    replace(load_auto_state(root), run_consecutive_failures=1),
                )

                gh_calls: list[list[str]] = []
                real_run = subprocess.run
                real_which = shutil.which

                def _fake_which(name: str) -> str | None:
                    if name == "gh":
                        return "/usr/bin/gh"
                    return real_which(name)

                def _fake_run(
                    cmd: object, *args: object, **kwargs: object
                ) -> subprocess.CompletedProcess[str]:
                    if isinstance(cmd, (list, tuple)) and cmd and cmd[0] == "/usr/bin/gh":
                        argv = [str(x) for x in cmd]
                        gh_calls.append(argv)
                        if argv[1:3] == ["pr", "create"]:
                            return subprocess.CompletedProcess(
                                args=argv,
                                returncode=0,
                                stdout="https://github.com/OWNER/REPO/pull/101\n",
                                stderr="",
                            )
                        return subprocess.CompletedProcess(args=argv, returncode=0, stdout="", stderr="")
                    return real_run(cmd, *args, **kwargs)  # type: ignore[arg-type]

                branch = load_state(wt_root).worktree_branch
                task_id = load_state(wt_root).task_id
                assert branch is not None and task_id is not None

                with (
                    mock.patch("shutil.which", side_effect=_fake_which),
                    mock.patch("subprocess.run", side_effect=_fake_run),
                ):
                    res = auto_ship(wt_root, policy, verify_runner=_pass_verify_runner, cwd=root)

                self.assertTrue(res.passed, res.message)
                self.assertEqual(res.warnings, ())
                self.assertIn("https://github.com/OWNER/REPO/pull/101", res.message)

                # Verify worktree removed, branch kept on main and pushed to remote (main untouched)
                self.assertFalse(wt_root.exists())
                pushed_sha = _run_git(remote, "rev-parse", f"refs/heads/{branch}").strip()
                main_remote_sha = _run_git(remote, "rev-parse", "refs/heads/main").strip()
                self.assertNotEqual(pushed_sha, main_remote_sha)
                commit_msg = _run_git(remote, "log", "-1", "--format=%B", f"refs/heads/{branch}")
                expected_trailers = (
                    f"AI-Task: {task_id}\n"
                    "AI-Spec: docs/specs/feat.md\n"
                    "AI-Executor: anthropic/claude-sonnet-4\n"
                    "AI-Reviewer: openai/gpt-5\n"
                    f"AI-Fingerprint: {fp}"
                )
                self.assertIn(expected_trailers, commit_msg)

                # Verify .verify/** was NOT committed
                committed_files = _run_git(
                    remote, "ls-tree", "-r", "--name-only", f"refs/heads/{branch}"
                ).splitlines()
                self.assertFalse(any(p.startswith(".verify/") for p in committed_files))
                self.assertIn("src/feat.py", committed_files)

                # Verify gh pr create, comment, and merge --auto --squash calls
                self.assertEqual(len(gh_calls), 3)
                self.assertEqual(gh_calls[0][1:3], ["pr", "create"])
                body_idx = gh_calls[0].index("--body") + 1
                self.assertIn("## Verify summary", gh_calls[0][body_idx])
                self.assertIn("## Review summary", gh_calls[0][body_idx])
                self.assertIn("Clean.", gh_calls[0][body_idx])
                self.assertEqual(gh_calls[1][1:4], ["pr", "comment", "https://github.com/OWNER/REPO/pull/101"])
                self.assertEqual(
                    gh_calls[2][1:],
                    ["pr", "merge", "https://github.com/OWNER/REPO/pull/101", "--auto", "--squash"],
                )

                # Verify auto-state.json & session log
                final_auto = load_auto_state(root)
                self.assertEqual(final_auto.run_tasks_completed, 1)
                self.assertEqual(final_auto.run_consecutive_failures, 0)
                self.assertIsNone(final_auto.active_spec)
                self.assertIsNone(final_auto.active_worktree)
                rec = final_auto.tasks["docs/specs/feat.md"]
                self.assertEqual(rec.status, "done")
                self.assertEqual(rec.pr_url, "https://github.com/OWNER/REPO/pull/101")
                log_events = [
                    json.loads(line)["event"]
                    for line in auto_log_path(root, final_auto.run_id)
                    .read_text(encoding="utf-8")
                    .splitlines()
                ]
                self.assertIn("auto_ship", log_events)
            finally:
                _make_writable_tree(base)

    def test_auto_ship_ci_only_manual_merge_and_merge_warning_and_gh_failures(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, _patch_healthy_remote():
            base = Path(tmp).resolve()
            try:
                _remote, root, wt_root, policy = _setup_auto_ship_repo(
                    base,
                    merge="manual",
                    pr_comment=False,
                    review_gates=["ci"],
                    reviewers={},
                )
                _write_fresh_report(wt_root)
                branch = load_state(wt_root).worktree_branch
                assert branch is not None

                # Missing gh -> fails cleanly with fix:, branch remains pushed
                real_which = shutil.which

                def _no_gh_which(name: str) -> str | None:
                    if name == "gh":
                        return None
                    return real_which(name)

                with mock.patch("shutil.which", side_effect=_no_gh_which):
                    no_gh_res = auto_ship(wt_root, policy, verify_runner=_pass_verify_runner, cwd=root)
                self.assertFalse(no_gh_res.passed)
                self.assertIn("gh CLI", no_gh_res.message)
                self.assertIn("fix:", no_gh_res.message)
                pushed_sha_before = _run_git(root, "rev-parse", branch).strip()

                # Retry after gh auth login -> keeps commit SHA, succeeds without comment/merge
                gh_calls: list[list[str]] = []
                real_run = subprocess.run

                def _gh_which(name: str) -> str | None:
                    if name == "gh":
                        return "/usr/bin/gh"
                    return real_which(name)

                def _fake_run(
                    cmd: object, *args: object, **kwargs: object
                ) -> subprocess.CompletedProcess[str]:
                    if isinstance(cmd, (list, tuple)) and cmd and cmd[0] == "/usr/bin/gh":
                        argv = [str(x) for x in cmd]
                        gh_calls.append(argv)
                        return subprocess.CompletedProcess(
                            args=argv,
                            returncode=0,
                            stdout="https://github.com/OWNER/REPO/pull/55\n",
                            stderr="",
                        )
                    return real_run(cmd, *args, **kwargs)  # type: ignore[arg-type]

                with (
                    mock.patch("shutil.which", side_effect=_gh_which),
                    mock.patch("subprocess.run", side_effect=_fake_run),
                ):
                    ok_res = auto_ship(wt_root, policy, verify_runner=_pass_verify_runner, cwd=root)
                self.assertTrue(ok_res.passed, ok_res.message)
                self.assertEqual(len(gh_calls), 1)
                self.assertEqual(gh_calls[0][1:3], ["pr", "create"])
                self.assertEqual(_run_git(root, "rev-parse", branch).strip(), pushed_sha_before)
                commit_msg = _run_git(root, "log", "-1", "--format=%B", branch)
                self.assertIn("AI-Reviewer: ci-pending", commit_msg)
            finally:
                _make_writable_tree(base)

        # gh pr merge failure warns with fix: while keeping PR done
        with tempfile.TemporaryDirectory() as tmp, _patch_healthy_remote():
            base = Path(tmp).resolve()
            try:
                _remote, root, wt_root, policy = _setup_auto_ship_repo(
                    base,
                    merge="auto",
                    pr_comment=False,
                    review_gates=["ci"],
                    reviewers={},
                )
                _write_fresh_report(wt_root)
                real_run = subprocess.run
                real_which = shutil.which

                def _gh_which(name: str) -> str | None:
                    return "/usr/bin/gh" if name == "gh" else real_which(name)

                def _merge_fail_run(
                    cmd: object, *args: object, **kwargs: object
                ) -> subprocess.CompletedProcess[str]:
                    if isinstance(cmd, (list, tuple)) and cmd and cmd[0] == "/usr/bin/gh":
                        argv = [str(x) for x in cmd]
                        if argv[1:3] == ["pr", "create"]:
                            return subprocess.CompletedProcess(
                                args=argv,
                                returncode=0,
                                stdout="https://github.com/OWNER/REPO/pull/77\n",
                                stderr="",
                            )
                        return subprocess.CompletedProcess(
                            args=argv, returncode=1, stdout="", stderr="auto-merge disabled"
                        )
                    return real_run(cmd, *args, **kwargs)  # type: ignore[arg-type]

                with (
                    mock.patch("shutil.which", side_effect=_gh_which),
                    mock.patch("subprocess.run", side_effect=_merge_fail_run),
                ):
                    res = auto_ship(wt_root, policy, verify_runner=_pass_verify_runner, cwd=root)
                self.assertTrue(res.passed, res.message)
                self.assertTrue(any("gh pr merge" in w and "fix:" in w for w in res.warnings))
                self.assertEqual(load_auto_state(root).tasks["docs/specs/feat.md"].status, "done")
            finally:
                _make_writable_tree(base)

    def test_auto_ship_clean_rebase_reruns_verify_and_review_and_refreshes_trailer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, _patch_healthy_remote():
            base = Path(tmp).resolve()
            try:
                fake_script = _write_fake_reviewer_script(base / "fake_reviewer.py")
                remote, root, wt_root, policy = _setup_auto_ship_repo(
                    base,
                    merge="manual",
                    pr_comment=False,
                    review_gates=["local"],
                    reviewers={"openai/gpt-5": [sys.executable, str(fake_script)]},
                )
                fp_before = _write_fresh_report(wt_root)
                save_state(wt_root, replace(load_state(wt_root), phase="review"))
                (wt_root / ".verify" / "REVIEW.md").write_text(
                    f"---\nverdict: pass\nreviewer: openai/gpt-5\ndiff_sha256: {fp_before}\n---\n## Findings\nOK.\n",
                    encoding="utf-8",
                )

                # Advance origin/main cleanly in a separate clone
                advancer = base / "advancer"
                _run_git(base, "clone", "--branch", "main", str(remote), str(advancer))
                _run_git(advancer, "config", "user.name", "Other Dev")
                _run_git(advancer, "config", "user.email", "other@example.com")
                (advancer / "CHANGELOG.md").write_text("new main commit\n", encoding="utf-8")
                _run_git(advancer, "add", "CHANGELOG.md")
                _run_git(advancer, "commit", "-m", "advance main")
                _run_git(advancer, "push", "origin", "main")
                new_main_sha = _run_git(advancer, "rev-parse", "HEAD").strip()

                real_run = subprocess.run
                real_which = shutil.which

                def _gh_which(name: str) -> str | None:
                    return "/usr/bin/gh" if name == "gh" else real_which(name)

                def _fake_run(
                    cmd: object, *args: object, **kwargs: object
                ) -> subprocess.CompletedProcess[str]:
                    if isinstance(cmd, (list, tuple)) and cmd and cmd[0] == "/usr/bin/gh":
                        return subprocess.CompletedProcess(
                            args=list(cmd),
                            returncode=0,
                            stdout="https://github.com/OWNER/REPO/pull/88\n",
                            stderr="",
                        )
                    return real_run(cmd, *args, **kwargs)  # type: ignore[arg-type]

                branch = load_state(wt_root).worktree_branch
                assert branch is not None

                with (
                    mock.patch("shutil.which", side_effect=_gh_which),
                    mock.patch("subprocess.run", side_effect=_fake_run),
                ):
                    res = auto_ship(wt_root, policy, verify_runner=_pass_verify_runner, cwd=root)
                self.assertTrue(res.passed, res.message)

                # Parent of pushed branch commit must be new_main_sha, and AI-Fingerprint refreshed
                parent_sha = _run_git(remote, "rev-parse", f"refs/heads/{branch}^").strip()
                self.assertEqual(parent_sha, new_main_sha)
                commit_msg = _run_git(remote, "log", "-1", "--format=%B", f"refs/heads/{branch}")
                expected_range_fp = compute_range_fingerprint(
                    remote, "refs/heads/main", f"refs/heads/{branch}"
                ).fingerprint
                self.assertIn(f"AI-Fingerprint: {expected_range_fp}", commit_msg)
                self.assertNotIn(f"AI-Fingerprint: {fp_before}", commit_msg)
            finally:
                _make_writable_tree(base)

    def test_auto_ship_rebase_conflict_and_post_rebase_verify_failure_park_stuck(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, _patch_healthy_remote():
            base = Path(tmp).resolve()
            try:
                remote, root, wt_root, policy = _setup_auto_ship_repo(
                    base,
                    merge="manual",
                    pr_comment=False,
                    issue_on_stuck=True,
                    review_gates=["ci"],
                    reviewers={},
                    touch=["src/base.py", "+src/feat.py"],
                )
                # Modify src/base.py in worktree and also in origin/main -> guaranteed rebase conflict
                (wt_root / "src" / "base.py").write_text("base = 999\n", encoding="utf-8")
                _write_fresh_report(wt_root)

                advancer = base / "advancer"
                _run_git(base, "clone", "--branch", "main", str(remote), str(advancer))
                _run_git(advancer, "config", "user.name", "Other Dev")
                _run_git(advancer, "config", "user.email", "other@example.com")
                (advancer / "src" / "base.py").write_text("base = 222\n", encoding="utf-8")
                _run_git(advancer, "add", "src/base.py")
                _run_git(advancer, "commit", "-m", "conflicting main edit")
                _run_git(advancer, "push", "origin", "main")

                real_run = subprocess.run
                real_which = shutil.which

                def _gh_which(name: str) -> str | None:
                    return "/usr/bin/gh" if name == "gh" else real_which(name)

                def _fake_run(
                    cmd: object, *args: object, **kwargs: object
                ) -> subprocess.CompletedProcess[str]:
                    if isinstance(cmd, (list, tuple)) and cmd and cmd[0] == "/usr/bin/gh":
                        return subprocess.CompletedProcess(
                            args=list(cmd),
                            returncode=0,
                            stdout="https://github.com/OWNER/REPO/issues/313\n",
                            stderr="",
                        )
                    return real_run(cmd, *args, **kwargs)  # type: ignore[arg-type]

                branch = load_state(wt_root).worktree_branch
                assert branch is not None

                with (
                    mock.patch("shutil.which", side_effect=_gh_which),
                    mock.patch("subprocess.run", side_effect=_fake_run),
                ):
                    conflict_res = auto_ship(wt_root, policy, verify_runner=_pass_verify_runner, cwd=root)

                self.assertFalse(conflict_res.passed)
                self.assertIn("rebase conflict", conflict_res.message.lower())
                self.assertIn("fix:", conflict_res.message)
                # Worktree kept, rebase cleanly aborted, branch not pushed to origin
                self.assertTrue(wt_root.is_dir())
                self.assertFalse((wt_root / ".git" / "rebase-merge").exists())
                ls_remote = _run_git(remote, "for-each-ref", f"refs/heads/{branch}")
                self.assertEqual(ls_remote.strip(), "")
                rec = load_auto_state(root).tasks["docs/specs/feat.md"]
                self.assertEqual(rec.status, "stuck")
                self.assertEqual(rec.issue_url, "https://github.com/OWNER/REPO/issues/313")
            finally:
                _make_writable_tree(base)

        # Post-rebase verify failure parks stuck without pushing
        with tempfile.TemporaryDirectory() as tmp, _patch_healthy_remote():
            base = Path(tmp).resolve()
            try:
                remote, root, wt_root, policy = _setup_auto_ship_repo(
                    base,
                    merge="manual",
                    pr_comment=False,
                    issue_on_stuck=False,
                    review_gates=["ci"],
                    reviewers={},
                )
                _write_fresh_report(wt_root)
                advancer = base / "advancer"
                _run_git(base, "clone", "--branch", "main", str(remote), str(advancer))
                _run_git(advancer, "config", "user.name", "Other Dev")
                _run_git(advancer, "config", "user.email", "other@example.com")
                (advancer / "README.md").write_text("changed\n", encoding="utf-8")
                _run_git(advancer, "add", "README.md")
                _run_git(advancer, "commit", "-m", "advance")
                _run_git(advancer, "push", "origin", "main")

                def _pass_staged_then_fail_verify(argv: object, cwd: Path) -> tuple[int, str]:
                    if isinstance(argv, (list, tuple)) and any(str(tok) == "pytest" for tok in argv):
                        return _fail_verify_runner(argv, cwd)
                    return _pass_verify_runner(argv, cwd)

                branch = load_state(wt_root).worktree_branch
                assert branch is not None
                res = auto_ship(wt_root, policy, verify_runner=_pass_staged_then_fail_verify, cwd=root)
                self.assertFalse(res.passed)
                self.assertIn("post-rebase verification failed", res.message.lower())
                self.assertIn("fix:", res.message)
                self.assertEqual(load_auto_state(root).tasks["docs/specs/feat.md"].status, "stuck")
                self.assertEqual(_run_git(remote, "for-each-ref", f"refs/heads/{branch}").strip(), "")
            finally:
                _make_writable_tree(base)

    def test_auto_ship_multi_commit_precommitted_matches_range_fingerprint_and_passes_pr_gate(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp, _patch_healthy_remote():
            base = Path(tmp).resolve()
            try:
                remote, root, wt_root, policy = _setup_auto_ship_repo(
                    base,
                    merge="manual",
                    pr_comment=False,
                    issue_on_stuck=False,
                    review_gates=["ci"],
                    reviewers={},
                    touch=["+src/feat.py", "+src/part2.py"],
                )
                branch = load_state(wt_root).worktree_branch
                assert branch is not None
                _run_git(wt_root, "add", "src/feat.py")
                _run_git(wt_root, "commit", "-m", "wip part 1")
                (wt_root / "src" / "part2.py").write_text("p2 = 2\n", encoding="utf-8")
                _run_git(wt_root, "add", "src/part2.py")
                _run_git(wt_root, "commit", "-m", "wip part 2")
                _write_fresh_report(wt_root)

                real_run = subprocess.run
                real_which = shutil.which

                def _fake_run(
                    cmd: object, *args: object, **kwargs: object
                ) -> subprocess.CompletedProcess[str]:
                    if isinstance(cmd, (list, tuple)) and cmd and cmd[0] == "/usr/bin/gh":
                        return subprocess.CompletedProcess(
                            args=list(cmd),
                            returncode=0,
                            stdout="https://github.com/OWNER/REPO/pull/303\n",
                            stderr="",
                        )
                    return real_run(cmd, *args, **kwargs)  # type: ignore[arg-type]

                with (
                    mock.patch("shutil.which", side_effect=lambda n: "/usr/bin/gh" if n == "gh" else real_which(n)),
                    mock.patch("subprocess.run", side_effect=_fake_run),
                ):
                    res = auto_ship(wt_root, policy, verify_runner=_pass_verify_runner, cwd=root)
                self.assertTrue(res.passed, res.message)

                # Check out pushed branch and verify server-side verify_autonomous_pr passes!
                _run_git(root, "fetch", "origin", branch)
                _run_git(root, "checkout", f"origin/{branch}")
                self.assertEqual(
                    verify_autonomous_pr(root, policy, base="origin/main", head_ref=branch),
                    (),
                )
            finally:
                _make_writable_tree(base)

    def test_remote_fail_closed_gates_in_start_next_and_ship(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            try:
                remote, root, wt_root, policy = _setup_auto_ship_repo(
                    base,
                    merge="manual",
                    pr_comment=False,
                    issue_on_stuck=False,
                    review_gates=["ci"],
                    reviewers={},
                )
                branch = load_state(wt_root).worktree_branch
                assert branch is not None
                _write_fresh_report(wt_root)

                # auto_ship refuses to push when base protection fails
                with mock.patch(
                    "ai_guard.core.ci_review.check_github_base_protection",
                    return_value=(False, "base branch 'main' is unprotected", "Enable GitHub Ruleset on 'main'."),
                ):
                    ship_fail = auto_ship(wt_root, policy, verify_runner=_pass_verify_runner, cwd=root)
                self.assertFalse(ship_fail.passed)
                self.assertIn("unprotected", ship_fail.message)
                self.assertIn("fix:", ship_fail.message)
                self.assertEqual(_run_git(remote, "for-each-ref", f"refs/heads/{branch}").strip(), "")

                # auto_next stops session when remote autonomy-paused issue is open or gh errors
                save_auto_state(
                    root,
                    AutoState(active=True, run_id="r-pause", executor="anthropic/claude-sonnet-4"),
                )
                with mock.patch(
                    "ai_guard.core.ci_review.check_remote_autonomy_pause",
                    side_effect=RemoteProbeError("gh offline; fix: run gh auth login"),
                ):
                    next_err = auto_next(root, policy)
                self.assertFalse(next_err.passed)
                self.assertIn("gh offline", next_err.message)

                with mock.patch(
                    "ai_guard.core.ci_review.check_remote_autonomy_pause",
                    return_value=(True, "https://github.com/OWNER/REPO/issues/404", "Paused"),
                ):
                    next_paused = auto_next(root, policy)
                self.assertFalse(next_paused.passed)
                self.assertIn("issues/404", next_paused.message)
                self.assertIn("fix:", next_paused.message)
                self.assertTrue(is_auto_stop_set(root))
                st = load_auto_state(root)
                self.assertFalse(st.active)
                self.assertTrue(st.stopped)
                self.assertIn("issues/404", st.stop_reason or "")
                log_events = [
                    json.loads(line)["event"]
                    for line in auto_log_path(root, "r-pause").read_text(encoding="utf-8").splitlines()
                ]
                self.assertIn("auto_stop", log_events)

                # auto_start fails closed on unprotected base, RemoteProbeError, or open pause issue
                clear_auto_stop(root)
                save_auto_state(root, AutoState())
                with mock.patch(
                    "ai_guard.core.ci_review.check_github_base_protection",
                    return_value=(False, "missing ruleset", "Configure ruleset."),
                ):
                    start_unprot = auto_start(root, policy)
                self.assertFalse(start_unprot.passed)
                self.assertIn("missing ruleset", start_unprot.message)
                self.assertIn("fix:", start_unprot.message)

                with (
                    mock.patch(
                        "ai_guard.core.ci_review.check_github_base_protection",
                        return_value=(True, "ok", None),
                    ),
                    mock.patch(
                        "ai_guard.core.ci_review.check_remote_autonomy_pause",
                        return_value=(True, "https://github.com/OWNER/REPO/issues/404", "Paused"),
                    ),
                ):
                    start_paused = auto_start(root, policy)
                self.assertFalse(start_paused.passed)
                self.assertIn("issues/404", start_paused.message)
                self.assertIn("fix:", start_paused.message)
            finally:
                _make_writable_tree(base)


class CheckPrePushTests(unittest.TestCase):
    def test_check_pre_push_blocks_and_allows_expected_refs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            _init_repo(root)
            c1 = get_head_sha(root)
            assert c1 is not None
            (root / "a.txt").write_text("v2\n", encoding="utf-8")
            _run_git(root, "add", "a.txt")
            _run_git(root, "commit", "-m", "c2")
            c2 = get_head_sha(root)
            assert c2 is not None
            # Create a non-ancestor commit on a side branch for non-fast-forward check
            _run_git(root, "checkout", "-b", "side", c1)
            (root / "b.txt").write_text("side\n", encoding="utf-8")
            _run_git(root, "add", "b.txt")
            _run_git(root, "commit", "-m", "c3")
            c3 = get_head_sha(root)
            assert c3 is not None

            disabled_policy = _make_policy(enabled=False)
            self.assertEqual(
                check_pre_push(
                    root,
                    disabled_policy,
                    f"refs/heads/main {c2} refs/heads/main {c1}\n",
                ),
                (),
            )

            policy = _make_policy(enabled=True)
            # Unlocked -> notice only, non-blocking
            unlocked_findings = check_pre_push(
                root,
                policy,
                f"refs/heads/main {c2} refs/heads/main {c1}\n",
                state=TaskState(unlocked=True),
            )
            self.assertFalse(has_blocking_findings(unlocked_findings))
            self.assertEqual(len(unlocked_findings), 1)
            self.assertTrue(unlocked_findings[0].notice)

            blocked_cases = [
                ("pre-push-base", f"refs/heads/main {c2} refs/heads/main {c1}\n", TaskState(auto=True)),
                ("pre-push-tag", f"refs/tags/v1.0.0 {c2} refs/tags/v1.0.0 {ZERO_SHA}\n", TaskState()),
                ("pre-push-delete", f"(delete) {ZERO_SHA} refs/heads/ai/t1 {c2}\n", TaskState()),
                ("pre-push-force", f"refs/heads/ai/t1 {c3} refs/heads/ai/t1 {c2}\n", TaskState(auto=True)),
                ("pre-push-prefix", f"refs/heads/feature/x {c2} refs/heads/feature/x {ZERO_SHA}\n", TaskState(auto=True)),
            ]
            for expected_rule, stdin_line, st in blocked_cases:
                with self.subTest(expected_rule=expected_rule):
                    findings = check_pre_push(root, policy, stdin_line, state=st)
                    self.assertTrue(has_blocking_findings(findings))
                    self.assertTrue(any(f.rule == expected_rule for f in findings), findings)
                    self.assertTrue(all(f.hint for f in findings))

            # Fast-forward push to ai/* allowed; feature/x allowed when state.auto=False
            self.assertEqual(
                check_pre_push(
                    root,
                    policy,
                    f"refs/heads/ai/t1 {c2} refs/heads/ai/t1 {c1}\n",
                    state=TaskState(auto=True),
                ),
                (),
            )
            self.assertEqual(
                check_pre_push(
                    root,
                    policy,
                    f"refs/heads/feature/x {c2} refs/heads/feature/x {ZERO_SHA}\n",
                    state=TaskState(auto=False),
                ),
                (),
            )


if __name__ == "__main__":
    unittest.main()
