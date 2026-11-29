"""Unit tests for ai_guard.core.gitutil and ai_guard.cli."""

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

from ai_guard import __version__, cli


def _init_git_repo(root: Path) -> None:
    subprocess.run(
        ["git", "init"],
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
        "harnesses": ["antigravity", "claude"],
        "protected_files": ["pyproject.toml"],
    }
    if overrides:
        data.update(overrides)
    path = root / ".blueprint.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _run_in_dir(cwd: Path, argv: list[str]) -> tuple[int, str, str]:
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


class GitUtilTests(unittest.TestCase):
    def test_find_repo_root_from_nested_subdirectory(self) -> None:
        from ai_guard.core.gitutil import find_repo_root

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_git_repo(root)
            subdir = root / "src" / "pkg"
            subdir.mkdir(parents=True)

            self.assertEqual(find_repo_root(subdir), root.resolve())

    def test_find_repo_root_outside_git_repo_raises(self) -> None:
        from ai_guard.core.gitutil import GitError, find_repo_root

        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(GitError):
                find_repo_root(Path(tmp))

    def test_find_repo_root_when_git_missing_raises(self) -> None:
        from ai_guard.core.gitutil import GitError, find_repo_root

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch("subprocess.run", side_effect=FileNotFoundError("git")):
                with self.assertRaises(GitError):
                    find_repo_root(Path(tmp))


class CliSkeletonTests(unittest.TestCase):
    def test_version_outside_repo_returns_zero(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            code, stdout, stderr = _run_in_dir(Path(tmp), ["--version"])
        self.assertEqual(code, cli.EXIT_OK)
        self.assertEqual(stdout.strip(), f"ai-guard {__version__}")
        self.assertEqual(stderr, "")

    def test_usage_errors_return_exit_two(self) -> None:
        bad_invocations = [
            [],
            ["unknown"],
            ["check"],
            ["check", "--working", "--staged"],
            ["ci"],
            ["task"],
            ["task", "start"],
            ["task", "start", "a.md", "--micro"],
            ["adapters"],
            ["hook", "claude"],
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for argv in bad_invocations:
                with self.subTest(argv=argv):
                    code, _stdout, _stderr = _run_in_dir(root, argv)
                    self.assertEqual(code, cli.EXIT_USAGE)

    def test_compatibility_gate_passes_for_matching_versions_from_subdir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_git_repo(root)
            subprocess.run(
                ["git", "config", "core.hooksPath", ".githooks"],
                cwd=root,
                check=True,
                capture_output=True,
                text=True,
            )
            _write_blueprint(root, {"protected_files": []})
            subdir = root / "src" / "pkg"
            subdir.mkdir(parents=True)

            for ver in ("0.1.3", "0.1.0.dev0"):
                with self.subTest(version=ver):
                    with mock.patch("ai_guard.cli.__version__", ver):
                        code, stdout, stderr = _run_in_dir(
                            subdir, ["check", "--working"]
                        )
                    self.assertEqual(code, cli.EXIT_OK)
                    self.assertEqual(stderr, "")
                    self.assertIn("0 findings (0 allowed)", stdout)

    def test_unimplemented_gated_commands_pass_gate_and_return_not_implemented(
        self,
    ) -> None:
        commands = [
            ["adapters", "sync", "--check"],
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_git_repo(root)
            _write_blueprint(root)
            for argv in commands:
                with self.subTest(argv=argv):
                    code, _stdout, stderr = _run_in_dir(root, argv)
                    self.assertEqual(code, cli.EXIT_USAGE)
                    self.assertIn("not implemented", stderr)

    def test_s1_gated_commands_execute_through_cli(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_git_repo(root)
            subprocess.run(
                ["git", "config", "core.hooksPath", ".githooks"],
                cwd=root,
                check=True,
                capture_output=True,
                text=True,
            )
            _write_blueprint(root, {"stacks": []})
            (root / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
            try:
                for argv in (
                    ["lock"],
                    ["status"],
                    ["check", "--working"],
                    ["check", "--staged"],
                    ["verify"],
                    ["unlock"],
                ):
                    with self.subTest(argv=argv):
                        code, stdout, _stderr = _run_in_dir(root, argv)
                        self.assertEqual(code, cli.EXIT_OK)
                        self.assertTrue(stdout.strip())
            finally:
                for p in (root / ".blueprint.json", root / "pyproject.toml"):
                    if p.exists():
                        os.chmod(p, 0o644)

    def test_verify_cli_passes_fails_and_handles_missing_uv(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_git_repo(root)
            subprocess.run(
                ["git", "config", "core.hooksPath", ".githooks"],
                cwd=root,
                check=True,
                capture_output=True,
                text=True,
            )
            _write_blueprint(root, {"protected_files": [], "stacks": ["python"]})

            with mock.patch("ai_guard.core.verify._default_runner", return_value=(0, "ok")):
                code, stdout, _stderr = _run_in_dir(root, ["verify"])
            self.assertEqual(code, cli.EXIT_OK)
            self.assertIn("REPORT.md written", stdout)
            self.assertTrue((root / ".verify" / "REPORT.md").is_file())

            with mock.patch(
                "ai_guard.core.verify._default_runner", return_value=(1, "ruff error\n")
            ):
                code, stdout, _stderr = _run_in_dir(root, ["verify"])
            self.assertEqual(code, cli.EXIT_FAIL)
            self.assertIn("ruff-lint", stdout)
            self.assertFalse((root / ".verify" / "REPORT.md").exists())

            with mock.patch("subprocess.run", side_effect=FileNotFoundError("uv")):
                code, _stdout, stderr = _run_in_dir(root, ["verify"])
            self.assertEqual(code, cli.EXIT_CONFIG)
            self.assertIn("uv", stderr)

    def test_compatibility_gate_failure_returns_three_with_install_hint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_git_repo(root)
            _write_blueprint(root)
            with mock.patch("ai_guard.cli.__version__", "0.2.0"):
                code, _stdout, stderr = _run_in_dir(root, ["check", "--working"])

        self.assertEqual(code, cli.EXIT_CONFIG)
        self.assertIn(
            'ai-guard 0.2.0 does not satisfy engine range ">=0.1,<0.2" in .blueprint.json.',
            stderr,
        )
        self.assertIn(
            'Install: uv tool install --force "git+https://github.com/OWNER/ai-dev-blueprint@engine-v0.1#subdirectory=engine"',
            stderr,
        )

    def test_install_hint_adds_git_plus_only_when_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_git_repo(root)
            _write_blueprint(
                root,
                {"engine_source": "https://github.com/OWNER/ai-dev-blueprint"},
            )
            with mock.patch("ai_guard.cli.__version__", "0.2.0"):
                code, _stdout, stderr = _run_in_dir(root, ["status"])

        self.assertEqual(code, cli.EXIT_CONFIG)
        self.assertIn(
            'Install: uv tool install --force "git+https://github.com/OWNER/ai-dev-blueprint@engine-v0.1#subdirectory=engine"',
            stderr,
        )
        self.assertNotIn("git+git+", stderr)

    def test_config_and_repo_errors_return_three(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            outside = Path(tmp)
            code, _stdout, _stderr = _run_in_dir(outside, ["status"])
            self.assertEqual(code, cli.EXIT_CONFIG)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_git_repo(root)

            with mock.patch("subprocess.run", side_effect=FileNotFoundError("git")):
                code, _stdout, _stderr = _run_in_dir(root, ["status"])
            self.assertEqual(code, cli.EXIT_CONFIG)

            code, _stdout, _stderr = _run_in_dir(root, ["status"])
            self.assertEqual(code, cli.EXIT_CONFIG)

            _write_blueprint(root, {"stack": ["python"]})
            code, _stdout, stderr = _run_in_dir(root, ["status"])
            self.assertEqual(code, cli.EXIT_CONFIG)
            self.assertIn("stack", stderr)

            (root / ".blueprint.json").write_text(
                '{\n  "schema_version": 1,\n  bad\n}', encoding="utf-8"
            )
            code, _stdout, stderr = _run_in_dir(root, ["status"])
            self.assertEqual(code, cli.EXIT_CONFIG)
            self.assertIn("line 3", stderr)
            self.assertIn("column 3", stderr)

    def test_ungated_commands_skip_gate(self) -> None:
        ungated = [
            ["doctor"],
            ["doctor", "--ci"],
            ["hook", "claude", "PreToolUse"],
        ]
        with tempfile.TemporaryDirectory() as tmp:
            outside = Path(tmp)
            for argv in ungated:
                with self.subTest(location="outside", argv=argv):
                    code, _stdout, stderr = _run_in_dir(outside, argv)
                    self.assertEqual(code, cli.EXIT_USAGE)
                    self.assertIn("not implemented", stderr)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_git_repo(root)
            _write_blueprint(root)
            with mock.patch("ai_guard.cli.__version__", "0.2.0"):
                for argv in ungated:
                    with self.subTest(location="incompatible", argv=argv):
                        code, _stdout, stderr = _run_in_dir(root, argv)
                        self.assertEqual(code, cli.EXIT_USAGE)
                        self.assertIn("not implemented", stderr)

    def test_internal_error_returns_four(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_git_repo(root)
            _write_blueprint(root)
            with mock.patch(
                "ai_guard.cli._dispatch", side_effect=RuntimeError("boom")
            ):
                code, _stdout, stderr = _run_in_dir(root, ["status"])

        self.assertEqual(code, cli.EXIT_INTERNAL)
        self.assertIn("boom", stderr)

    def test_task_cli_error_codes_and_corrupt_abort_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_git_repo(root)
            subprocess.run(
                ["git", "config", "core.hooksPath", ".githooks"],
                cwd=root,
                check=True,
                capture_output=True,
                text=True,
            )
            subprocess.run(
                ["git", "config", "user.name", "Test User"],
                cwd=root,
                check=True,
                capture_output=True,
                text=True,
            )
            subprocess.run(
                ["git", "config", "user.email", "test@example.com"],
                cwd=root,
                check=True,
                capture_output=True,
                text=True,
            )
            subprocess.run(
                ["git", "config", "commit.gpgsign", "false"],
                cwd=root,
                check=True,
                capture_output=True,
                text=True,
            )
            _write_blueprint(root, {"protected_files": [], "stacks": []})
            (root / "docs" / "specs").mkdir(parents=True)
            (root / "docs" / "specs" / "draft.md").write_text(
                "---\nstatus: DRAFT\ntier: 2\ntouch:\n  - +src/a.py\n---\n",
                encoding="utf-8",
            )
            (root / "docs" / "specs" / "bad.md").write_text("bad", encoding="utf-8")
            subprocess.run(
                ["git", "add", "-A"],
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

            # DRAFT spec -> exit 1
            code, _out, err = _run_in_dir(root, ["task", "start", "docs/specs/draft.md"])
            self.assertEqual(code, cli.EXIT_FAIL)
            self.assertIn("DRAFT", err)

            # Invalid spec -> exit 3
            code, _out, err = _run_in_dir(root, ["task", "start", "docs/specs/bad.md"])
            self.assertEqual(code, cli.EXIT_CONFIG)
            self.assertIn("expected opening", err)

            # Corrupt state.json -> exit 3 with abort hint; task done --abort -> exit 0
            sfile = root / ".git" / "ai-guard" / "state.json"
            sfile.parent.mkdir(parents=True, exist_ok=True)
            sfile.write_text("{broken", encoding="utf-8")
            code, _out, err = _run_in_dir(root, ["task", "status"])
            self.assertEqual(code, cli.EXIT_CONFIG)
            self.assertIn("task done --abort", err)

            code, out, _err = _run_in_dir(root, ["task", "done", "--abort"])
            self.assertEqual(code, cli.EXIT_OK)
            self.assertIn("idle", out)


if __name__ == "__main__":
    unittest.main()
