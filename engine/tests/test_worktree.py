"""Unit and E2E tests for git worktree task isolation (`task start --worktree`)."""

from __future__ import annotations

import contextlib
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
from ai_guard.adapters import sync_adapters
from ai_guard.core.gitutil import (
    GitError,
    WorktreeInfo,
    add_worktree,
    branch_exists,
    delete_branch,
    get_git_common_dir,
    get_git_dir,
    get_head_sha,
    get_main_repo_root,
    is_linked_worktree,
    list_worktrees,
    remove_worktree,
)
from ai_guard.core.lock import is_file_writable, lock_repo
from ai_guard.core.policy import Policy, load_policy
from ai_guard.core.review import review_bundle_path, review_path
from ai_guard.core.state import (
    StateError,
    TaskState,
    load_state,
    reset_state,
    save_state,
    state_path,
)
from ai_guard.core.task import task_done, task_start, task_status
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
    root.mkdir(parents=True, exist_ok=True)
    _run_git(root, "init")
    _run_git(root, "config", "user.name", "Test User")
    _run_git(root, "config", "user.email", "test@example.com")
    _run_git(root, "config", "commit.gpgsign", "false")
    _run_git(root, "config", "core.hooksPath", ".githooks")


def _write_blueprint(
    root: Path,
    *,
    stacks: list[str] | None = None,
    harnesses: list[str] | None = None,
    protected_files: list[str] | None = None,
    tier1_max_lines: int = 30,
) -> Policy:
    data: dict[str, object] = {
        "schema_version": 1,
        "engine": ">=0.1,<0.2",
        "engine_source": "git+https://github.com/OWNER/ai-dev-blueprint",
        "stacks": ["python"] if stacks is None else stacks,
        "harnesses": [] if harnesses is None else harnesses,
        "protected_files": (
            [".blueprint.json", "pyproject.toml"]
            if protected_files is None
            else protected_files
        ),
        "tier1_max_lines": tier1_max_lines,
    }
    (root / ".blueprint.json").write_text(json.dumps(data), encoding="utf-8")
    return load_policy(root)


def _write_spec(
    root: Path,
    *,
    status: str = "APPROVED",
    name: str = "feat.md",
    touch: tuple[str, ...] = ("src/a.py", "+tests/test_a.py"),
) -> Path:
    (root / "docs" / "specs").mkdir(parents=True, exist_ok=True)
    spec = root / "docs" / "specs" / name
    touch_lines = "\n".join(f"  - {entry}" for entry in touch)
    spec.write_text(
        f"---\nstatus: {status}\ntier: 2\ntouch:\n{touch_lines}\n---\n# {name}\n",
        encoding="utf-8",
    )
    return spec


def _make_tree_writable(root: Path) -> None:
    for dirpath, _dirnames, filenames in os.walk(root):
        for name in filenames:
            path = Path(dirpath) / name
            try:
                os.chmod(path, stat.S_IREAD | stat.S_IWRITE | 0o644)
            except OSError:
                pass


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


def _run_hook(cwd: Path, harness: str, event: str, payload: dict[str, object]) -> tuple[int, str, str]:
    raw = json.dumps(payload).encode("utf-8")
    fake_stdin = io.TextIOWrapper(io.BytesIO(raw), encoding="utf-8")
    with mock.patch.object(cli.sys, "stdin", fake_stdin):
        return _run_cli(cwd, ["hook", harness, event])


def _setup_committed_repo(
    root: Path,
    *,
    stacks: list[str] | None = None,
    harnesses: list[str] | None = None,
    spec_name: str = "feat.md",
    spec_status: str = "APPROVED",
    tier1_max_lines: int = 30,
) -> Policy:
    _init_repo(root)
    policy = _write_blueprint(
        root,
        stacks=stacks,
        harnesses=harnesses,
        tier1_max_lines=tier1_max_lines,
    )
    (root / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
    (root / "src").mkdir(exist_ok=True)
    (root / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
    _write_spec(root, status=spec_status, name=spec_name)
    if harnesses:
        sync_adapters(root, policy)
    _run_git(root, "add", "-A")
    _run_git(root, "commit", "-m", "initial")
    return policy


class GitWorktreeHelpersTests(unittest.TestCase):
    def test_worktree_git_helpers_roundtrip_and_spaces(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            main_root = base / "my repo"
            try:
                _init_repo(main_root)
                (main_root / "a.txt").write_text("hi\n", encoding="utf-8")
                _run_git(main_root, "add", "-A")
                _run_git(main_root, "commit", "-m", "init")
                head = get_head_sha(main_root)
                assert head is not None

                self.assertFalse(is_linked_worktree(main_root))
                self.assertEqual(get_git_common_dir(main_root), get_git_dir(main_root))
                self.assertEqual(get_main_repo_root(main_root), main_root.resolve())
                self.assertFalse(branch_exists(main_root, "task/demo"))

                wt_path = base / "my repo-worktrees" / "wt 1"
                created = add_worktree(main_root, wt_path, "task/demo", head)
                self.assertEqual(created, wt_path.resolve())
                self.assertTrue(is_linked_worktree(created))
                self.assertEqual(get_git_common_dir(created), get_git_dir(main_root))
                self.assertEqual(get_main_repo_root(created), main_root.resolve())
                self.assertTrue(branch_exists(main_root, "task/demo"))

                wt_detached = base / "my repo-worktrees" / "detached"
                wt_detached.parent.mkdir(parents=True, exist_ok=True)
                _run_git(main_root, "worktree", "add", "--detach", str(wt_detached), head)

                entries = list_worktrees(main_root)
                self.assertEqual(len(entries), 3)
                self.assertIsInstance(entries[0], WorktreeInfo)
                self.assertEqual(entries[0].path, main_root.resolve())
                by_path = {e.path: e for e in entries}
                self.assertEqual(by_path[created].branch, "task/demo")
                self.assertEqual(by_path[created].head, head)
                self.assertIsNone(by_path[wt_detached.resolve()].branch)

                remove_worktree(main_root, wt_detached)
                remove_worktree(main_root, created)
                delete_branch(main_root, "task/demo")
                self.assertFalse(branch_exists(main_root, "task/demo"))
                self.assertEqual(len(list_worktrees(main_root)), 1)
            finally:
                _make_tree_writable(base)


class StateWorktreeCompatibilityTests(unittest.TestCase):
    def test_backward_compatible_parse_roundtrip_and_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            _init_repo(root)
            spath = state_path(root)
            spath.parent.mkdir(parents=True, exist_ok=True)

            legacy = {
                "schema": 1,
                "phase": "execute",
                "task_id": "20261205-1000-feat",
                "tier": 2,
                "spec": "docs/specs/feat.md",
                "spec_sha256": "abc",
                "base": "deadbeef",
                "executor": None,
                "unlocked": False,
                "started": "2026-12-05T10:00:00+07:00",
            }
            spath.write_text(json.dumps(legacy), encoding="utf-8")
            loaded = load_state(root)
            self.assertFalse(loaded.worktree)
            self.assertIsNone(loaded.worktree_branch)

            wt_state = TaskState(
                phase="execute",
                task_id="20261205-1000-feat",
                tier=2,
                spec="docs/specs/feat.md",
                spec_sha256="abc",
                base="deadbeef",
                unlocked=False,
                started="2026-12-05T10:00:00+07:00",
                worktree=True,
                worktree_branch="task/20261205-1000-feat",
            )
            save_state(root, wt_state)
            self.assertEqual(load_state(root), wt_state)

            reset = reset_state(root, preserve_unlocked=False)
            self.assertFalse(reset.worktree)
            self.assertIsNone(reset.worktree_branch)

            for bad in (
                {"schema": 1, "phase": "idle", "worktree": "yes"},
                {"schema": 1, "phase": "idle", "worktree_branch": 123},
            ):
                spath.write_text(json.dumps(bad), encoding="utf-8")
                with self.assertRaises(StateError):
                    load_state(root)


class WorktreeTier2E2ETests(unittest.TestCase):
    def test_tier2_worktree_end_to_end_and_ts_note(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            main_root = base / "demo"
            try:
                _setup_committed_repo(main_root, harnesses=["claude"], spec_name="auth.md")

                # Flag order `--worktree SPEC` works without consuming SPEC
                code, out, err = _run_cli(
                    main_root,
                    ["task", "start", "--worktree", "docs/specs/auth.md", "--executor", "anthropic/claude-x"],
                )
                self.assertEqual(code, cli.EXIT_OK, err)
                self.assertIn("Started task", out)
                self.assertIn("in worktree", out)
                wt_line = next(line for line in out.splitlines() if line.startswith("worktree: "))
                wt_root = Path(wt_line.split("worktree: ", 1)[1]).resolve()
                branch_name = f"task/{wt_root.name}"

                self.assertEqual(wt_root.parent, (base / "demo-worktrees").resolve())
                self.assertTrue(wt_root.is_dir())
                self.assertEqual(load_state(main_root).phase, "idle")
                wt_state = load_state(wt_root)
                self.assertEqual(wt_state.phase, "execute")
                self.assertEqual(wt_state.tier, 2)
                self.assertTrue(wt_state.worktree)
                self.assertEqual(wt_state.worktree_branch, branch_name)
                self.assertFalse(is_file_writable(wt_root / "pyproject.toml"))
                self.assertTrue(is_file_writable(main_root / "pyproject.toml"))

                code, status_out, err = _run_cli(wt_root, ["task", "status"])
                self.assertEqual(code, cli.EXIT_OK, err)
                self.assertIn("worktree: managed", status_out)
                self.assertIn(f"branch: {branch_name}", status_out)

                # Hook inside linked worktree resolves per-worktree state.json
                code, hook_out, err = _run_hook(
                    wt_root,
                    "claude",
                    "pre-edit",
                    {
                        "cwd": str(wt_root),
                        "tool_name": "Write",
                        "tool_input": {"file_path": str(wt_root / "src" / "sneaky.py")},
                    },
                )
                self.assertEqual(code, cli.EXIT_OK, err)
                self.assertEqual(
                    json.loads(hook_out)["hookSpecificOutput"]["permissionDecision"],
                    "deny",
                )

                # Out-of-scope edit fails verify; in-scope edit passes
                (wt_root / "src" / "sneaky.py").write_text("y = 1\n", encoding="utf-8")
                with mock.patch("ai_guard.core.verify._default_runner", return_value=(0, "ok")):
                    code, out, _ = _run_cli(wt_root, ["verify"])
                self.assertEqual(code, cli.EXIT_FAIL)
                self.assertIn("out-of-scope: src/sneaky.py", out)
                (wt_root / "src" / "sneaky.py").unlink()

                (wt_root / "src" / "a.py").write_text("x = 2\n", encoding="utf-8")
                (wt_root / "tests").mkdir()
                (wt_root / "tests" / "test_a.py").write_text("def test_ok(): pass\n", encoding="utf-8")
                with mock.patch("ai_guard.core.verify._default_runner", return_value=(0, "ok")):
                    code, out, _ = _run_cli(wt_root, ["verify"])
                self.assertEqual(code, cli.EXIT_OK, out)
                self.assertTrue(report_path(wt_root).is_file())

                code, out, err = _run_cli(wt_root, ["task", "review"])
                self.assertEqual(code, cli.EXIT_OK, err)
                bundle_text = review_bundle_path(wt_root).read_text(encoding="utf-8")
                bundle_fp = next(
                    line.split()[1] for line in bundle_text.splitlines() if line.startswith("fingerprint: ")
                )

                _run_git(wt_root, "add", "src/a.py", "tests/test_a.py")
                review_path(wt_root).write_text(
                    f"---\nverdict: pass\nreviewer: openai/gpt-x\ndiff_sha256: {bundle_fp}\n---\n## Findings\nOK\n",
                    encoding="utf-8",
                )
                with mock.patch("ai_guard.core.verify._default_runner", return_value=(0, "ok")):
                    code, out, err = _run_cli(wt_root, ["check", "--staged"])
                self.assertEqual(code, cli.EXIT_OK, out + err)
                _run_git(wt_root, "commit", "-m", "feat: auth")

                # Finish from main repo by task_id -> unlocks & removes worktree, keeps branch
                code, out, err = _run_cli(main_root, ["task", "done", "--worktree", wt_state.task_id or ""])
                self.assertEqual(code, cli.EXIT_OK, err)
                self.assertIn("removed worktree", out)
                self.assertIn(f"branch {branch_name} kept", out)
                self.assertFalse(wt_root.exists())
                self.assertFalse((base / "demo-worktrees").exists())
                self.assertTrue(branch_exists(main_root, branch_name))
                self.assertEqual(load_state(main_root).phase, "idle")

                # TS project without node_modules prints npm install note
                ts_repo = base / "ts-demo"
                ts_policy = _setup_committed_repo(ts_repo, stacks=["typescript"])
                ts_res = task_start(ts_repo, ts_policy, micro=True, worktree=True)
                self.assertTrue(ts_res.passed)
                self.assertIn("npm install", ts_res.message)
            finally:
                _make_tree_writable(base)


class WorktreeTier1E2ETests(unittest.TestCase):
    def test_tier1_micro_worktree_budget_and_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            main_root = base / "micro-repo"
            try:
                _setup_committed_repo(main_root, tier1_max_lines=3)
                code, out, err = _run_cli(main_root, ["task", "start", "--micro", "--worktree"])
                self.assertEqual(code, cli.EXIT_OK, err)
                wt_root = Path(
                    next(line for line in out.splitlines() if line.startswith("worktree: ")).split("worktree: ", 1)[1]
                ).resolve()

                (wt_root / "src" / "a.py").write_text("a = 1\nb = 2\nc = 3\nd = 4\ne = 5\n", encoding="utf-8")
                with mock.patch("ai_guard.core.verify._default_runner", return_value=(0, "ok")):
                    code, out, _ = _run_cli(wt_root, ["verify"])
                self.assertEqual(code, cli.EXIT_FAIL)
                self.assertIn("exceeds Tier 1 budget", out)

                (wt_root / "src" / "a.py").write_text("x = 2\n", encoding="utf-8")
                with mock.patch("ai_guard.core.verify._default_runner", return_value=(0, "ok")):
                    code, out, _ = _run_cli(wt_root, ["verify"])
                self.assertEqual(code, cli.EXIT_OK, out)
                _run_git(wt_root, "add", "src/a.py")
                _run_git(wt_root, "commit", "-m", "micro fix")

                code, out, err = _run_cli(main_root, ["task", "done", "--worktree", str(wt_root)])
                self.assertEqual(code, cli.EXIT_OK, err)
                self.assertFalse(wt_root.exists())
                self.assertTrue(branch_exists(main_root, f"task/{wt_root.name}"))
            finally:
                _make_tree_writable(base)


class ParallelWorktreeTests(unittest.TestCase):
    def test_parallel_worktrees_collision_suffixing_and_active_main_allowed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            main_root = base / "parallel-repo"
            try:
                policy = _setup_committed_repo(main_root)
                # Active task in main checkout must NOT block --worktree
                main_res = task_start(main_root, policy, micro=True)
                self.assertTrue(main_res.passed)

                fixed_now = datetime(2026, 12, 5, 15, 0, tzinfo=timezone.utc)
                r1 = task_start(
                    main_root,
                    policy,
                    spec_path="docs/specs/feat.md",
                    worktree=True,
                    now=fixed_now,
                )
                r2 = task_start(
                    main_root,
                    policy,
                    spec_path="docs/specs/feat.md",
                    worktree=True,
                    now=fixed_now,
                )
                self.assertTrue(r1.passed)
                self.assertTrue(r2.passed)
                assert r1.state is not None and r2.state is not None
                self.assertEqual(r1.state.task_id, "20261205-1500-feat")
                self.assertEqual(r2.state.task_id, "20261205-1500-feat-2")
                self.assertEqual(r2.state.worktree_branch, "task/20261205-1500-feat-2")

                # Pre-existing directory collision for -3 -> jumps to -4
                container = base / "parallel-repo-worktrees"
                (container / "20261205-1500-feat-3").mkdir(parents=True)
                r4 = task_start(
                    main_root,
                    policy,
                    spec_path="docs/specs/feat.md",
                    worktree=True,
                    now=fixed_now,
                )
                self.assertTrue(r4.passed)
                assert r4.state is not None
                self.assertEqual(r4.state.task_id, "20261205-1500-feat-4")
                self.assertEqual(load_state(main_root).task_id, main_res.state.task_id)  # type: ignore[union-attr]
            finally:
                _make_tree_writable(base)


class WorktreePreconditionsAndRollbackTests(unittest.TestCase):
    def test_dirty_main_nested_worktree_and_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            main_root = base / "pre-repo"
            try:
                policy = _setup_committed_repo(main_root)

                # Uncommitted APPROVED spec blocks --worktree
                _write_spec(main_root, status="APPROVED", name="uncommitted.md")
                dirty = task_start(
                    main_root,
                    policy,
                    spec_path="docs/specs/uncommitted.md",
                    worktree=True,
                )
                self.assertFalse(dirty.passed)
                self.assertIn("commit or stash first", dirty.message)
                self.assertIn("fix:", dirty.message)
                (main_root / "docs" / "specs" / "uncommitted.md").unlink()

                # Rollback if lock_repo raises after add_worktree
                fixed_now = datetime(2026, 12, 5, 16, 0, tzinfo=timezone.utc)
                with mock.patch("ai_guard.core.task.lock_repo", side_effect=OSError("lock boom")):
                    with self.assertRaises(OSError):
                        task_start(main_root, policy, micro=True, worktree=True, now=fixed_now)
                self.assertFalse((base / "pre-repo-worktrees" / "20261205-1600-micro").exists())
                self.assertFalse(branch_exists(main_root, "task/20261205-1600-micro"))

                # Nested --worktree inside linked worktree fails naming main checkout
                ok = task_start(main_root, policy, micro=True, worktree=True, now=fixed_now)
                self.assertTrue(ok.passed)
                wt_root = base / "pre-repo-worktrees" / "20261205-1600-micro"
                nested = task_start(wt_root, policy, micro=True, worktree=True)
                self.assertFalse(nested.passed)
                self.assertIn("fix:", nested.message)
                self.assertIn(str(main_root.resolve()), nested.message)
            finally:
                _make_tree_writable(base)


class WorktreeAbortTests(unittest.TestCase):
    def test_abort_clean_dirty_committed_and_corrupt_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            main_root = base / "abort-repo"
            try:
                policy = _setup_committed_repo(main_root)
                t0 = datetime(2026, 12, 5, 17, 0, tzinfo=timezone.utc)

                # 1) Clean abort -> removes worktree & deletes empty branch
                r1 = task_start(main_root, policy, micro=True, worktree=True, now=t0)
                self.assertTrue(r1.passed)
                wt1 = (base / "abort-repo-worktrees" / "20261205-1700-micro").resolve()
                res1 = task_done(main_root, abort=True, worktree_target="20261205-1700-micro", policy=policy)
                self.assertTrue(res1.passed)
                self.assertFalse(wt1.exists())
                self.assertFalse(branch_exists(main_root, "task/20261205-1700-micro"))

                # 2) Dirty abort -> preserves worktree & branch with manual fix:
                r2 = task_start(main_root, policy, micro=True, worktree=True, now=t0)
                self.assertTrue(r2.passed)
                wt2 = (base / "abort-repo-worktrees" / "20261205-1700-micro").resolve()
                (wt2 / "src" / "a.py").write_text("dirty = True\n", encoding="utf-8")
                res2 = task_done(main_root, abort=True, worktree_target=str(wt2), policy=policy)
                self.assertTrue(res2.passed)
                self.assertTrue(wt2.exists())
                self.assertTrue(branch_exists(main_root, "task/20261205-1700-micro"))
                self.assertIn("uncommitted changes", res2.warnings[0])
                self.assertIn("git worktree remove --force", res2.warnings[0])
                self.assertEqual(load_state(wt2).phase, "idle")

                # 3) Commit since base abort -> preserves worktree & branch
                t1 = datetime(2026, 12, 5, 17, 1, tzinfo=timezone.utc)
                r3 = task_start(main_root, policy, micro=True, worktree=True, now=t1)
                self.assertTrue(r3.passed)
                wt3 = (base / "abort-repo-worktrees" / "20261205-1701-micro").resolve()
                (wt3 / "src" / "a.py").write_text("x = 42\n", encoding="utf-8")
                _run_git(wt3, "add", "src/a.py")
                _run_git(wt3, "commit", "-m", "wip commit")
                res3 = task_done(main_root, abort=True, worktree_target=str(wt3), policy=policy)
                self.assertTrue(res3.passed)
                self.assertTrue(wt3.exists())
                self.assertTrue(branch_exists(main_root, "task/20261205-1701-micro"))
                self.assertIn("commits since base", res3.warnings[0])

                # 4) Corrupt state.json inside managed worktree -> reset only, keep worktree & branch
                t2 = datetime(2026, 12, 5, 17, 2, tzinfo=timezone.utc)
                r4 = task_start(main_root, policy, micro=True, worktree=True, now=t2)
                self.assertTrue(r4.passed)
                wt4 = (base / "abort-repo-worktrees" / "20261205-1702-micro").resolve()
                state_path(wt4).write_text("{corrupt", encoding="utf-8")
                res4 = task_done(main_root, abort=True, worktree_target=str(wt4), policy=policy)
                self.assertTrue(res4.passed)
                self.assertTrue(wt4.exists())
                self.assertTrue(branch_exists(main_root, "task/20261205-1702-micro"))
                self.assertEqual(load_state(wt4).phase, "idle")
            finally:
                _make_tree_writable(base)


class ManualWorktreeProtectionTests(unittest.TestCase):
    def test_manual_git_worktree_never_deleted_and_target_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            main_root = base / "manual-repo"
            try:
                policy = _setup_committed_repo(main_root)
                head = get_head_sha(main_root)
                assert head is not None
                manual_wt = add_worktree(main_root, base / "manual-wt", "manual-branch", head)

                # Plain task start / done inside manual worktree never removes it
                started = task_start(manual_wt, policy, micro=True)
                self.assertTrue(started.passed)
                (manual_wt / "src" / "a.py").write_text("x = 7\n", encoding="utf-8")
                _run_git(manual_wt, "add", "src/a.py")
                _run_git(manual_wt, "commit", "-m", "manual commit")
                done_res = task_done(manual_wt, policy=policy)
                self.assertTrue(done_res.passed)
                self.assertTrue(manual_wt.exists())
                self.assertTrue(branch_exists(main_root, "manual-branch"))

                # Plain task done --abort inside manual worktree never removes it
                started2 = task_start(manual_wt, policy, micro=True)
                self.assertTrue(started2.passed)
                aborted = task_done(manual_wt, abort=True, policy=policy)
                self.assertTrue(aborted.passed)
                self.assertTrue(manual_wt.exists())

                # Targeting manual worktree via --worktree is refused
                refused = task_done(main_root, worktree_target="manual-branch", policy=policy)
                self.assertFalse(refused.passed)
                self.assertIn("not managed by ai-guard", refused.message)
                self.assertIn("fix:", refused.message)
                self.assertTrue(manual_wt.exists())
            finally:
                _make_tree_writable(base)


class WorktreeCleanupEdgeCasesTests(unittest.TestCase):
    def test_target_lookup_windows_cwd_lock_and_posix_cwd_warning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            main_root = base / "edge repo"
            try:
                policy = _setup_committed_repo(main_root)

                not_found = task_done(main_root, worktree_target="missing-wt", policy=policy)
                self.assertFalse(not_found.passed)
                self.assertIn("fix:", not_found.message)

                # Windows CWD lock simulation on normal done
                t0 = datetime(2026, 12, 5, 18, 0, tzinfo=timezone.utc)
                r1 = task_start(main_root, policy, micro=True, worktree=True, now=t0)
                self.assertTrue(r1.passed)
                wt1 = (base / "edge repo-worktrees" / "20261205-1800-micro").resolve()
                (wt1 / "src" / "a.py").write_text("x = 9\n", encoding="utf-8")
                _run_git(wt1, "add", "src/a.py")
                _run_git(wt1, "commit", "-m", "work")

                with mock.patch("ai_guard.core.task.remove_worktree", side_effect=GitError("Directory not empty")):
                    cwd_locked = task_done(wt1, policy=policy, cwd=wt1)
                self.assertTrue(cwd_locked.passed)
                self.assertEqual(load_state(wt1).phase, "idle")
                self.assertTrue(load_state(wt1).unlocked)
                self.assertTrue(is_file_writable(wt1 / "pyproject.toml"))
                self.assertIn("git worktree remove", cwd_locked.warnings[0])
                self.assertIn("fix:", cwd_locked.warnings[0])

                # Windows CWD lock simulation on clean abort
                t1 = datetime(2026, 12, 5, 18, 1, tzinfo=timezone.utc)
                r2 = task_start(main_root, policy, micro=True, worktree=True, now=t1)
                self.assertTrue(r2.passed)
                wt2 = (base / "edge repo-worktrees" / "20261205-1801-micro").resolve()
                with mock.patch("ai_guard.core.task.remove_worktree", side_effect=GitError("Permission denied")):
                    abort_locked = task_done(wt2, abort=True, policy=policy, cwd=wt2)
                self.assertTrue(abort_locked.passed)
                self.assertEqual(load_state(wt2).phase, "idle")
                self.assertTrue(abort_locked.warnings)
                self.assertIn("git branch -d", abort_locked.warnings[0])

                # Clean removal when cwd was inside target worktree (POSIX scenario)
                t2 = datetime(2026, 12, 5, 18, 2, tzinfo=timezone.utc)
                r3 = task_start(main_root, policy, micro=True, worktree=True, now=t2)
                self.assertTrue(r3.passed)
                wt3 = (base / "edge repo-worktrees" / "20261205-1802-micro").resolve()
                clean_abort = task_done(
                    main_root,
                    abort=True,
                    worktree_target="20261205-1802-micro",
                    policy=policy,
                    cwd=wt3,
                )
                self.assertTrue(clean_abort.passed, clean_abort.message)
                self.assertFalse(wt3.exists())
                self.assertTrue(any("current shell directory was removed" in w for w in clean_abort.warnings))

                # Resolve by branch name without `task/` prefix on wt2 (re-mark execute)
                save_state(
                    wt2,
                    TaskState(
                        phase="execute",
                        task_id="20261205-1801-micro",
                        tier=1,
                        base=r2.state.base,  # type: ignore[union-attr]
                        unlocked=False,
                        worktree=True,
                        worktree_branch="task/20261205-1801-micro",
                    ),
                )
                lock_repo(wt2, policy)
                by_branch = task_done(
                    main_root,
                    abort=True,
                    worktree_target="20261205-1801-micro",
                    policy=policy,
                )
                self.assertTrue(by_branch.passed, by_branch.message)
                self.assertFalse(wt2.exists())

                # Resolve by full branch name `task/...` on remaining wt1
                save_state(
                    wt1,
                    TaskState(
                        phase="execute",
                        task_id="20261205-1800-micro",
                        tier=1,
                        base=r1.state.base,  # type: ignore[union-attr]
                        unlocked=False,
                        worktree=True,
                        worktree_branch="task/20261205-1800-micro",
                    ),
                )
                lock_repo(wt1, policy)
                by_full_branch = task_done(
                    main_root,
                    worktree_target="task/20261205-1800-micro",
                    policy=policy,
                )
                self.assertTrue(by_full_branch.passed, by_full_branch.message)
                self.assertFalse(wt1.exists())

                # Ambiguous target across two linked worktrees -> fails with fix:
                head = get_head_sha(main_root)
                assert head is not None
                amb_a = add_worktree(main_root, base / "amb-a", "branch-a", head)
                amb_b = add_worktree(main_root, base / "amb-b", "dup", head)
                save_state(
                    amb_a,
                    TaskState(
                        phase="execute",
                        task_id="dup",
                        tier=1,
                        base=head,
                        worktree=True,
                        worktree_branch="branch-a",
                    ),
                )
                save_state(
                    amb_b,
                    TaskState(
                        phase="execute",
                        task_id="other",
                        tier=1,
                        base=head,
                        worktree=True,
                        worktree_branch="dup",
                    ),
                )
                amb_res = task_done(main_root, abort=True, worktree_target="dup", policy=policy)
                self.assertFalse(amb_res.passed)
                self.assertIn("ambiguous", amb_res.message)
                self.assertIn("fix:", amb_res.message)

                agents_md = Path(__file__).resolve().parents[2] / "template" / "AGENTS.md"
                self.assertLess(len(agents_md.read_text(encoding="utf-8").splitlines()), 120)
            finally:
                _make_tree_writable(base)


if __name__ == "__main__":
    unittest.main()
