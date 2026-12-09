"""Unit tests for ai_guard.doctor."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from collections.abc import Callable, Sequence
from pathlib import Path

from ai_guard.adapters import DRIFT_FIX_HINT, sync_adapters
from ai_guard.core.lock import lock_repo, unlock_repo
from ai_guard.core.policy import load_policy
from ai_guard.core.state import TaskState, save_state, state_path
from ai_guard.doctor import (
    DoctorCheck,
    DoctorProbes,
    DoctorResult,
    format_doctor_report,
    run_doctor,
)


def _make_tree_writable(root: Path) -> None:
    for dirpath, _dirnames, filenames in os.walk(root):
        for filename in filenames:
            path = Path(dirpath) / filename
            try:
                os.chmod(path, 0o644)
            except OSError:
                pass


def _init_repo(
    root: Path,
    *,
    hooks_path: str | None = ".githooks",
    with_commit: bool = True,
) -> None:
    subprocess.run(
        ["git", "init"],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    )
    for key, val in (
        ("user.name", "Test User"),
        ("user.email", "test@example.com"),
        ("commit.gpgsign", "false"),
    ):
        subprocess.run(
            ["git", "config", key, val],
            cwd=root,
            check=True,
            capture_output=True,
            text=True,
        )
    if hooks_path is not None:
        subprocess.run(
            ["git", "config", "core.hooksPath", hooks_path],
            cwd=root,
            check=True,
            capture_output=True,
            text=True,
        )
    if with_commit:
        (root / "README.md").write_text("# Demo\n", encoding="utf-8")
        subprocess.run(
            ["git", "add", "README.md"],
            cwd=root,
            check=True,
            capture_output=True,
            text=True,
        )
        subprocess.run(
            ["git", "commit", "-m", "initial"],
            cwd=root,
            check=True,
            capture_output=True,
            text=True,
        )


def _write_blueprint(
    root: Path,
    overrides: dict[str, object] | None = None,
) -> Path:
    data: dict[str, object] = {
        "schema_version": 1,
        "engine": ">=0.1,<0.2",
        "engine_source": "git+https://github.com/OWNER/ai-dev-blueprint",
        "stacks": ["python"],
        "harnesses": ["claude", "antigravity"],
        "protected_files": ["pyproject.toml"],
    }
    if overrides:
        data.update(overrides)
    path = root / ".blueprint.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _healthy_probes(
    tmp_dir: Path,
    *,
    which_map: dict[str, str | None] | None = None,
    euid: int | None = 1000,
    env_repo_path: Path | None = None,
    proc_version_text: str = "Linux version 6.8.0-generic",
    proc_mounts_text: str = "/dev/sda1 / ext4 rw 0 0\n",
    run_command: Callable[[Sequence[str], Path], tuple[int, str]] | None = None,
    gh_runner: Callable[[Sequence[str], Path], tuple[int, str, str]] | None = None,
) -> DoctorProbes:
    proc_ver = tmp_dir / "_proc_version"
    proc_mounts = tmp_dir / "_proc_mounts"
    proc_ver.write_text(proc_version_text, encoding="utf-8")
    proc_mounts.write_text(proc_mounts_text, encoding="utf-8")
    tools = {"git": "/usr/bin/git", "uv": "/usr/bin/uv"}
    if which_map is not None:
        tools.update(which_map)
    return DoctorProbes(
        which=lambda name: tools.get(name),
        proc_version_path=proc_ver,
        proc_mounts_path=proc_mounts,
        euid=euid,
        env_repo_path=env_repo_path,
        run_command=run_command,
        gh_runner=gh_runner,
    )


class DoctorTests(unittest.TestCase):
    def _assert_actionable(self, result: DoctorResult) -> str:
        report = format_doctor_report(result)
        lines = report.splitlines()
        for check in result.checks:
            if check.status in ("warn", "fail"):
                self.assertIsNotNone(check.fix)
                assert check.fix is not None
                self.assertTrue(check.fix.strip())
                header = f"[{check.status}] {check.name}: {check.detail}"
                self.assertIn(header, lines)
                idx = lines.index(header)
                self.assertLess(idx + 1, len(lines))
                self.assertEqual(lines[idx + 1], f"  fix: {check.fix}")
        return report

    def _by_name(self, result: DoctorResult, name: str) -> list[DoctorCheck]:
        return [c for c in result.checks if c.name == name]

    def test_doctor_check_requires_fix_for_warn_and_fail(self) -> None:
        ok_check = DoctorCheck("git", "ok", "/usr/bin/git")
        self.assertIsNone(ok_check.fix)

        for status in ("warn", "fail"):
            with self.subTest(status=status):
                with self.assertRaises(ValueError):
                    DoctorCheck("x", status, "broken", fix=None)
                with self.assertRaises(ValueError):
                    DoctorCheck("x", status, "broken", fix="   ")

    def test_healthy_local_repo_with_claude_and_antigravity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "repo"
            root.mkdir()
            try:
                _init_repo(root)
                _write_blueprint(root, {"harnesses": ["claude", "antigravity"]})
                (root / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
                policy = load_policy(root)
                self.assertTrue(sync_adapters(root, policy).passed)
                lock_repo(root, policy)

                res = run_doctor(
                    root,
                    engine_version="0.1.5",
                    probes=_healthy_probes(base),
                )
                report = self._assert_actionable(res)
                self.assertTrue(res.passed, report)
                by_name = {c.name: c for c in res.checks}
                for expected_ok in (
                    "engine",
                    "git",
                    "uv",
                    "hooks-path",
                    "protected-files",
                    "filesystem",
                    "adapter-drift",
                    "harness:claude",
                    "harness:antigravity",
                    "task-state",
                ):
                    self.assertEqual(by_name[expected_ok].status, "ok", expected_ok)

                self.assertEqual(by_name["antigravity-policy"].status, "warn")
                self.assertIn("Summary: 10 ok, 1 warn, 0 fail", report)
            finally:
                _make_tree_writable(base)

    def test_healthy_local_repo_generic_and_empty_harnesses(self) -> None:
        for harnesses in (["generic"], []):
            with self.subTest(harnesses=harnesses), tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                root = base / "repo"
                root.mkdir()
                try:
                    _init_repo(root)
                    _write_blueprint(root, {"harnesses": harnesses})
                    (root / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
                    policy = load_policy(root)
                    lock_repo(root, policy)

                    res = run_doctor(
                        root,
                        engine_version="0.1.0",
                        probes=_healthy_probes(base),
                    )
                    report = self._assert_actionable(res)
                    self.assertTrue(res.passed, report)
                    self.assertEqual(self._by_name(res, "antigravity-policy"), [])
                    generic = self._by_name(res, "harness:generic")[0]
                    self.assertEqual(generic.status, "ok")
                    self.assertIn("L0, L1, L4-L6", generic.detail)
                    self.assertIn("0 warn, 0 fail", report)
                finally:
                    _make_tree_writable(base)

    def test_ci_mode_skips_local_only_checks_and_flags_ci_failures(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "repo"
            root.mkdir()
            try:
                # Deliberately broken local-only state: no hooksPath, writable files,
                # euid=0, antigravity enabled, corrupt state.json.
                _init_repo(root, hooks_path=None)
                _write_blueprint(root, {"harnesses": ["antigravity"]})
                (root / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
                policy = load_policy(root)
                self.assertTrue(sync_adapters(root, policy).passed)
                spath = state_path(root)
                spath.parent.mkdir(parents=True, exist_ok=True)
                spath.write_text("{corrupt", encoding="utf-8")

                res = run_doctor(
                    root,
                    ci=True,
                    engine_version="0.1.2",
                    probes=_healthy_probes(base, euid=0),
                )
                report = self._assert_actionable(res)
                self.assertTrue(res.passed, report)
                self.assertEqual(
                    [c.name for c in res.checks],
                    ["engine", "git", "uv", "adapter-drift"],
                )

                # Drift in --ci fails.
                (root / ".agents" / "hooks.json").write_text("{}\n", encoding="utf-8")
                bad_res = run_doctor(
                    root,
                    ci=True,
                    engine_version="0.1.2",
                    probes=_healthy_probes(base),
                )
                self._assert_actionable(bad_res)
                self.assertFalse(bad_res.passed)
                self.assertEqual(self._by_name(bad_res, "adapter-drift")[0].status, "fail")
            finally:
                _make_tree_writable(base)

    def test_engine_compatibility_and_policy_failures(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            outside = base / "outside"
            outside.mkdir()
            res_out = run_doctor(outside, probes=_healthy_probes(base))
            self._assert_actionable(res_out)
            self.assertFalse(res_out.passed)
            self.assertEqual(self._by_name(res_out, "repo")[0].status, "fail")

            root = base / "repo"
            root.mkdir()
            _init_repo(root)

            # Missing .blueprint.json
            res_missing = run_doctor(root, probes=_healthy_probes(base))
            self._assert_actionable(res_missing)
            self.assertFalse(res_missing.passed)
            eng_missing = self._by_name(res_missing, "engine")[0]
            self.assertEqual(eng_missing.status, "fail")
            self.assertIn(".blueprint.json", eng_missing.fix or "")

            # Unsupported schema_version
            _write_blueprint(root, {"schema_version": 99})
            res_schema = run_doctor(root, probes=_healthy_probes(base))
            self._assert_actionable(res_schema)
            self.assertFalse(res_schema.passed)
            eng_schema = self._by_name(res_schema, "engine")[0]
            self.assertIn("schema_version", eng_schema.detail)

            # Incompatible engine range still runs remaining checks
            _write_blueprint(root, {"harnesses": ["generic"]})
            res_incompat = run_doctor(
                root,
                engine_version="0.2.0",
                probes=_healthy_probes(base),
            )
            report = self._assert_actionable(res_incompat)
            self.assertFalse(res_incompat.passed)
            eng_incompat = self._by_name(res_incompat, "engine")[0]
            self.assertEqual(eng_incompat.status, "fail")
            self.assertIn("uv tool install --force", eng_incompat.fix or "")
            self.assertIn("[ok] hooks-path:", report)

    def test_missing_git_and_uv_probes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "repo"
            root.mkdir()
            _init_repo(root)
            _write_blueprint(root, {"harnesses": ["generic"]})

            res_no_uv = run_doctor(
                root,
                engine_version="0.1.0",
                probes=_healthy_probes(base, which_map={"uv": None}),
            )
            self._assert_actionable(res_no_uv)
            self.assertFalse(res_no_uv.passed)
            self.assertEqual(self._by_name(res_no_uv, "uv")[0].status, "fail")
            self.assertEqual(self._by_name(res_no_uv, "hooks-path")[0].status, "ok")

            res_no_git = run_doctor(
                root,
                probes=_healthy_probes(base, which_map={"git": None, "uv": None}),
            )
            self._assert_actionable(res_no_git)
            self.assertFalse(res_no_git.passed)
            self.assertEqual([c.name for c in res_no_git.checks], ["git", "uv"])

    def test_hooks_path_and_protected_file_states(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "repo"
            root.mkdir()
            try:
                _init_repo(root, hooks_path=".other")
                _write_blueprint(root, {"harnesses": ["generic"]})
                (root / "pyproject.toml").write_text("[project]\n", encoding="utf-8")

                # Writable while locked + wrong hooksPath -> both fail
                res_fail = run_doctor(
                    root,
                    engine_version="0.1.0",
                    probes=_healthy_probes(base),
                )
                self._assert_actionable(res_fail)
                self.assertFalse(res_fail.passed)
                hp = self._by_name(res_fail, "hooks-path")[0]
                self.assertEqual(hp.status, "fail")
                self.assertIn("git config core.hooksPath .githooks", hp.fix or "")
                pf = self._by_name(res_fail, "protected-files")[0]
                self.assertEqual(pf.status, "fail")
                self.assertIn("ai-guard lock", pf.fix or "")

                # Fix hooksPath, unlock repo -> protected-files is warn (doctor passes)
                subprocess.run(
                    ["git", "config", "core.hooksPath", ".githooks"],
                    cwd=root,
                    check=True,
                    capture_output=True,
                    text=True,
                )
                policy = load_policy(root)
                unlock_repo(root, policy)
                res_unlocked = run_doctor(
                    root,
                    engine_version="0.1.0",
                    probes=_healthy_probes(base),
                )
                self._assert_actionable(res_unlocked)
                self.assertTrue(res_unlocked.passed)
                pf_warn = self._by_name(res_unlocked, "protected-files")[0]
                self.assertEqual(pf_warn.status, "warn")
                self.assertIn("unlocked", pf_warn.detail)
                self.assertIn("ai-guard lock", pf_warn.fix or "")
            finally:
                _make_tree_writable(base)

    def test_filesystem_wsl_and_root_probes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "repo"
            root.mkdir()
            try:
                _init_repo(root)
                _write_blueprint(root, {"harnesses": ["generic"]})
                (root / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
                lock_repo(root, load_policy(root))

                # WSL /mnt/d without metadata + euid=0 -> two filesystem warnings
                res_both = run_doctor(
                    root,
                    engine_version="0.1.0",
                    probes=_healthy_probes(
                        base,
                        euid=0,
                        env_repo_path=Path("/mnt/d/repo"),
                        proc_version_text="Linux version 5.15.153.1-microsoft-standard-WSL2",
                        proc_mounts_text="D:\\ /mnt/d drvfs rw,noatime 0 0\n",
                    ),
                )
                self._assert_actionable(res_both)
                self.assertTrue(res_both.passed)
                fs_checks = self._by_name(res_both, "filesystem")
                self.assertEqual(len(fs_checks), 2)
                self.assertTrue(all(c.status == "warn" for c in fs_checks))
                self.assertIn("wsl --shutdown", fs_checks[0].fix or "")
                self.assertIn("non-root", fs_checks[1].fix or "")

                # WSL /mnt/d WITH metadata and non-root -> ok
                res_meta = run_doctor(
                    root,
                    engine_version="0.1.0",
                    probes=_healthy_probes(
                        base,
                        euid=1000,
                        env_repo_path=Path("/mnt/d/repo"),
                        proc_version_text="Linux version 5.15.153.1-microsoft-standard-WSL2",
                        proc_mounts_text="D:\\ /mnt/d drvfs rw,metadata 0 0\n",
                    ),
                )
                self._assert_actionable(res_meta)
                self.assertEqual(self._by_name(res_meta, "filesystem")[0].status, "ok")
            finally:
                _make_tree_writable(base)

    def test_adapter_drift_and_harness_hook_configs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "repo"
            root.mkdir()
            try:
                _init_repo(root)
                _write_blueprint(root, {"harnesses": ["claude", "antigravity"]})
                (root / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
                policy = load_policy(root)
                lock_repo(root, policy)

                # Missing hook configs -> adapter-drift + both harness checks fail
                res_missing = run_doctor(
                    root,
                    engine_version="0.1.0",
                    probes=_healthy_probes(base),
                )
                self._assert_actionable(res_missing)
                self.assertFalse(res_missing.passed)
                self.assertEqual(self._by_name(res_missing, "adapter-drift")[0].status, "fail")
                self.assertEqual(self._by_name(res_missing, "adapter-drift")[0].fix, DRIFT_FIX_HINT)
                self.assertEqual(self._by_name(res_missing, "harness:claude")[0].status, "fail")
                self.assertEqual(
                    self._by_name(res_missing, "harness:antigravity")[0].status, "fail"
                )

                # Sync, then manually corrupt CLAUDE.md and .claude/settings.json
                unlock_repo(root, policy)
                self.assertTrue(sync_adapters(root, policy).passed)
                (root / "CLAUDE.md").write_text("edited\n", encoding="utf-8")
                (root / ".claude" / "settings.json").write_text("{bad", encoding="utf-8")
                lock_repo(root, policy)

                res_corrupt = run_doctor(
                    root,
                    engine_version="0.1.0",
                    probes=_healthy_probes(base),
                )
                self._assert_actionable(res_corrupt)
                self.assertFalse(res_corrupt.passed)
                self.assertEqual(self._by_name(res_corrupt, "adapter-drift")[0].status, "fail")
                self.assertEqual(self._by_name(res_corrupt, "harness:claude")[0].status, "fail")
                self.assertEqual(
                    self._by_name(res_corrupt, "harness:antigravity")[0].status, "ok"
                )
            finally:
                _make_tree_writable(base)

    def test_task_state_ancestry_and_corrupt_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "repo"
            root.mkdir()
            try:
                _init_repo(root)
                _write_blueprint(root, {"harnesses": ["generic"]})
                (root / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
                lock_repo(root, load_policy(root))

                head = subprocess.run(
                    ["git", "rev-parse", "HEAD"],
                    cwd=root,
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout.strip()
                save_state(
                    root,
                    TaskState(phase="execute", task_id="20261201-micro", tier=1, base=head),
                )

                res_ok = run_doctor(
                    root,
                    engine_version="0.1.0",
                    probes=_healthy_probes(base),
                )
                self._assert_actionable(res_ok)
                self.assertEqual(self._by_name(res_ok, "task-state")[0].status, "ok")

                # HEAD not descending from base -> warn
                probes = _healthy_probes(base)
                diverged_probes = DoctorProbes(
                    which=probes.which,
                    proc_version_path=probes.proc_version_path,
                    proc_mounts_path=probes.proc_mounts_path,
                    euid=probes.euid,
                    is_ancestor=lambda _r, _a, _d: False,
                )
                res_div = run_doctor(root, engine_version="0.1.0", probes=diverged_probes)
                self._assert_actionable(res_div)
                self.assertTrue(res_div.passed)
                ts_warn = self._by_name(res_div, "task-state")[0]
                self.assertEqual(ts_warn.status, "warn")
                self.assertIn("not a descendant", ts_warn.detail)
                self.assertIn("task done --abort", ts_warn.fix or "")

                # Corrupt state.json -> fail
                state_path(root).write_text("{broken", encoding="utf-8")
                res_corrupt = run_doctor(
                    root,
                    engine_version="0.1.0",
                    probes=_healthy_probes(base),
                )
                self._assert_actionable(res_corrupt)
                self.assertFalse(res_corrupt.passed)
                ts_fail = self._by_name(res_corrupt, "task-state")[0]
                self.assertEqual(ts_fail.status, "fail")
                self.assertIn("task done --abort", ts_fail.fix or "")
            finally:
                _make_tree_writable(base)

    def test_healthy_local_repo_with_all_extended_harnesses(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "repo"
            root.mkdir()
            try:
                _init_repo(root)
                _write_blueprint(
                    root,
                    {"harnesses": ["gemini_cli", "codex", "cursor", "opencode"]},
                )
                (root / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
                policy = load_policy(root)
                self.assertTrue(sync_adapters(root, policy).passed)
                lock_repo(root, policy)

                res = run_doctor(
                    root,
                    engine_version="0.1.5",
                    probes=_healthy_probes(base),
                )
                report = self._assert_actionable(res)
                self.assertTrue(res.passed, report)
                by_name = {c.name: c for c in res.checks}
                for expected_ok in (
                    "engine",
                    "git",
                    "uv",
                    "hooks-path",
                    "protected-files",
                    "filesystem",
                    "adapter-drift",
                    "harness:gemini_cli",
                    "harness:codex",
                    "harness:cursor",
                    "harness:opencode",
                    "task-state",
                ):
                    self.assertEqual(by_name[expected_ok].status, "ok", expected_ok)

                for expected_warn in (
                    "gemini-cli-policy",
                    "codex-policy",
                    "cursor-policy",
                    "opencode-policy",
                ):
                    self.assertEqual(by_name[expected_warn].status, "warn", expected_warn)
                self.assertEqual(self._by_name(res, "antigravity-policy"), [])
                self.assertIn("Summary: 12 ok, 4 warn, 0 fail", report)

                ci_res = run_doctor(
                    root,
                    ci=True,
                    engine_version="0.1.5",
                    probes=_healthy_probes(base),
                )
                ci_report = self._assert_actionable(ci_res)
                self.assertTrue(ci_res.passed, ci_report)
                self.assertEqual(
                    [c.name for c in ci_res.checks],
                    ["engine", "git", "uv", "adapter-drift"],
                )
            finally:
                _make_tree_writable(base)

    def test_extended_harnesses_missing_and_invalid_configs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "repo"
            root.mkdir()
            try:
                _init_repo(root)
                _write_blueprint(
                    root,
                    {"harnesses": ["gemini_cli", "codex", "cursor", "opencode"]},
                )
                (root / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
                policy = load_policy(root)
                lock_repo(root, policy)

                # All 4 missing -> [fail] with actionable fix
                res_missing = run_doctor(
                    root,
                    engine_version="0.1.0",
                    probes=_healthy_probes(base),
                )
                self._assert_actionable(res_missing)
                self.assertFalse(res_missing.passed)
                for name in (
                    "harness:gemini_cli",
                    "harness:codex",
                    "harness:cursor",
                    "harness:opencode",
                ):
                    chk = self._by_name(res_missing, name)[0]
                    self.assertEqual(chk.status, "fail", name)
                    self.assertIn("adapters sync", chk.fix or "")

                # Sync valid files first
                unlock_repo(root, policy)
                self.assertTrue(sync_adapters(root, policy).passed)

                # Invalid JSON / missing 'hooks' for gemini_cli and codex
                (root / ".gemini" / "settings.json").write_text("{bad", encoding="utf-8")
                (root / ".codex" / "hooks.json").write_text("{}\n", encoding="utf-8")

                # Cursor version checks: missing version, version: 2, version: true -> fail
                for bad_cursor in (
                    {"hooks": {}},
                    {"version": 2, "hooks": {}},
                    {"version": True, "hooks": {}},
                ):
                    (root / ".cursor" / "hooks.json").write_text(
                        json.dumps(bad_cursor), encoding="utf-8"
                    )
                    res_bad = run_doctor(
                        root,
                        engine_version="0.1.0",
                        probes=_healthy_probes(base),
                    )
                    self._assert_actionable(res_bad)
                    self.assertFalse(res_bad.passed)
                    self.assertEqual(self._by_name(res_bad, "harness:gemini_cli")[0].status, "fail")
                    self.assertEqual(self._by_name(res_bad, "harness:codex")[0].status, "fail")
                    cursor_chk = self._by_name(res_bad, "harness:cursor")[0]
                    self.assertEqual(cursor_chk.status, "fail", str(bad_cursor))
                    self.assertIn("version", cursor_chk.detail)

                # Cursor version: 1 -> ok
                (root / ".cursor" / "hooks.json").write_text(
                    json.dumps({"version": 1, "hooks": {}}), encoding="utf-8"
                )
                res_cursor_ok = run_doctor(
                    root,
                    engine_version="0.1.0",
                    probes=_healthy_probes(base),
                )
                self.assertEqual(self._by_name(res_cursor_ok, "harness:cursor")[0].status, "ok")

                # OpenCode JS plugin missing delegation marker, then invalid UTF-8 bytes
                opencode_fix = (
                    "Run 'ai-guard unlock && ai-guard adapters sync && ai-guard lock' "
                    "to regenerate .opencode/plugins/ai-guard.js."
                )
                plugin_path = root / ".opencode" / "plugins" / "ai-guard.js"
                plugin_path.write_text("export const x = 1;\n", encoding="utf-8")
                res_oc_bad = run_doctor(
                    root,
                    engine_version="0.1.0",
                    probes=_healthy_probes(base),
                )
                self._assert_actionable(res_oc_bad)
                oc_bad_chk = self._by_name(res_oc_bad, "harness:opencode")[0]
                self.assertEqual(oc_bad_chk.status, "fail")
                self.assertEqual(oc_bad_chk.fix, opencode_fix)

                plugin_path.write_bytes(b"\xff\xfe")
                res_oc_bytes = run_doctor(
                    root,
                    engine_version="0.1.0",
                    probes=_healthy_probes(base),
                )
                self._assert_actionable(res_oc_bytes)
                oc_bytes_chk = self._by_name(res_oc_bytes, "harness:opencode")[0]
                self.assertEqual(oc_bytes_chk.status, "fail")
                self.assertEqual(oc_bytes_chk.fix, opencode_fix)
            finally:
                _make_tree_writable(base)

    def test_typescript_stack_checks_local_and_ci(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "repo"
            root.mkdir()
            try:
                _init_repo(root)
                _write_blueprint(
                    root,
                    {"stacks": ["python"], "harnesses": ["generic"]},
                )
                (root / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
                lock_repo(root, load_policy(root))

                # Python-only omits node/npm/node-modules in both local and CI modes.
                py_local = run_doctor(root, engine_version="0.1.0", probes=_healthy_probes(base))
                self.assertEqual(self._by_name(py_local, "node"), [])
                self.assertEqual(self._by_name(py_local, "npm"), [])
                self.assertEqual(self._by_name(py_local, "node-modules"), [])
                py_ci = run_doctor(
                    root, ci=True, engine_version="0.1.0", probes=_healthy_probes(base)
                )
                self.assertEqual(self._by_name(py_ci, "node"), [])
                self.assertEqual(self._by_name(py_ci, "npm"), [])
                self.assertEqual(self._by_name(py_ci, "node-modules"), [])

                # Missing node, npm, and package.json for typescript -> all fail with fixes.
                unlock_repo(root, load_policy(root))
                _write_blueprint(
                    root,
                    {
                        "stacks": ["typescript"],
                        "harnesses": ["generic"],
                        "protected_files": ["package.json"],
                    },
                )
                res_missing_all = run_doctor(
                    root,
                    engine_version="0.1.0",
                    probes=_healthy_probes(base),
                )
                self._assert_actionable(res_missing_all)
                self.assertFalse(res_missing_all.passed)
                self.assertEqual(self._by_name(res_missing_all, "node")[0].status, "fail")
                self.assertEqual(self._by_name(res_missing_all, "npm")[0].status, "fail")
                nm_missing_pkg = self._by_name(res_missing_all, "node-modules")[0]
                self.assertEqual(nm_missing_pkg.status, "fail")
                self.assertIn("package.json", nm_missing_pkg.fix or "")

                # package.json present, node_modules/ missing -> node-modules fails with npm install fix.
                (root / "package.json").write_text('{"name":"demo"}\n', encoding="utf-8")
                ts_probes = _healthy_probes(
                    base,
                    which_map={"node": "/usr/bin/node", "npm": "/usr/bin/npm"},
                )
                res_missing_modules = run_doctor(
                    root,
                    engine_version="0.1.0",
                    probes=ts_probes,
                )
                self._assert_actionable(res_missing_modules)
                self.assertFalse(res_missing_modules.passed)
                self.assertEqual(self._by_name(res_missing_modules, "node")[0].status, "ok")
                self.assertEqual(self._by_name(res_missing_modules, "npm")[0].status, "ok")
                nm_missing_dir = self._by_name(res_missing_modules, "node-modules")[0]
                self.assertEqual(nm_missing_dir.status, "fail")
                self.assertIn("npm install", nm_missing_dir.fix or "")

                # CI mode checks node/npm and skips node-modules even when node_modules/ is absent.
                res_ci_ok = run_doctor(
                    root,
                    ci=True,
                    engine_version="0.1.0",
                    probes=ts_probes,
                )
                self._assert_actionable(res_ci_ok)
                self.assertTrue(res_ci_ok.passed)
                self.assertEqual(
                    [c.name for c in res_ci_ok.checks],
                    ["engine", "git", "uv", "node", "npm", "adapter-drift"],
                )

                res_ci_missing_node = run_doctor(
                    root,
                    ci=True,
                    engine_version="0.1.0",
                    probes=_healthy_probes(base, which_map={"node": None, "npm": "/usr/bin/npm"}),
                )
                self._assert_actionable(res_ci_missing_node)
                self.assertFalse(res_ci_missing_node.passed)
                self.assertEqual(self._by_name(res_ci_missing_node, "node")[0].status, "fail")
                self.assertEqual(self._by_name(res_ci_missing_node, "npm")[0].status, "ok")

                # Multi-stack with node, npm, package.json, and node_modules/ -> all ok.
                (root / "node_modules").mkdir()
                _write_blueprint(
                    root,
                    {
                        "stacks": ["python", "typescript"],
                        "harnesses": ["generic"],
                        "protected_files": ["pyproject.toml", "package.json"],
                    },
                )
                (root / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
                lock_repo(root, load_policy(root))
                res_multi_ok = run_doctor(
                    root,
                    engine_version="0.1.0",
                    probes=ts_probes,
                )
                report = self._assert_actionable(res_multi_ok)
                self.assertTrue(res_multi_ok.passed, report)
                self.assertEqual(self._by_name(res_multi_ok, "node")[0].status, "ok")
                self.assertEqual(self._by_name(res_multi_ok, "npm")[0].status, "ok")
                self.assertEqual(self._by_name(res_multi_ok, "node-modules")[0].status, "ok")
            finally:
                _make_tree_writable(base)

    def test_media_stack_checks_local_and_ci(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "repo"
            root.mkdir()
            try:
                _init_repo(root)
                _write_blueprint(
                    root,
                    {"stacks": ["python"], "harnesses": ["generic"]},
                )
                (root / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
                lock_repo(root, load_policy(root))

                # Non-media stack omits ffprobe and ffmpeg locally and in CI.
                py_local = run_doctor(root, engine_version="0.1.3", probes=_healthy_probes(base))
                self.assertEqual(self._by_name(py_local, "ffprobe"), [])
                self.assertEqual(self._by_name(py_local, "ffmpeg"), [])

                # Media stack locally fails when ffprobe or ffmpeg is missing.
                unlock_repo(root, load_policy(root))
                _write_blueprint(
                    root,
                    {"stacks": ["media"], "harnesses": ["generic"], "protected_files": []},
                )
                lock_repo(root, load_policy(root))

                res_missing_both = run_doctor(
                    root,
                    engine_version="0.1.3",
                    probes=_healthy_probes(base),
                )
                self._assert_actionable(res_missing_both)
                self.assertFalse(res_missing_both.passed)
                self.assertEqual(self._by_name(res_missing_both, "ffprobe")[0].status, "fail")
                self.assertEqual(self._by_name(res_missing_both, "ffmpeg")[0].status, "fail")
                self.assertIn("https://ffmpeg.org/download.html", self._by_name(res_missing_both, "ffprobe")[0].fix or "")

                res_only_probe = run_doctor(
                    root,
                    engine_version="0.1.3",
                    probes=_healthy_probes(base, which_map={"ffprobe": "/usr/bin/ffprobe"}),
                )
                self._assert_actionable(res_only_probe)
                self.assertFalse(res_only_probe.passed)
                self.assertEqual(self._by_name(res_only_probe, "ffprobe")[0].status, "ok")
                self.assertEqual(self._by_name(res_only_probe, "ffmpeg")[0].status, "fail")

                res_both_ok = run_doctor(
                    root,
                    engine_version="0.1.3",
                    probes=_healthy_probes(
                        base,
                        which_map={"ffprobe": "/usr/bin/ffprobe", "ffmpeg": "/usr/bin/ffmpeg"},
                    ),
                )
                self._assert_actionable(res_both_ok)
                self.assertTrue(res_both_ok.passed)
                self.assertEqual(self._by_name(res_both_ok, "ffprobe")[0].status, "ok")
                self.assertEqual(self._by_name(res_both_ok, "ffmpeg")[0].status, "ok")

                # CI mode omits ffprobe and ffmpeg even when missing.
                res_ci = run_doctor(
                    root,
                    ci=True,
                    engine_version="0.1.3",
                    probes=_healthy_probes(base),
                )
                self.assertTrue(res_ci.passed)
                self.assertEqual(self._by_name(res_ci, "ffprobe"), [])
                self.assertEqual(self._by_name(res_ci, "ffmpeg"), [])
            finally:
                _make_tree_writable(base)

    def test_csharp_stack_checks_local_and_ci(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "repo"
            root.mkdir()
            try:
                _init_repo(root)
                _write_blueprint(
                    root,
                    {"stacks": ["python"], "harnesses": ["generic"]},
                )
                (root / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
                lock_repo(root, load_policy(root))

                # Non-csharp stack omits dotnet, dotnet-sdk, dotnet-restore locally and in CI.
                py_local = run_doctor(root, engine_version="0.1.5.dev0", probes=_healthy_probes(base))
                self.assertEqual(self._by_name(py_local, "dotnet"), [])
                self.assertEqual(self._by_name(py_local, "dotnet-sdk"), [])
                self.assertEqual(self._by_name(py_local, "dotnet-restore"), [])
                py_ci = run_doctor(
                    root, ci=True, engine_version="0.1.5.dev0", probes=_healthy_probes(base)
                )
                self.assertEqual(self._by_name(py_ci, "dotnet"), [])
                self.assertEqual(self._by_name(py_ci, "dotnet-sdk"), [])
                self.assertEqual(self._by_name(py_ci, "dotnet-restore"), [])

                # Missing dotnet, global.json, and solution -> all 3 fail with actionable fixes.
                unlock_repo(root, load_policy(root))
                _write_blueprint(
                    root,
                    {
                        "engine": ">=0.1.5,<0.2",
                        "stacks": ["csharp"],
                        "harnesses": ["generic"],
                        "protected_files": ["global.json"],
                    },
                )
                res_missing_all = run_doctor(
                    root,
                    engine_version="0.1.5.dev0",
                    probes=_healthy_probes(base),
                )
                self._assert_actionable(res_missing_all)
                self.assertFalse(res_missing_all.passed)
                self.assertEqual(self._by_name(res_missing_all, "dotnet")[0].status, "fail")
                self.assertEqual(self._by_name(res_missing_all, "dotnet-sdk")[0].status, "fail")
                self.assertEqual(self._by_name(res_missing_all, "dotnet-restore")[0].status, "fail")

                # Invalid global.json JSON & missing sdk.version -> dotnet-sdk fails.
                cs_probes_fail_sdk = _healthy_probes(
                    base,
                    which_map={"dotnet": "/usr/bin/dotnet"},
                    run_command=lambda _argv, _cwd: (1, "No .NET SDKs were found.\n"),
                )
                (root / "global.json").write_text("{bad", encoding="utf-8")
                res_bad_json = run_doctor(
                    root, engine_version="0.1.5.dev0", probes=cs_probes_fail_sdk
                )
                self._assert_actionable(res_bad_json)
                self.assertEqual(self._by_name(res_bad_json, "dotnet")[0].status, "ok")
                self.assertEqual(self._by_name(res_bad_json, "dotnet-sdk")[0].status, "fail")

                (root / "global.json").write_text('{"sdk": {}}', encoding="utf-8")
                res_missing_sdk_ver = run_doctor(
                    root, engine_version="0.1.5.dev0", probes=cs_probes_fail_sdk
                )
                self._assert_actionable(res_missing_sdk_ver)
                self.assertEqual(self._by_name(res_missing_sdk_ver, "dotnet-sdk")[0].status, "fail")

                # Runtime-only host: dotnet on PATH, valid global.json, dotnet --version fails -> dotnet ok, dotnet-sdk fail.
                (root / "global.json").write_text(
                    '{"sdk": {"version": "10.0.100", "rollForward": "latestFeature"}}',
                    encoding="utf-8",
                )
                res_runtime_only = run_doctor(
                    root, engine_version="0.1.5.dev0", probes=cs_probes_fail_sdk
                )
                self._assert_actionable(res_runtime_only)
                self.assertEqual(self._by_name(res_runtime_only, "dotnet")[0].status, "ok")
                sdk_fail = self._by_name(res_runtime_only, "dotnet-sdk")[0]
                self.assertEqual(sdk_fail.status, "fail")
                self.assertIn(".NET 10 SDK", sdk_fail.fix or "")

                # Solution present without .csproj -> dotnet-restore fails.
                cs_probes_ok = _healthy_probes(
                    base,
                    which_map={"dotnet": "/usr/bin/dotnet"},
                    run_command=lambda _argv, _cwd: (0, "10.0.100\n"),
                )
                (root / "Demo.slnx").write_text("<Solution />\n", encoding="utf-8")
                res_no_csproj = run_doctor(
                    root, engine_version="0.1.5.dev0", probes=cs_probes_ok
                )
                self._assert_actionable(res_no_csproj)
                self.assertEqual(self._by_name(res_no_csproj, "dotnet-sdk")[0].status, "ok")
                self.assertEqual(self._by_name(res_no_csproj, "dotnet-restore")[0].status, "fail")

                # 2 csprojs, 1 missing obj/project.assets.json -> dotnet-restore fails listing it.
                core_dir = root / "src" / "Demo.Core"
                tests_dir = root / "tests" / "Demo.Tests"
                (core_dir / "obj").mkdir(parents=True)
                tests_dir.mkdir(parents=True)
                (core_dir / "Demo.Core.csproj").write_text("<Project />\n", encoding="utf-8")
                (tests_dir / "Demo.Tests.csproj").write_text("<Project />\n", encoding="utf-8")
                (core_dir / "obj" / "project.assets.json").write_text("{}\n", encoding="utf-8")

                res_partial_restore = run_doctor(
                    root, engine_version="0.1.5.dev0", probes=cs_probes_ok
                )
                self._assert_actionable(res_partial_restore)
                self.assertFalse(res_partial_restore.passed)
                restore_fail = self._by_name(res_partial_restore, "dotnet-restore")[0]
                self.assertEqual(restore_fail.status, "fail")
                self.assertIn("tests/Demo.Tests/Demo.Tests.csproj", restore_fail.detail)
                self.assertIn("dotnet restore", restore_fail.fix or "")

                # CI mode runs dotnet & dotnet-sdk and skips dotnet-restore even when assets missing.
                res_ci_ok = run_doctor(
                    root, ci=True, engine_version="0.1.5.dev0", probes=cs_probes_ok
                )
                self._assert_actionable(res_ci_ok)
                self.assertTrue(res_ci_ok.passed)
                self.assertEqual(
                    [c.name for c in res_ci_ok.checks],
                    ["engine", "git", "uv", "dotnet", "dotnet-sdk", "adapter-drift"],
                )

                # CI mode fails if dotnet is missing or dotnet --version fails.
                res_ci_fail_sdk = run_doctor(
                    root, ci=True, engine_version="0.1.5.dev0", probes=cs_probes_fail_sdk
                )
                self._assert_actionable(res_ci_fail_sdk)
                self.assertFalse(res_ci_fail_sdk.passed)
                self.assertEqual(self._by_name(res_ci_fail_sdk, "dotnet-sdk")[0].status, "fail")

                # All project.assets.json present -> all 3 C# checks ok.
                (tests_dir / "obj").mkdir(parents=True)
                (tests_dir / "obj" / "project.assets.json").write_text("{}\n", encoding="utf-8")
                lock_repo(root, load_policy(root))
                res_cs_ok = run_doctor(
                    root, engine_version="0.1.5.dev0", probes=cs_probes_ok
                )
                self._assert_actionable(res_cs_ok)
                self.assertTrue(res_cs_ok.passed)
                self.assertEqual(self._by_name(res_cs_ok, "dotnet")[0].status, "ok")
                self.assertEqual(self._by_name(res_cs_ok, "dotnet-sdk")[0].status, "ok")
                self.assertEqual(self._by_name(res_cs_ok, "dotnet-restore")[0].status, "ok")

                # Multi-stack ["python", "typescript", "csharp"] healthy -> all stack checks ok.
                unlock_repo(root, load_policy(root))
                (root / "package.json").write_text('{"name":"demo"}\n', encoding="utf-8")
                (root / "node_modules").mkdir()
                (root / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
                _write_blueprint(
                    root,
                    {
                        "engine": ">=0.1.5,<0.2",
                        "stacks": ["python", "typescript", "csharp"],
                        "harnesses": ["generic"],
                        "protected_files": ["pyproject.toml", "package.json", "global.json"],
                    },
                )
                lock_repo(root, load_policy(root))
                multi_probes = _healthy_probes(
                    base,
                    which_map={
                        "node": "/usr/bin/node",
                        "npm": "/usr/bin/npm",
                        "dotnet": "/usr/bin/dotnet",
                    },
                    run_command=lambda _argv, _cwd: (0, "10.0.100\n"),
                )
                res_multi = run_doctor(
                    root, engine_version="0.1.5.dev0", probes=multi_probes
                )
                report = self._assert_actionable(res_multi)
                self.assertTrue(res_multi.passed, report)
                for expected in ("node", "npm", "node-modules", "dotnet", "dotnet-sdk", "dotnet-restore"):
                    self.assertEqual(self._by_name(res_multi, expected)[0].status, "ok", expected)
            finally:
                _make_tree_writable(base)

    def test_autonomy_remote_doctor_checks(self) -> None:
        from dataclasses import replace

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = base / "repo"
            root.mkdir()
            try:
                _init_repo(root)
                subprocess.run(
                    ["git", "remote", "add", "origin", "https://github.com/OWNER/REPO.git"],
                    cwd=root,
                    check=True,
                    capture_output=True,
                )
                (root / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")

                # Autonomy disabled -> 0 autonomy-* checks
                _write_blueprint(
                    root,
                    {
                        "engine": ">=0.1.6,<0.2",
                        "harnesses": ["generic"],
                        "autonomy": {"enabled": False},
                    },
                )
                lock_repo(root, load_policy(root))
                res_off = run_doctor(
                    root,
                    engine_version="0.1.6.dev0",
                    probes=_healthy_probes(base),
                )
                self.assertTrue(res_off.passed)
                self.assertFalse(any(c.name.startswith("autonomy-") for c in res_off.checks))

                # Autonomy enabled -> --ci skips remote checks
                unlock_repo(root, load_policy(root))
                _write_blueprint(
                    root,
                    {
                        "engine": ">=0.1.6,<0.2",
                        "harnesses": ["generic"],
                        "autonomy": {
                            "enabled": True,
                            "merge": "manual",
                            "executor": "anthropic/claude-sonnet-4",
                            "review_gates": ["local", "ci"],
                            "reviewers": {"openai/gpt-5": ["codex", "exec"]},
                            "ci_review": {
                                "reviewers": {
                                    "openai/gpt-5": {
                                        "provider": "openai_compat",
                                        "model": "gpt-5",
                                    }
                                }
                            },
                        },
                    },
                )
                lock_repo(root, load_policy(root))
                res_ci = run_doctor(
                    root,
                    ci=True,
                    engine_version="0.1.6.dev0",
                    probes=_healthy_probes(base),
                )
                self.assertTrue(res_ci.passed)
                self.assertFalse(any(c.name.startswith("autonomy-") for c in res_ci.checks))

                # Healthy remote checks -> all 4 autonomy-* checks ok
                healthy_rules = json.dumps(
                    [
                        {"type": "pull_request"},
                        {"type": "non_fast_forward"},
                        {
                            "type": "required_status_checks",
                            "parameters": {
                                "required_status_checks": [
                                    {"context": "ai-guard"},
                                    {"context": "ai-guard/review"},
                                ]
                            },
                        },
                    ]
                )

                def _ok_gh(args: Sequence[str], _cwd: Path) -> tuple[int, str, str]:
                    if args[:2] == ["auth", "status"]:
                        return 0, "logged in", ""
                    if args[:1] == ["api"] and "rules/branches" in args[1]:
                        return 0, healthy_rules, ""
                    if args[:2] == ["issue", "list"]:
                        return 0, "[]", ""
                    return 1, "", "unexpected"

                probes_ok = _healthy_probes(
                    base,
                    which_map={"gh": "/usr/bin/gh", "codex": "/usr/bin/codex"},
                    gh_runner=_ok_gh,
                )
                res_ok = run_doctor(root, engine_version="0.1.6.dev0", probes=probes_ok)
                report_ok = self._assert_actionable(res_ok)
                self.assertTrue(res_ok.passed, report_ok)
                for name in (
                    "autonomy-reviewer",
                    "autonomy-gh-auth",
                    "autonomy-base-protection",
                    "autonomy-remote-pause",
                ):
                    self.assertEqual(self._by_name(res_ok, name)[0].status, "ok", name)

                # Failures even with merge: "manual": missing reviewer CLI, unauth gh, unprotected base, open pause
                def _bad_gh(args: Sequence[str], _cwd: Path) -> tuple[int, str, str]:
                    if args[:2] == ["auth", "status"]:
                        return 1, "", "not logged in"
                    if args[:2] == ["issue", "list"]:
                        return (
                            0,
                            json.dumps(
                                [
                                    {
                                        "number": 5,
                                        "url": "https://github.com/OWNER/REPO/issues/5",
                                        "title": "Paused",
                                    }
                                ]
                            ),
                            "",
                        )
                    return 1, "", "HTTP 404"

                probes_bad = replace(
                    _healthy_probes(base, which_map={"gh": "/usr/bin/gh"}, gh_runner=_bad_gh),
                )
                res_bad = run_doctor(root, engine_version="0.1.6.dev0", probes=probes_bad)
                report_bad = self._assert_actionable(res_bad)
                self.assertFalse(res_bad.passed, report_bad)
                for name in (
                    "autonomy-reviewer",
                    "autonomy-gh-auth",
                    "autonomy-base-protection",
                    "autonomy-remote-pause",
                ):
                    self.assertEqual(self._by_name(res_bad, name)[0].status, "fail", name)
            finally:
                _make_tree_writable(base)


if __name__ == "__main__":
    unittest.main()
