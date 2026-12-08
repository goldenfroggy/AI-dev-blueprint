"""Unit tests for ai_guard.core.autonomy and autonomous state persistence."""

from __future__ import annotations

import json
import os
import subprocess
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
    auto_start,
    auto_status,
    auto_stop,
    check_run_budget,
    check_task_budget,
    find_cross_vendor_reviewer,
    find_protected_touch_overlaps,
    globs_overlap,
    park_task_stuck,
)
from ai_guard.core.backlog import BacklogError
from ai_guard.core.gitutil import add_worktree, get_head_sha
from ai_guard.core.policy import Policy, parse_policy
from ai_guard.core.spec_gate import TouchRule
from ai_guard.core.state import (
    AutoState,
    AutoTaskRecord,
    StateError,
    auto_state_path,
    auto_stop_path,
    clear_auto_stop,
    is_auto_stop_set,
    load_auto_state,
    load_state,
    read_auto_stop_reason,
    save_auto_state,
    write_auto_stop,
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
    issue_on_stuck: bool = False,
) -> Policy:
    autonomy_block: dict[str, object] = {
        "enabled": enabled,
        "backlog": backlog,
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
        "notifications": {"pr_comment": True, "issue_on_stuck": issue_on_stuck},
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


class AutoStartAndNextTests(unittest.TestCase):
    def test_auto_start_preconditions_and_history_preservation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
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
        with tempfile.TemporaryDirectory() as tmp:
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
        with tempfile.TemporaryDirectory() as tmp:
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


if __name__ == "__main__":
    unittest.main()
