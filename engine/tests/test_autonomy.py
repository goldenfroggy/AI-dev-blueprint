"""Unit tests for ai_guard.core.autonomy and autonomous state persistence."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from ai_guard.core.autonomy import (
    AUTONOMY_DISABLED_MESSAGE,
    append_auto_log,
    auto_log_path,
    auto_resume,
    auto_status,
    auto_stop,
)
from ai_guard.core.gitutil import add_worktree, get_head_sha
from ai_guard.core.policy import Policy, parse_policy
from ai_guard.core.state import (
    AutoState,
    AutoTaskRecord,
    StateError,
    auto_state_path,
    auto_stop_path,
    clear_auto_stop,
    is_auto_stop_set,
    load_auto_state,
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


def _make_policy(*, enabled: bool = True, backlog: str = "docs/BACKLOG.md") -> Policy:
    return parse_policy(
        {
            "schema_version": 1,
            "engine": ">=0.1.6,<0.2",
            "engine_source": "git+https://github.com/OWNER/ai-dev-blueprint",
            "stacks": ["python"],
            "harnesses": ["claude"],
            "protected_files": [".blueprint.json"],
            "autonomy": {
                "enabled": enabled,
                "backlog": backlog,
                "executor": "anthropic/claude-sonnet-4",
                "budgets": {
                    "max_run_tasks": 4,
                    "max_run_consecutive_failures": 2,
                },
            },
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


if __name__ == "__main__":
    unittest.main()
