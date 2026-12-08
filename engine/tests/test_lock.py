"""Unit and integration tests for ai_guard.core.state and ai_guard.core.lock."""

from __future__ import annotations

import contextlib
import io
import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ai_guard import cli
from ai_guard.core.lock import (
    ROOT_PERMISSION_WARNING,
    WSL_METADATA_WARNING,
    detect_environment_warnings,
    format_lock_result,
    format_status,
    format_unlock_result,
    get_lock_status,
    is_file_writable,
    lock_repo,
    unlock_repo,
)
from ai_guard.core.policy import load_policy
from ai_guard.core.state import (
    StateError,
    TaskState,
    load_state,
    reset_state,
    save_state,
    set_unlocked,
    state_path,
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


def _write_blueprint(root: Path, overrides: dict[str, object] | None = None) -> None:
    data: dict[str, object] = {
        "schema_version": 1,
        "engine": ">=0.1,<0.2",
        "engine_source": "git+https://github.com/OWNER/ai-dev-blueprint",
        "stacks": ["python"],
        "harnesses": ["antigravity", "claude"],
        "protected_files": [".githooks/*", "pyproject.toml"],
    }
    if overrides:
        data.update(overrides)
    (root / ".blueprint.json").write_text(json.dumps(data), encoding="utf-8")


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


class StateTests(unittest.TestCase):
    def test_missing_state_returns_idle_and_locked_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root)
            state = load_state(root)
            self.assertEqual(state, TaskState())
            self.assertEqual(state.phase, "idle")
            self.assertFalse(state.unlocked)
            self.assertEqual(
                state_path(root),
                (root / ".git" / "ai-guard" / "state.json").resolve(),
            )

    def test_save_load_roundtrip_and_set_unlocked_preserves_task_fields(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root)
            original = TaskState(
                schema=1,
                phase="execute",
                task_id="20261129-1700-s1",
                tier=2,
                spec="docs/specs/guardrails-lock.md",
                spec_sha256="abc123",
                base="deadbeef",
                executor="anthropic/claude",
                unlocked=False,
                started="2026-11-29T17:00:00+07:00",
            )
            saved = save_state(root, original)
            self.assertTrue(saved.is_file())
            self.assertEqual(load_state(root), original)

            unlocked_state = set_unlocked(root, True)
            self.assertTrue(unlocked_state.unlocked)
            self.assertEqual(unlocked_state.phase, "execute")
            self.assertEqual(unlocked_state.task_id, "20261129-1700-s1")
            self.assertEqual(unlocked_state.spec_sha256, "abc123")

            relocked_state = set_unlocked(root, False)
            self.assertFalse(relocked_state.unlocked)
            self.assertEqual(relocked_state, original)

    def test_invalid_state_raises_state_error_and_cli_exits_three(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root)
            _write_blueprint(root)
            spath = state_path(root)
            spath.parent.mkdir(parents=True, exist_ok=True)

            bad_payloads = [
                "{bad json",
                json.dumps([1, 2, 3]),
                json.dumps({"schema": 2, "phase": "idle"}),
                json.dumps({"schema": True, "phase": "idle"}),
                json.dumps({"schema": 1, "phase": "bogus"}),
                json.dumps({"schema": 1, "phase": "idle", "unlocked": "yes"}),
                json.dumps({"schema": 1, "phase": "idle", "tier": "2"}),
                json.dumps({"schema": 1, "phase": "idle", "spec": 42}),
            ]
            for payload in bad_payloads:
                with self.subTest(payload=payload):
                    spath.write_text(payload, encoding="utf-8")
                    with self.assertRaises(StateError):
                        load_state(root)

            spath.write_text('{"schema": 99, "phase": "idle"}', encoding="utf-8")
            code, _stdout, stderr = _run_cli(root, ["status"])
            self.assertEqual(code, cli.EXIT_CONFIG)
            self.assertIn("schema", stderr)
            self.assertIn("task done --abort", stderr)

    def test_reset_state_preserves_lock_when_valid_and_recovers_from_corrupt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root)

            save_state(
                root,
                TaskState(phase="execute", task_id="t1", tier=1, unlocked=True),
            )
            recovered = reset_state(root)
            self.assertEqual(recovered.phase, "idle")
            self.assertTrue(recovered.unlocked)
            self.assertIsNone(recovered.task_id)

            spath = state_path(root)
            spath.write_text("{not valid json", encoding="utf-8")
            with self.assertRaises(StateError) as ctx:
                load_state(root)
            self.assertIn("task done --abort", str(ctx.exception))

            from_corrupt = reset_state(root)
            self.assertEqual(from_corrupt, TaskState(unlocked=False))
            self.assertEqual(load_state(root), TaskState(unlocked=False))

    def test_task_state_auto_flag_roundtrip_compat_validation_and_reset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root)

            # Backward-compatible load when legacy state.json omits "auto"
            spath = state_path(root)
            spath.parent.mkdir(parents=True, exist_ok=True)
            spath.write_text(
                json.dumps({"schema": 1, "phase": "execute", "task_id": "t1", "tier": 2}),
                encoding="utf-8",
            )
            loaded_legacy = load_state(root)
            self.assertFalse(loaded_legacy.auto)

            # Roundtrip with auto=True and reset_state clears auto=False
            auto_state = TaskState(
                schema=1,
                phase="execute",
                task_id="20261208-1200-feat",
                tier=2,
                worktree=True,
                worktree_branch="ai/20261208-1200-feat",
                auto=True,
            )
            save_state(root, auto_state)
            self.assertTrue(load_state(root).auto)
            reset = reset_state(root)
            self.assertFalse(reset.auto)

            # Strict bool validation
            spath.write_text(
                json.dumps({"schema": 1, "phase": "idle", "auto": "true"}),
                encoding="utf-8",
            )
            with self.assertRaises(StateError) as ctx:
                load_state(root)
            self.assertIn("'auto' must be a boolean", str(ctx.exception))


class LockAndUnlockTests(unittest.TestCase):
    def test_lock_and_unlock_real_permissions_and_idempotence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            try:
                _init_repo(root)
                _write_blueprint(root, {"protected_files": [".githooks/*", "pyproject.toml"]})
                (root / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
                (root / ".githooks").mkdir()
                hook = root / ".githooks" / "pre-commit"
                hook.write_text("#!/bin/sh\nai-guard check --staged\n", encoding="utf-8")
                if os.name != "nt":
                    os.chmod(hook, 0o755)

                policy = load_policy(root)
                res1 = lock_repo(root, policy)
                self.assertFalse(res1.state.unlocked)
                self.assertEqual(
                    res1.locked_files,
                    (".blueprint.json", ".githooks/pre-commit", "pyproject.toml"),
                )
                self.assertEqual(res1.unmatched_patterns, ())

                # Idempotent re-lock
                res2 = lock_repo(root, policy)
                self.assertEqual(res2.locked_files, res1.locked_files)
                self.assertFalse(res2.state.unlocked)

                if getattr(os, "geteuid", lambda: 1000)() != 0:
                    with self.assertRaises(PermissionError):
                        with open(root / "pyproject.toml", "w", encoding="utf-8") as fh:
                            fh.write("sneaky\n")

                if os.name != "nt":
                    mode = stat.S_IMODE(hook.stat().st_mode)
                    self.assertEqual(mode & 0o111, 0o111)
                    self.assertEqual(mode & 0o222, 0)

                unlocked = unlock_repo(root, policy)
                self.assertTrue(unlocked.state.unlocked)
                with open(root / "pyproject.toml", "w", encoding="utf-8") as fh:
                    fh.write("[project]\nname='updated'\n")

                if os.name != "nt":
                    mode_after = stat.S_IMODE(hook.stat().st_mode)
                    self.assertEqual(mode_after & 0o300, 0o300)
            finally:
                _make_tree_writable(root)

    def test_posix_chmod_math_preserves_exec_bit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root)
            _write_blueprint(root, {"protected_files": [".githooks/*"]})
            (root / ".githooks").mkdir()
            hook = root / ".githooks" / "pre-commit"
            hook.write_text("#!/bin/sh\n", encoding="utf-8")
            policy = load_policy(root)

            fake_stat = mock.Mock(st_mode=stat.S_IFREG | 0o755)
            ro_stat = mock.Mock(st_mode=stat.S_IFREG | 0o555)
            calls: list[tuple[Path, int]] = []
            real_stat = Path.stat
            mocked_targets = {hook, root / ".blueprint.json"}

            def record_chmod(path: Path | str, mode: int) -> None:
                calls.append((Path(path), mode))

            def make_stat(stub: object):
                def _stat(self: Path, *, follow_symlinks: bool = True):
                    if self in mocked_targets:
                        return stub
                    return real_stat(self, follow_symlinks=follow_symlinks)
                return _stat

            with (
                mock.patch.object(Path, "stat", autospec=True, side_effect=make_stat(fake_stat)),
                mock.patch("ai_guard.core.lock.os.chmod", side_effect=record_chmod),
            ):
                lock_res = lock_repo(root, policy, is_windows=False)

            self.assertEqual(lock_res.still_writable, (".blueprint.json", ".githooks/pre-commit"))
            self.assertIn("filesystem ignores permissions", lock_res.warnings[0])
            chmod_map = dict(calls)
            self.assertEqual(chmod_map[hook], 0o555)
            self.assertEqual(chmod_map[root / ".blueprint.json"], 0o555)

            calls.clear()
            with (
                mock.patch.object(Path, "stat", autospec=True, side_effect=make_stat(ro_stat)),
                mock.patch("ai_guard.core.lock.os.chmod", side_effect=record_chmod),
            ):
                unlock_repo(root, policy, is_windows=False)
            chmod_map_unlock = dict(calls)
            self.assertEqual(chmod_map_unlock[hook], 0o755)

    def test_unmatched_globs_deleted_file_and_directories_skipped_with_notice(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            try:
                _init_repo(root)
                _write_blueprint(
                    root,
                    {
                        "protected_files": [
                            "pyproject.toml",
                            "deleted.txt",
                            "docs/prompts/*",
                        ]
                    },
                )
                (root / "docs" / "prompts").mkdir(parents=True)
                policy = load_policy(root)

                lock_res = lock_repo(root, policy)
                self.assertEqual(lock_res.locked_files, (".blueprint.json",))
                self.assertEqual(
                    lock_res.unmatched_patterns,
                    ("pyproject.toml", "deleted.txt", "docs/prompts/*"),
                )
                lock_text = format_lock_result(lock_res)
                self.assertIn("Locked 1 protected file(s).", lock_text)
                self.assertIn("notice: pattern matched no files: deleted.txt", lock_text)

                unlock_res = unlock_repo(root, policy)
                unlock_text = format_unlock_result(unlock_res)
                self.assertIn("Unlocked 1 protected file(s).", unlock_text)
                self.assertIn("notice: pattern matched no files: pyproject.toml", unlock_text)
            finally:
                _make_tree_writable(root)


class EnvironmentWarningsTests(unittest.TestCase):
    def test_wsl_and_root_warnings_with_injected_proc_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc_dir = Path(tmp)
            proc_ver = proc_dir / "version"
            proc_mounts = proc_dir / "mounts"

            proc_ver.write_text(
                "Linux version 5.15.146.1-microsoft-standard-WSL2", encoding="utf-8"
            )
            proc_mounts.write_text(
                "/dev/sdc / ext4 rw,relatime 0 0\n"
                "D:\\ /mnt/d drvfs rw,noatime 0 0\n"
                "C:\\ /mnt/c drvfs rw,noatime,metadata 0 0\n",
                encoding="utf-8",
            )

            # /mnt/d lacks metadata -> WSL warning.
            warnings_d = detect_environment_warnings(
                Path("/mnt/d/project/repo"),
                proc_version_path=proc_ver,
                proc_mounts_path=proc_mounts,
                euid=1000,
            )
            self.assertEqual(warnings_d, (WSL_METADATA_WARNING,))

            # /mnt/c has metadata -> no WSL warning.
            warnings_c = detect_environment_warnings(
                Path("/mnt/c/project/repo"),
                proc_version_path=proc_ver,
                proc_mounts_path=proc_mounts,
                euid=1000,
            )
            self.assertEqual(warnings_c, ())

            # /home/user/repo (ext4, not under /mnt/) -> no WSL warning.
            warnings_ext4 = detect_environment_warnings(
                Path("/home/user/repo"),
                proc_version_path=proc_ver,
                proc_mounts_path=proc_mounts,
                euid=1000,
            )
            self.assertEqual(warnings_ext4, ())

            # Root (euid=0) triggers root warning even on ext4.
            warnings_root = detect_environment_warnings(
                Path("/home/user/repo"),
                proc_version_path=proc_ver,
                proc_mounts_path=proc_mounts,
                euid=0,
            )
            self.assertEqual(warnings_root, (ROOT_PERMISSION_WARNING,))

            # Longest mountpoint wins: / has metadata, /mnt/d does not -> warns.
            proc_mounts.write_text(
                "/dev/sdc / ext4 rw,metadata 0 0\n"
                "D:\\ /mnt/d drvfs rw,noatime 0 0\n",
                encoding="utf-8",
            )
            warnings_longest = detect_environment_warnings(
                Path("/mnt/d/repo"),
                proc_version_path=proc_ver,
                proc_mounts_path=proc_mounts,
                euid=1000,
            )
            self.assertEqual(warnings_longest, (WSL_METADATA_WARNING,))

            # Non-WSL kernel -> no WSL warning even under /mnt/.
            proc_ver.write_text("Linux version 6.8.0-generic", encoding="utf-8")
            warnings_linux = detect_environment_warnings(
                Path("/mnt/d/repo"),
                proc_version_path=proc_ver,
                proc_mounts_path=proc_mounts,
                euid=1000,
            )
            self.assertEqual(warnings_linux, ())


class StatusAndCliTests(unittest.TestCase):
    def test_status_formatting_and_cli_roundtrip_from_subdir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            try:
                _init_repo(root)
                _write_blueprint(root, {"protected_files": ["pyproject.toml"]})
                (root / "pyproject.toml").write_text("x = 1\n", encoding="utf-8")
                subdir = root / "src" / "pkg"
                subdir.mkdir(parents=True)

                code, out_lock, _err = _run_cli(subdir, ["lock"])
                self.assertEqual(code, cli.EXIT_OK)
                self.assertIn("Locked 2 protected file(s).", out_lock)

                code, out_status, _err = _run_cli(subdir, ["status"])
                self.assertEqual(code, cli.EXIT_OK)
                self.assertIn("phase: idle", out_status)
                self.assertIn("lock: locked", out_status)
                self.assertIn(".blueprint.json: writable=false expected=false", out_status)
                self.assertIn("pyproject.toml: writable=false expected=false", out_status)
                if os.name == "nt":
                    self.assertIn("run ai-guard unlock first", out_status)

                policy = load_policy(root)
                posix_status = get_lock_status(root, policy, is_windows=False)
                self.assertFalse(posix_status.windows_hint)
                self.assertNotIn("run ai-guard unlock first", format_status(posix_status))

                code, out_unlock, _err = _run_cli(subdir, ["unlock"])
                self.assertEqual(code, cli.EXIT_OK)
                self.assertIn("Unlocked 2 protected file(s).", out_unlock)

                win_unlocked = get_lock_status(root, policy, is_windows=True)
                self.assertFalse(win_unlocked.windows_hint)
                self.assertTrue(is_file_writable(root / "pyproject.toml", is_windows=True))
            finally:
                _make_tree_writable(root)


if __name__ == "__main__":
    unittest.main()
