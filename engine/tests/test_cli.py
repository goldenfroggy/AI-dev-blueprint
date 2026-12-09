"""Unit tests for ai_guard.core.gitutil and ai_guard.cli."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ai_guard import __version__, cli
from ai_guard.core.state import AutoState, TaskState, save_auto_state, save_state

_FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"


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
            ["task", "start", "--worktree"],
            ["task", "start", "a.md", "--micro"],
            ["task", "start", "a.md", "--micro", "--worktree"],
            ["adapters"],
            ["auto"],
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

    def test_adapters_sync_and_check_execute_through_cli(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_git_repo(root)
            _write_blueprint(root, {"harnesses": ["claude"]})

            code, stdout, stderr = _run_in_dir(root, ["adapters", "sync", "--check"])
            self.assertEqual(code, cli.EXIT_FAIL)
            self.assertEqual(stderr, "")
            self.assertIn("[adapter-drift]", stdout)
            self.assertIn("CLAUDE.md", stdout)
            self.assertIn("fix:", stdout)

            code, stdout, stderr = _run_in_dir(root, ["adapters", "sync"])
            self.assertEqual(code, cli.EXIT_OK, stderr)
            self.assertIn("written", stdout)
            self.assertTrue((root / "CLAUDE.md").is_file())
            self.assertTrue((root / ".claude" / "settings.json").is_file())

            code, stdout, stderr = _run_in_dir(root, ["adapters", "sync", "--check"])
            self.assertEqual(code, cli.EXIT_OK, stderr)
            self.assertIn("Adapters in sync", stdout)

            with mock.patch("ai_guard.cli.__version__", "0.2.0"):
                code, _stdout, stderr = _run_in_dir(root, ["adapters", "sync", "--check"])
            self.assertEqual(code, cli.EXIT_CONFIG)
            self.assertIn("does not satisfy engine range", stderr)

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
            _write_blueprint(root, {"stacks": [], "harnesses": []})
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

    def test_verify_runtime_cli_flags_and_media_flow(self) -> None:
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
            _write_blueprint(root, {"protected_files": [], "stacks": ["media"]})

            code, _stdout, stderr = _run_in_dir(root, ["verify", "--fast", "--runtime"])
            self.assertEqual(code, cli.EXIT_USAGE)
            self.assertIn("ai-guard verify: cannot combine --fast and --runtime", stderr)

            media_dir = root / ".verify" / "media"
            media_dir.mkdir(parents=True)
            (media_dir / "render.mp4").write_bytes(b"mp4")

            probe_json = (_FIXTURES_DIR / "media" / "valid_video_audio.json").read_text(
                encoding="utf-8"
            )

            def fake_media_runner(argv: object, _cwd: Path) -> tuple[int, str]:
                cmd = list(argv)  # type: ignore[arg-type]
                if cmd[0] == "ffprobe":
                    return 0, probe_json
                if cmd[0] == "ffmpeg":
                    return 0, ""
                raise AssertionError(f"Unexpected command: {cmd}")

            with mock.patch("ai_guard.core.verify._default_runner", side_effect=fake_media_runner):
                code, stdout, stderr = _run_in_dir(root, ["verify", "--runtime"])
            self.assertEqual(code, cli.EXIT_OK, stderr)
            self.assertIn("verify passed: 2 check(s) (REPORT.md written)", stdout)
            report_text = (root / ".verify" / "REPORT.md").read_text(encoding="utf-8")
            self.assertIn("## Media evidence", report_text)
            self.assertIn(".verify/media/render.mp4", report_text)

            with mock.patch("shutil.which", return_value=None):
                code, _stdout, stderr = _run_in_dir(root, ["verify", "--runtime"])
            self.assertEqual(code, cli.EXIT_CONFIG)
            self.assertIn("ffprobe", stderr)
            self.assertFalse((root / ".verify" / "REPORT.md").exists())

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
        ]
        with tempfile.TemporaryDirectory() as tmp:
            outside = Path(tmp)
            for argv in ungated:
                with self.subTest(location="outside", argv=argv):
                    code, stdout, stderr = _run_in_dir(outside, argv)
                    self.assertEqual(code, cli.EXIT_FAIL)
                    self.assertEqual(stderr, "")
                    self.assertIn("[fail]", stdout)
                    self.assertIn("fix:", stdout)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_git_repo(root)
            _write_blueprint(root)
            with mock.patch("ai_guard.cli.__version__", "0.2.0"):
                for argv in ungated:
                    with self.subTest(location="incompatible", argv=argv):
                        code, stdout, stderr = _run_in_dir(root, argv)
                        self.assertEqual(code, cli.EXIT_FAIL)
                        self.assertEqual(stderr, "")
                        self.assertIn("[fail] engine:", stdout)
                        self.assertIn("uv tool install --force", stdout)

    def test_doctor_cli_healthy_local_and_ci(self) -> None:
        from ai_guard.adapters import sync_adapters
        from ai_guard.core.lock import lock_repo
        from ai_guard.core.policy import load_policy

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            try:
                _init_git_repo(root)
                subprocess.run(
                    ["git", "config", "core.hooksPath", ".githooks"],
                    cwd=root,
                    check=True,
                    capture_output=True,
                    text=True,
                )
                _write_blueprint(root, {"harnesses": ["claude", "antigravity"]})
                (root / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
                policy = load_policy(root)
                self.assertTrue(sync_adapters(root, policy).passed)
                lock_repo(root, policy)

                with mock.patch("shutil.which", side_effect=lambda name: f"/usr/bin/{name}"):
                    code, stdout, stderr = _run_in_dir(root, ["doctor"])
                    self.assertEqual(code, cli.EXIT_OK, stdout)
                    self.assertEqual(stderr, "")
                    self.assertIn("[ok] engine:", stdout)
                    self.assertIn("[ok] git: /usr/bin/git", stdout)
                    self.assertIn("[ok] uv: /usr/bin/uv", stdout)
                    self.assertIn("[ok] harness:claude:", stdout)
                    self.assertIn("[ok] harness:antigravity:", stdout)
                    self.assertIn("[warn] antigravity-policy:", stdout)
                    self.assertIn("fix:", stdout)

                    ci_code, ci_stdout, ci_stderr = _run_in_dir(root, ["doctor", "--ci"])
                    self.assertEqual(ci_code, cli.EXIT_OK, ci_stdout)
                    self.assertEqual(ci_stderr, "")
                    self.assertIn("[ok] engine:", ci_stdout)
                    self.assertIn("[ok] git: /usr/bin/git", ci_stdout)
                    self.assertIn("[ok] uv: /usr/bin/uv", ci_stdout)
                    self.assertIn("[ok] adapter-drift:", ci_stdout)
                    self.assertNotIn("hooks-path", ci_stdout)
                    self.assertNotIn("antigravity-policy", ci_stdout)
            finally:
                for dirpath, _dirnames, filenames in os.walk(root):
                    for filename in filenames:
                        try:
                            os.chmod(Path(dirpath) / filename, 0o644)
                        except OSError:
                            pass

    def test_doctor_cli_extended_harnesses_local_and_ci(self) -> None:
        from ai_guard.adapters import sync_adapters
        from ai_guard.core.lock import lock_repo, unlock_repo
        from ai_guard.core.policy import load_policy

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            try:
                _init_git_repo(root)
                subprocess.run(
                    ["git", "config", "core.hooksPath", ".githooks"],
                    cwd=root,
                    check=True,
                    capture_output=True,
                    text=True,
                )
                _write_blueprint(
                    root,
                    {"harnesses": ["gemini_cli", "codex", "cursor", "opencode"]},
                )
                (root / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
                policy = load_policy(root)
                self.assertTrue(sync_adapters(root, policy).passed)
                lock_repo(root, policy)

                with mock.patch("shutil.which", side_effect=lambda name: f"/usr/bin/{name}"):
                    code, stdout, stderr = _run_in_dir(root, ["doctor"])
                    self.assertEqual(code, cli.EXIT_OK, stdout)
                    self.assertEqual(stderr, "")
                    for harness in ("gemini_cli", "codex", "cursor", "opencode"):
                        self.assertIn(f"[ok] harness:{harness}:", stdout)
                    for policy_warn in (
                        "gemini-cli-policy",
                        "codex-policy",
                        "cursor-policy",
                        "opencode-policy",
                    ):
                        self.assertIn(f"[warn] {policy_warn}:", stdout)

                    ci_code, ci_stdout, ci_stderr = _run_in_dir(root, ["doctor", "--ci"])
                    self.assertEqual(ci_code, cli.EXIT_OK, ci_stdout)
                    self.assertEqual(ci_stderr, "")
                    self.assertIn("[ok] adapter-drift:", ci_stdout)
                    self.assertNotIn("gemini-cli-policy", ci_stdout)
                    self.assertNotIn("opencode-policy", ci_stdout)

                    unlock_repo(root, policy)
                    (root / ".opencode" / "plugins" / "ai-guard.js").write_text(
                        "// broken\n", encoding="utf-8"
                    )
                    (root / ".cursor" / "hooks.json").write_text(
                        json.dumps({"version": 2, "hooks": {}}), encoding="utf-8"
                    )
                    lock_repo(root, policy)

                    bad_code, bad_stdout, bad_stderr = _run_in_dir(root, ["doctor"])
                    self.assertEqual(bad_code, cli.EXIT_FAIL, bad_stdout)
                    self.assertEqual(bad_stderr, "")
                    self.assertIn("[fail] harness:opencode:", bad_stdout)
                    self.assertIn("[fail] harness:cursor:", bad_stdout)
            finally:
                for dirpath, _dirnames, filenames in os.walk(root):
                    for filename in filenames:
                        try:
                            os.chmod(Path(dirpath) / filename, 0o644)
                        except OSError:
                            pass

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

    def test_cp1252_stdio_handles_unicode_output(self) -> None:
        from ai_guard.core.ci import CiResult
        from ai_guard.core.guardrails import Finding
        from ai_guard.core.policy import Policy
        from ai_guard.core.verify import CheckRunResult, StackRunResult

        out_buf = io.BytesIO()
        err_buf = io.BytesIO()
        out_stream = io.TextIOWrapper(out_buf, encoding="cp1252", errors="strict")
        err_stream = io.TextIOWrapper(err_buf, encoding="cp1252", errors="strict")

        failed_check = CheckRunResult(
            name="biome-check",
            argv=("npm", "exec", "--no", "--", "biome", "check", "."),
            returncode=1,
            seconds=0.1,
            output_tail=("\u276f src/core/index.ts:5:1",),
        )
        ci_result = CiResult(
            passed=False,
            diff_range="HEAD~1...HEAD",
            drift_findings=(),
            range_findings=(
                Finding(
                    rule="ts-ignore",
                    message="// @ts-ignore",
                    path="src/core/index.ts",
                    line_no=5,
                    hint="Remove the suppression.",
                ),
            ),
            protected_notices=(),
            stack_result=StackRunResult(
                passed=False,
                results=(failed_check,),
                failed=failed_check,
            ),
            summary_written=False,
        )
        fake_policy = mock.MagicMock(spec=Policy)

        with (
            mock.patch.object(sys, "stdout", out_stream),
            mock.patch.object(sys, "stderr", err_stream),
            mock.patch.object(
                cli, "check_compatibility", return_value=(Path("."), fake_policy)
            ),
            mock.patch("ai_guard.core.ci.run_ci", return_value=ci_result),
        ):
            code = cli.main(["ci", "--base", "HEAD~1"])
            out_stream.flush()
            err_stream.flush()

        stdout_text = out_buf.getvalue().decode("utf-8")
        stderr_text = err_buf.getvalue().decode("utf-8")
        self.assertEqual(code, cli.EXIT_FAIL, stderr_text)
        self.assertEqual(stderr_text, "")
        self.assertIn("[ts-ignore]", stdout_text)
        self.assertIn("\u276f src/core/index.ts:5:1", stdout_text)
        self.assertIn("ci failed:", stdout_text)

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

            parser = cli.build_parser()
            parsed_before = parser.parse_args(["task", "start", "--worktree", "docs/specs/draft.md"])
            self.assertTrue(parsed_before.worktree)
            self.assertEqual(parsed_before.spec, "docs/specs/draft.md")
            parsed_after = parser.parse_args(["task", "start", "docs/specs/draft.md", "--worktree"])
            self.assertTrue(parsed_after.worktree)
            self.assertEqual(parsed_after.spec, "docs/specs/draft.md")
            parsed_micro = parser.parse_args(["task", "start", "--micro", "--worktree"])
            self.assertTrue(parsed_micro.worktree)
            self.assertTrue(parsed_micro.micro)
            parsed_done = parser.parse_args(["task", "done", "--abort", "--worktree", "t1"])
            self.assertTrue(parsed_done.abort)
            self.assertEqual(parsed_done.worktree, "t1")


def _init_hook_repo(root: Path, *, blueprint_overrides: dict[str, object] | None = None) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _init_git_repo(root)
    for key, val in (
        ("user.name", "Test User"),
        ("user.email", "test@example.com"),
        ("commit.gpgsign", "false"),
    ):
        subprocess.run(["git", "config", key, val], cwd=root, check=True, capture_output=True, text=True)
    _write_blueprint(root, blueprint_overrides)
    (root / "src" / "demo").mkdir(parents=True, exist_ok=True)
    (root / "src" / "demo" / "app.py").write_text(
        "def greet() -> str:\n    return 'ok'\n", encoding="utf-8"
    )
    (root / "pyproject.toml").write_text("[project]\nname = 'demo'\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=root, check=True, capture_output=True, text=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=root, check=True, capture_output=True, text=True)
    return root


def _load_hook_fixture(harness: str, name: str, repo_root: Path) -> bytes:
    raw = json.loads((_FIXTURES_DIR / harness / name).read_text(encoding="utf-8"))
    root_str = str(repo_root)

    def _rewrite(obj: object) -> object:
        if isinstance(obj, str):
            for placeholder in (r"D:\work\demo", r"d:\work\demo"):
                if obj.lower().startswith(placeholder.lower()):
                    return root_str + obj[len(placeholder) :]
            return obj
        if isinstance(obj, list):
            return [_rewrite(item) for item in obj]
        if isinstance(obj, dict):
            return {k: _rewrite(v) for k, v in obj.items()}
        return obj

    return json.dumps(_rewrite(raw), ensure_ascii=False).encode("utf-8")


def _run_hook_in_dir(
    cwd: Path,
    argv: list[str],
    stdin_bytes: bytes,
    *,
    env: dict[str, str] | None = None,
) -> tuple[int, str, str]:
    fake_stdin = io.TextIOWrapper(io.BytesIO(stdin_bytes), encoding="cp1252")
    env_ctx = mock.patch.dict(os.environ, env, clear=False) if env is not None else contextlib.nullcontext()
    with env_ctx, mock.patch.object(sys, "stdin", fake_stdin):
        return _run_in_dir(cwd, argv)


class HookCliTests(unittest.TestCase):
    def test_claude_fixtures_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = _init_hook_repo(Path(tmp))

            code, out, err = _run_hook_in_dir(
                root,
                ["hook", "claude", "pre-edit"],
                _load_hook_fixture("claude", "pre-edit-pyproject.json", root),
            )
            self.assertEqual(code, cli.EXIT_OK)
            self.assertEqual(err, "")
            parsed = json.loads(out)
            self.assertEqual(parsed["hookSpecificOutput"]["permissionDecision"], "deny")
            self.assertIn("ai-guard unlock", parsed["hookSpecificOutput"]["permissionDecisionReason"])

            code, out, err = _run_hook_in_dir(
                root,
                ["hook", "claude", "pre-edit"],
                _load_hook_fixture("claude", "pre-edit-write.json", root),
            )
            self.assertEqual(code, cli.EXIT_OK)
            self.assertEqual(out, "")
            self.assertEqual(err, "")

            code, out, err = _run_hook_in_dir(
                root,
                ["hook", "claude", "pre-shell"],
                _load_hook_fixture("claude", "pre-shell-unlock.json", root),
            )
            self.assertEqual(code, cli.EXIT_OK)
            self.assertEqual(err, "")
            self.assertEqual(json.loads(out)["hookSpecificOutput"]["permissionDecision"], "ask")

            code, out, err = _run_hook_in_dir(
                root,
                ["hook", "claude", "pre-shell"],
                _load_hook_fixture("claude", "pre-shell-bash.json", root),
            )
            self.assertEqual(code, cli.EXIT_OK)
            self.assertEqual(out, "")
            self.assertEqual(err, "")

            # PostEdit with added # noqa blocks and prints fix hint
            (root / "src" / "demo" / "app.py").write_text(
                "def greet() -> str:\n    return 'ok'  # noqa\n", encoding="utf-8"
            )
            code, out, err = _run_hook_in_dir(
                root,
                ["hook", "claude", "post-edit"],
                _load_hook_fixture("claude", "post-edit.json", root),
            )
            self.assertEqual(code, cli.EXIT_OK)
            self.assertEqual(err, "")
            post_out = json.loads(out)
            self.assertEqual(post_out["decision"], "block")
            self.assertIn("fix:", post_out["reason"])

            # Stop in execute phase blocks; stop_hook_active=True allows with warning
            save_state(root, TaskState(phase="execute", task_id="t1", tier=1))
            code, out, err = _run_hook_in_dir(
                root,
                ["hook", "claude", "stop"],
                _load_hook_fixture("claude", "stop.json", root),
            )
            self.assertEqual(code, cli.EXIT_OK)
            self.assertEqual(json.loads(out)["decision"], "block")
            self.assertIn("ai-guard verify", json.loads(out)["reason"])

            stop_loop_payload = json.loads(_load_hook_fixture("claude", "stop.json", root))
            stop_loop_payload["stop_hook_active"] = True
            code, out, err = _run_hook_in_dir(
                root,
                ["hook", "claude", "stop"],
                json.dumps(stop_loop_payload).encode("utf-8"),
            )
            self.assertEqual(code, cli.EXIT_OK)
            self.assertEqual(out, "")
            self.assertIn("loop_guard", err)

    def test_antigravity_fixtures_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = _init_hook_repo(Path(tmp))
            agents_dir = root / ".agents"
            agents_dir.mkdir(exist_ok=True)

            code, out, err = _run_hook_in_dir(
                agents_dir,
                ["hook", "antigravity", "pre-tool"],
                _load_hook_fixture("antigravity", "pre-tool-edit-pyproject.json", root),
            )
            self.assertEqual(code, cli.EXIT_OK)
            self.assertEqual(err, "")
            deny_out = json.loads(out)
            self.assertEqual(deny_out["decision"], "deny")
            self.assertIn("ai-guard unlock", deny_out["reason"])

            # Neutral PreToolUse MUST emit strictly empty stdout (""), never "{}"
            code, out, err = _run_hook_in_dir(
                agents_dir,
                ["hook", "antigravity", "pre-tool"],
                _load_hook_fixture("antigravity", "pre-tool-write-file.json", root),
            )
            self.assertEqual(code, cli.EXIT_OK)
            self.assertEqual(out, "")
            self.assertEqual(err, "")

            code, out, err = _run_hook_in_dir(
                agents_dir,
                ["hook", "antigravity", "pre-tool"],
                _load_hook_fixture("antigravity", "pre-tool-no-verify.json", root),
            )
            self.assertEqual(code, cli.EXIT_OK)
            self.assertEqual(err, "")
            nv_out = json.loads(out)
            self.assertEqual(nv_out["decision"], "deny")
            self.assertIn("ai-guard verify", nv_out["reason"])

            ask_payload = {
                "hookEventName": "PreToolUse",
                "cwd": str(root),
                "toolCall": {"name": "run_command", "args": {"CommandLine": "ai-guard unlock"}},
            }
            code, out, _err = _run_hook_in_dir(
                agents_dir,
                ["hook", "antigravity", "pre-tool"],
                json.dumps(ask_payload).encode("utf-8"),
            )
            self.assertEqual(code, cli.EXIT_OK)
            self.assertEqual(json.loads(out)["decision"], "force_ask")

            unknown_payload = {
                "hookEventName": "PreToolUse",
                "cwd": str(root),
                "toolCall": {"name": "read_file", "args": {"Path": str(root / "pyproject.toml")}},
            }
            code, out, _err = _run_hook_in_dir(
                agents_dir,
                ["hook", "antigravity", "pre-tool"],
                json.dumps(unknown_payload).encode("utf-8"),
            )
            self.assertEqual(code, cli.EXIT_OK)
            self.assertEqual(out, "")

            code, out, _err = _run_hook_in_dir(
                agents_dir,
                ["hook", "antigravity", "post-tool"],
                _load_hook_fixture("antigravity", "post-tool-edit-file.json", root),
            )
            self.assertEqual(code, cli.EXIT_OK)
            self.assertEqual(json.loads(out), {})

            save_state(root, TaskState(phase="execute", task_id="t1", tier=1))
            code, out, _err = _run_hook_in_dir(
                agents_dir,
                ["hook", "antigravity", "stop"],
                _load_hook_fixture("antigravity", "stop.json", root),
            )
            self.assertEqual(code, cli.EXIT_OK)
            self.assertEqual(json.loads(out)["decision"], "continue")

            code, out, _err = _run_hook_in_dir(
                agents_dir,
                ["hook", "antigravity", "stop"],
                _load_hook_fixture("antigravity", "stop-not-idle.json", root),
            )
            self.assertEqual(code, cli.EXIT_OK)
            self.assertEqual(json.loads(out), {})

    def test_shared_hook_plumbing_cwd_fallbacks_and_pre_event_aliases(self) -> None:
        for pre_name in (
            "pre-edit",
            "pre-shell",
            "pre-tool",
            "PreToolUse",
            "before-tool",
            "BeforeTool",
            "before-shell",
            "beforeShellExecution",
            "tool.execute.before",
        ):
            with self.subTest(pre_name=pre_name):
                self.assertTrue(cli._is_pre_event(pre_name))

        for non_pre in (
            "post-edit",
            "post-tool",
            "after-tool",
            "afterFileEdit",
            "stop",
            "after-agent",
            "session.idle",
        ):
            with self.subTest(non_pre=non_pre):
                self.assertFalse(cli._is_pre_event(non_pre))

        with tempfile.TemporaryDirectory() as tmp:
            root = _init_hook_repo(Path(tmp))
            other = Path(tmp) / "other"
            other.mkdir()
            self.assertEqual(cli._candidate_hook_cwd({"cwd": str(root)}), root)
            self.assertEqual(cli._candidate_hook_cwd({"workspacePaths": [str(root)]}), root)
            self.assertEqual(cli._candidate_hook_cwd({"workspace_roots": [str(root)]}), root)
            self.assertEqual(cli._candidate_hook_cwd({"worktree": str(root)}), root)
            self.assertEqual(cli._candidate_hook_cwd({"directory": str(root)}), root)

            for key, value in (
                ("workspace_roots", [str(root)]),
                ("worktree", str(root)),
                ("directory", str(root)),
            ):
                with self.subTest(fallback_key=key):
                    payload = {
                        "hook_event_name": "BeforeTool",
                        key: value,
                        "tool_name": "replace",
                        "tool_input": {"file_path": str(root / "pyproject.toml")},
                    }
                    code, out, err = _run_hook_in_dir(
                        other,
                        ["hook", "gemini_cli", "pre-edit"],
                        json.dumps(payload).encode("utf-8"),
                    )
                    self.assertEqual(code, cli.EXIT_OK)
                    self.assertEqual(err, "")
                    parsed = json.loads(out)
                    self.assertEqual(parsed["decision"], "deny")
                    self.assertIn("ai-guard unlock", parsed["reason"])

            code, out, _err = _run_hook_in_dir(
                root,
                ["hook", "gemini_cli", "before-tool"],
                b"{broken",
            )
            self.assertEqual(code, cli.EXIT_OK)
            bad_out = json.loads(out)
            self.assertEqual(bad_out["decision"], "deny")
            self.assertIn("ai-guard internal error", bad_out["reason"])

    def test_gemini_cli_fixtures_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = _init_hook_repo(Path(tmp))

            with mock.patch("subprocess.run", side_effect=AssertionError("unexpected subprocess")):
                code, out, err = _run_hook_in_dir(
                    root,
                    ["hook", "gemini_cli", "pre-edit"],
                    _load_hook_fixture("gemini_cli", "before-tool-pyproject.json", root),
                )
                self.assertEqual(code, cli.EXIT_OK)
                self.assertEqual(err, "")
                deny_out = json.loads(out)
                self.assertEqual(deny_out["decision"], "deny")
                self.assertIn("ai-guard unlock", deny_out["reason"])

                code, out, err = _run_hook_in_dir(
                    root,
                    ["hook", "gemini_cli", "pre-edit"],
                    _load_hook_fixture("gemini_cli", "before-tool-write.json", root),
                )
                self.assertEqual(code, cli.EXIT_OK)
                self.assertEqual(err, "")
                self.assertEqual(json.loads(out), {})

                code, out, err = _run_hook_in_dir(
                    root,
                    ["hook", "gemini_cli", "pre-edit"],
                    _load_hook_fixture("gemini_cli", "before-tool-replace.json", root),
                )
                self.assertEqual(code, cli.EXIT_OK)
                self.assertEqual(err, "")
                self.assertEqual(json.loads(out), {})

                code, out, err = _run_hook_in_dir(
                    root,
                    ["hook", "gemini_cli", "pre-shell"],
                    _load_hook_fixture("gemini_cli", "before-tool-shell.json", root),
                )
                self.assertEqual(code, cli.EXIT_OK)
                self.assertEqual(err, "")
                self.assertEqual(json.loads(out), {})

                code, out, err = _run_hook_in_dir(
                    root,
                    ["hook", "gemini_cli", "pre-shell"],
                    _load_hook_fixture("gemini_cli", "before-tool-no-verify.json", root),
                )
                self.assertEqual(code, cli.EXIT_OK)
                self.assertEqual(err, "")
                nv_out = json.loads(out)
                self.assertEqual(nv_out["decision"], "deny")
                self.assertIn("ai-guard verify", nv_out["reason"])

                code, out, err = _run_hook_in_dir(
                    root,
                    ["hook", "gemini_cli", "pre-shell"],
                    _load_hook_fixture("gemini_cli", "before-tool-unlock.json", root),
                )
                self.assertEqual(code, cli.EXIT_OK)
                self.assertEqual(err, "")
                ask_out = json.loads(out)
                self.assertEqual(ask_out["decision"], "ask")
                self.assertIn("human", ask_out["reason"].lower())

            # PostEdit with added # noqa blocks with actionable fix hint
            (root / "src" / "demo" / "app.py").write_text(
                "def greet() -> str:\n    return 'ok'  # noqa\n", encoding="utf-8"
            )
            code, out, err = _run_hook_in_dir(
                root,
                ["hook", "gemini_cli", "post-edit"],
                _load_hook_fixture("gemini_cli", "after-tool-edit.json", root),
            )
            self.assertEqual(code, cli.EXIT_OK)
            self.assertEqual(err, "")
            post_out = json.loads(out)
            self.assertEqual(post_out["decision"], "deny")
            self.assertIn("fix:", post_out["reason"])

            # Stop in execute phase blocks; stop_hook_active=True allows with warning
            save_state(root, TaskState(phase="execute", task_id="t1", tier=1))
            code, out, _err = _run_hook_in_dir(
                root,
                ["hook", "gemini_cli", "stop"],
                _load_hook_fixture("gemini_cli", "after-agent.json", root),
            )
            self.assertEqual(code, cli.EXIT_OK)
            stop_out = json.loads(out)
            self.assertEqual(stop_out["decision"], "deny")
            self.assertIn("ai-guard verify", stop_out["reason"])

            code, out, err = _run_hook_in_dir(
                root,
                ["hook", "gemini_cli", "stop"],
                _load_hook_fixture("gemini_cli", "after-agent-loop.json", root),
            )
            self.assertEqual(code, cli.EXIT_OK)
            self.assertEqual(json.loads(out), {})
            self.assertIn("loop_guard", err)

    def test_codex_fixtures_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = _init_hook_repo(Path(tmp))

            with mock.patch("subprocess.run", side_effect=AssertionError("unexpected subprocess")):
                code, out, err = _run_hook_in_dir(
                    root,
                    ["hook", "codex", "pre-edit"],
                    _load_hook_fixture("codex", "pre-tool-pyproject.json", root),
                )
                self.assertEqual(code, cli.EXIT_OK)
                self.assertEqual(err, "")
                deny_out = json.loads(out)
                self.assertEqual(deny_out["hookSpecificOutput"]["permissionDecision"], "deny")
                self.assertIn("ai-guard unlock", deny_out["hookSpecificOutput"]["permissionDecisionReason"])

                code, out, err = _run_hook_in_dir(
                    root,
                    ["hook", "codex", "pre-edit"],
                    _load_hook_fixture("codex", "pre-tool-apply-patch.json", root),
                )
                self.assertEqual(code, cli.EXIT_OK)
                self.assertEqual(out, "")
                self.assertEqual(err, "")

                abs_patch_payload = {
                    "hook_event_name": "PreToolUse",
                    "cwd": str(root),
                    "tool_name": "apply_patch",
                    "tool_input": {
                        "patch": f"*** Begin Patch\n*** Update File: {root / 'pyproject.toml'}\n*** End Patch\n"
                    },
                }
                code, out, err = _run_hook_in_dir(
                    root,
                    ["hook", "codex", "pre-edit"],
                    json.dumps(abs_patch_payload).encode("utf-8"),
                )
                self.assertEqual(code, cli.EXIT_OK)
                self.assertEqual(err, "")
                self.assertEqual(
                    json.loads(out)["hookSpecificOutput"]["permissionDecision"], "deny"
                )

                code, out, err = _run_hook_in_dir(
                    root,
                    ["hook", "codex", "pre-shell"],
                    _load_hook_fixture("codex", "pre-tool-bash.json", root),
                )
                self.assertEqual(code, cli.EXIT_OK)
                self.assertEqual(out, "")
                self.assertEqual(err, "")

                code, out, err = _run_hook_in_dir(
                    root,
                    ["hook", "codex", "pre-shell"],
                    _load_hook_fixture("codex", "pre-tool-no-verify.json", root),
                )
                self.assertEqual(code, cli.EXIT_OK)
                self.assertEqual(err, "")
                nv_out = json.loads(out)
                self.assertEqual(nv_out["hookSpecificOutput"]["permissionDecision"], "deny")
                self.assertIn("ai-guard verify", nv_out["hookSpecificOutput"]["permissionDecisionReason"])

                code, out, err = _run_hook_in_dir(
                    root,
                    ["hook", "codex", "pre-shell"],
                    _load_hook_fixture("codex", "pre-tool-unlock.json", root),
                )
                self.assertEqual(code, cli.EXIT_OK)
                self.assertEqual(err, "")
                ask_out = json.loads(out)
                self.assertEqual(ask_out["hookSpecificOutput"]["permissionDecision"], "deny")
                self.assertIn(
                    "Run this human-only command directly in your own terminal.",
                    ask_out["hookSpecificOutput"]["permissionDecisionReason"],
                )

            # PostEdit with added # noqa blocks with actionable fix hint
            (root / "src" / "demo" / "app.py").write_text(
                "def greet() -> str:\n    return 'ok'  # noqa\n", encoding="utf-8"
            )
            code, out, err = _run_hook_in_dir(
                root,
                ["hook", "codex", "post-edit"],
                _load_hook_fixture("codex", "post-tool-apply-patch.json", root),
            )
            self.assertEqual(code, cli.EXIT_OK)
            self.assertEqual(err, "")
            post_out = json.loads(out)
            self.assertEqual(post_out["decision"], "block")
            self.assertIn("fix:", post_out["reason"])

            # Stop in execute phase blocks; stop_hook_active=True allows with warning
            save_state(root, TaskState(phase="execute", task_id="t1", tier=1))
            code, out, _err = _run_hook_in_dir(
                root,
                ["hook", "codex", "stop"],
                _load_hook_fixture("codex", "stop.json", root),
            )
            self.assertEqual(code, cli.EXIT_OK)
            stop_out = json.loads(out)
            self.assertEqual(stop_out["decision"], "block")
            self.assertIn("ai-guard verify", stop_out["reason"])

            code, out, err = _run_hook_in_dir(
                root,
                ["hook", "codex", "stop"],
                _load_hook_fixture("codex", "stop-loop.json", root),
            )
            self.assertEqual(code, cli.EXIT_OK)
            self.assertEqual(out, "")
            self.assertIn("loop_guard", err)

            # Malformed JSON on PreEdit fails closed
            code, out, _err = _run_hook_in_dir(
                root,
                ["hook", "codex", "pre-edit"],
                b"{broken",
            )
            self.assertEqual(code, cli.EXIT_OK)
            bad_out = json.loads(out)
            self.assertEqual(bad_out["hookSpecificOutput"]["permissionDecision"], "deny")
            self.assertIn("ai-guard internal error", bad_out["hookSpecificOutput"]["permissionDecisionReason"])

    def test_cursor_fixtures_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = _init_hook_repo(base / "repo")
            other = base / "other"
            other.mkdir()

            with mock.patch("subprocess.run", side_effect=AssertionError("unexpected subprocess")):
                # workspace_roots fallback resolves repo root even when process cwd is outside repo
                code, out, err = _run_hook_in_dir(
                    other,
                    ["hook", "cursor", "pre-edit"],
                    _load_hook_fixture("cursor", "pre-tool-pyproject.json", root),
                )
                self.assertEqual(code, cli.EXIT_OK)
                self.assertEqual(err, "")
                deny_out = json.loads(out)
                self.assertEqual(deny_out["permission"], "deny")
                self.assertIn("ai-guard unlock", deny_out["user_message"])
                self.assertEqual(deny_out["user_message"], deny_out["agent_message"])

                code, out, err = _run_hook_in_dir(
                    root,
                    ["hook", "cursor", "pre-edit"],
                    _load_hook_fixture("cursor", "pre-tool-write.json", root),
                )
                self.assertEqual(code, cli.EXIT_OK)
                self.assertEqual(err, "")
                self.assertEqual(json.loads(out), {})

                code, out, err = _run_hook_in_dir(
                    root,
                    ["hook", "cursor", "pre-edit"],
                    _load_hook_fixture("cursor", "pre-tool-str-replace.json", root),
                )
                self.assertEqual(code, cli.EXIT_OK)
                self.assertEqual(err, "")
                self.assertEqual(json.loads(out), {})

                code, out, err = _run_hook_in_dir(
                    root,
                    ["hook", "cursor", "pre-shell"],
                    _load_hook_fixture("cursor", "before-shell.json", root),
                )
                self.assertEqual(code, cli.EXIT_OK)
                self.assertEqual(err, "")
                self.assertEqual(json.loads(out), {})

                code, out, err = _run_hook_in_dir(
                    root,
                    ["hook", "cursor", "pre-shell"],
                    _load_hook_fixture("cursor", "before-shell-no-verify.json", root),
                )
                self.assertEqual(code, cli.EXIT_OK)
                self.assertEqual(err, "")
                nv_out = json.loads(out)
                self.assertEqual(nv_out["permission"], "deny")
                self.assertIn("ai-guard verify", nv_out["agent_message"])

                code, out, err = _run_hook_in_dir(
                    root,
                    ["hook", "cursor", "pre-shell"],
                    _load_hook_fixture("cursor", "before-shell-unlock.json", root),
                )
                self.assertEqual(code, cli.EXIT_OK)
                self.assertEqual(err, "")
                ask_out = json.loads(out)
                self.assertEqual(ask_out["permission"], "ask")
                self.assertIn("human", ask_out["user_message"].lower())

            # afterFileEdit always emits {} even when # noqa is added
            (root / "src" / "demo" / "app.py").write_text(
                "def greet() -> str:\n    return 'ok'  # noqa\n", encoding="utf-8"
            )
            code, out, err = _run_hook_in_dir(
                root,
                ["hook", "cursor", "post-edit"],
                _load_hook_fixture("cursor", "after-file-edit.json", root),
            )
            self.assertEqual(code, cli.EXIT_OK)
            self.assertEqual(err, "")
            self.assertEqual(json.loads(out), {})

            # Stop in execute phase emits followup_message; loop_count > 0 emits {} with loop_guard warning
            save_state(root, TaskState(phase="execute", task_id="t1", tier=1))
            code, out, _err = _run_hook_in_dir(
                root,
                ["hook", "cursor", "stop"],
                _load_hook_fixture("cursor", "stop.json", root),
            )
            self.assertEqual(code, cli.EXIT_OK)
            stop_out = json.loads(out)
            self.assertIn("followup_message", stop_out)
            self.assertIn("ai-guard verify", stop_out["followup_message"])

            code, out, err = _run_hook_in_dir(
                root,
                ["hook", "cursor", "stop"],
                _load_hook_fixture("cursor", "stop-loop.json", root),
            )
            self.assertEqual(code, cli.EXIT_OK)
            self.assertEqual(json.loads(out), {})
            self.assertIn("loop_guard", err)

            # Malformed JSON on pre-edit and beforeShellExecution fails closed
            for event_name in ("pre-edit", "beforeShellExecution"):
                with self.subTest(event_name=event_name):
                    code, out, _err = _run_hook_in_dir(
                        root,
                        ["hook", "cursor", event_name],
                        b"{broken",
                    )
                    self.assertEqual(code, cli.EXIT_OK)
                    bad_out = json.loads(out)
                    self.assertEqual(bad_out["permission"], "deny")
                    self.assertIn("ai-guard internal error", bad_out["user_message"])
                    self.assertEqual(bad_out["user_message"], bad_out["agent_message"])

    def test_opencode_fixtures_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = _init_hook_repo(base / "repo")
            other = base / "other"
            other.mkdir()

            with mock.patch("subprocess.run", side_effect=AssertionError("unexpected subprocess")):
                # worktree/directory fallback resolves repo root even when process cwd is outside repo
                code, out, err = _run_hook_in_dir(
                    other,
                    ["hook", "opencode", "pre-tool"],
                    _load_hook_fixture("opencode", "before-pyproject.json", root),
                )
                self.assertEqual(code, cli.EXIT_OK)
                self.assertEqual(err, "")
                deny_out = json.loads(out)
                self.assertEqual(deny_out["action"], "deny")
                self.assertIn("ai-guard unlock", deny_out["reason"])

                for fixture in ("before-write.json", "before-edit.json", "before-bash.json"):
                    with self.subTest(fixture=fixture):
                        code, out, err = _run_hook_in_dir(
                            root,
                            ["hook", "opencode", "pre-tool"],
                            _load_hook_fixture("opencode", fixture, root),
                        )
                        self.assertEqual(code, cli.EXIT_OK)
                        self.assertEqual(out, "")
                        self.assertEqual(err, "")

                code, out, err = _run_hook_in_dir(
                    root,
                    ["hook", "opencode", "pre-tool"],
                    _load_hook_fixture("opencode", "before-no-verify.json", root),
                )
                self.assertEqual(code, cli.EXIT_OK)
                self.assertEqual(err, "")
                nv_out = json.loads(out)
                self.assertEqual(nv_out["action"], "deny")
                self.assertIn("ai-guard verify", nv_out["reason"])

                code, out, err = _run_hook_in_dir(
                    root,
                    ["hook", "opencode", "pre-tool"],
                    _load_hook_fixture("opencode", "before-unlock.json", root),
                )
                self.assertEqual(code, cli.EXIT_OK)
                self.assertEqual(err, "")
                ask_out = json.loads(out)
                self.assertEqual(ask_out["action"], "deny")
                self.assertIn("human", ask_out["reason"].lower())
                self.assertIn("own terminal", ask_out["reason"].lower())

            # PostEdit with added # noqa emits {"action": "deny", "reason": ...}
            (root / "src" / "demo" / "app.py").write_text(
                "def greet() -> str:\n    return 'ok'  # noqa\n", encoding="utf-8"
            )
            code, out, err = _run_hook_in_dir(
                root,
                ["hook", "opencode", "post-tool"],
                _load_hook_fixture("opencode", "after-edit.json", root),
            )
            self.assertEqual(code, cli.EXIT_OK)
            self.assertEqual(err, "")
            post_out = json.loads(out)
            self.assertEqual(post_out["action"], "deny")
            self.assertIn("fix:", post_out["reason"])

            # Stop in execute phase emits {"action": "deny", ...}; loop_guard emits "" with warning
            save_state(root, TaskState(phase="execute", task_id="t1", tier=1))
            code, out, _err = _run_hook_in_dir(
                root,
                ["hook", "opencode", "stop"],
                _load_hook_fixture("opencode", "session-idle.json", root),
            )
            self.assertEqual(code, cli.EXIT_OK)
            stop_out = json.loads(out)
            self.assertEqual(stop_out["action"], "deny")
            self.assertIn("ai-guard verify", stop_out["reason"])

            code, out, err = _run_hook_in_dir(
                root,
                ["hook", "opencode", "stop"],
                _load_hook_fixture("opencode", "session-idle-loop.json", root),
            )
            self.assertEqual(code, cli.EXIT_OK)
            self.assertEqual(out, "")
            self.assertIn("loop_guard", err)

            # Malformed JSON fails closed on Pre* and fails open on Post*/Stop
            for event_name in ("pre-tool", "tool.execute.before"):
                with self.subTest(event_name=event_name):
                    code, out, _err = _run_hook_in_dir(
                        root,
                        ["hook", "opencode", event_name],
                        b"{broken",
                    )
                    self.assertEqual(code, cli.EXIT_OK)
                    bad_out = json.loads(out)
                    self.assertEqual(bad_out["action"], "deny")
                    self.assertIn("ai-guard internal error", bad_out["reason"])

            for event_name in ("post-tool", "stop"):
                with self.subTest(event_name=event_name):
                    code, out, err = _run_hook_in_dir(
                        root,
                        ["hook", "opencode", event_name],
                        b"{broken",
                    )
                    self.assertEqual(code, cli.EXIT_OK)
                    self.assertEqual(out, "")
                    self.assertIn("invalid hook json", err.lower())

    def test_utf8_stdin_over_cp1252_and_hook_recording(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            root = _init_hook_repo(base / "repo")
            record_dir = base / "recordings" / "nested"
            payload = {
                "hookEventName": "PreToolUse",
                "cwd": str(root),
                "lastUserInput": "Cập nhật cấu hình tiếng Việt",
                "toolCall": {
                    "name": "edit_file",
                    "args": {"Path": str(root / "pyproject.toml")},
                },
            }
            raw_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")

            code, out, err = _run_hook_in_dir(
                root,
                ["hook", "antigravity", "pre-tool"],
                raw_bytes,
                env={"AI_GUARD_HOOK_RECORD": str(record_dir)},
            )
            self.assertEqual(code, cli.EXIT_OK)
            self.assertEqual(err, "")
            self.assertEqual(json.loads(out)["decision"], "deny")

            recorded = list(record_dir.glob("antigravity-pre-tool-*.json"))
            self.assertEqual(len(recorded), 1)
            self.assertEqual(recorded[0].read_text(encoding="utf-8"), raw_bytes.decode("utf-8"))

            # Unwritable/invalid record path warns on stderr without breaking hook
            blocking_file = base / "not-a-dir"
            blocking_file.write_text("x", encoding="utf-8")
            code, out, err = _run_hook_in_dir(
                root,
                ["hook", "antigravity", "pre-tool"],
                raw_bytes,
                env={"AI_GUARD_HOOK_RECORD": str(blocking_file)},
            )
            self.assertEqual(code, cli.EXIT_OK)
            self.assertEqual(json.loads(out)["decision"], "deny")
            self.assertIn("failed to record payload", err)

    def test_hook_compatibility_gate_per_event_kind(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = _init_hook_repo(Path(tmp))
            with mock.patch("ai_guard.cli.__version__", "0.2.0"):
                code, out, _err = _run_hook_in_dir(
                    root,
                    ["hook", "claude", "pre-edit"],
                    _load_hook_fixture("claude", "pre-edit-write.json", root),
                )
                self.assertEqual(code, cli.EXIT_OK)
                c_out = json.loads(out)
                self.assertEqual(c_out["hookSpecificOutput"]["permissionDecision"], "deny")
                self.assertIn("ai-guard 0.2.0 does not satisfy", c_out["hookSpecificOutput"]["permissionDecisionReason"])
                self.assertIn("uv tool install --force", c_out["hookSpecificOutput"]["permissionDecisionReason"])

                code, out, _err = _run_hook_in_dir(
                    root,
                    ["hook", "antigravity", "pre-tool"],
                    _load_hook_fixture("antigravity", "pre-tool-write-file.json", root),
                )
                self.assertEqual(code, cli.EXIT_OK)
                a_out = json.loads(out)
                self.assertEqual(a_out["decision"], "deny")
                self.assertIn("ai-guard 0.2.0 does not satisfy", a_out["reason"])

                code, out, err = _run_hook_in_dir(
                    root,
                    ["hook", "claude", "post-edit"],
                    _load_hook_fixture("claude", "post-edit.json", root),
                )
                self.assertEqual(code, cli.EXIT_OK)
                self.assertEqual(out, "")
                self.assertIn("ai-guard 0.2.0 does not satisfy", err)

                code, out, err = _run_hook_in_dir(
                    root,
                    ["hook", "antigravity", "stop"],
                    _load_hook_fixture("antigravity", "stop.json", root),
                )
                self.assertEqual(code, cli.EXIT_OK)
                self.assertEqual(json.loads(out), {})
                self.assertIn("ai-guard 0.2.0 does not satisfy", err)

    def test_hook_edge_cases_and_failure_policy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            outside = base / "outside"
            outside.mkdir()

            # Outside git repo -> neutral + warning
            outside_payload = {
                "hookEventName": "PreToolUse",
                "cwd": str(outside),
                "toolCall": {"name": "write_file", "args": {"Path": str(outside / "a.py")}},
            }
            code, out, err = _run_hook_in_dir(
                outside,
                ["hook", "antigravity", "pre-tool"],
                json.dumps(outside_payload).encode("utf-8"),
            )
            self.assertEqual(code, cli.EXIT_OK)
            self.assertEqual(out, "")
            self.assertTrue(err.strip())

            # Unknown harness -> exit 0 + stderr warning
            code, out, err = _run_hook_in_dir(
                outside,
                ["hook", "unknown_harness", "pre-edit"],
                b"{}",
            )
            self.assertEqual(code, cli.EXIT_OK)
            self.assertEqual(out, "")
            self.assertIn("unknown harness", err.lower())

            # Generic adapter -> exit 0 + empty stdout
            code, out, _err = _run_hook_in_dir(
                outside,
                ["hook", "generic", "pre-edit"],
                b"{}",
            )
            self.assertEqual(code, cli.EXIT_OK)
            self.assertEqual(out, "")

            # Malformed JSON -> Pre* denies, Post*/Stop warns + neutral
            code, out, _err = _run_hook_in_dir(
                outside,
                ["hook", "claude", "pre-edit"],
                b"{broken",
            )
            self.assertEqual(code, cli.EXIT_OK)
            bad_out = json.loads(out)
            self.assertEqual(bad_out["hookSpecificOutput"]["permissionDecision"], "deny")
            self.assertIn("ai-guard internal error", bad_out["hookSpecificOutput"]["permissionDecisionReason"])

            code, out, err = _run_hook_in_dir(
                outside,
                ["hook", "antigravity", "stop"],
                b"{broken",
            )
            self.assertEqual(code, cli.EXIT_OK)
            self.assertEqual(json.loads(out), {})
            self.assertIn("invalid hook json", err.lower())

            # Missing .blueprint.json in git repo -> Pre* denies with doctor hint, Stop warns + neutral
            bare_repo = base / "bare_repo"
            bare_repo.mkdir()
            _init_git_repo(bare_repo)
            code, out, _err = _run_hook_in_dir(
                bare_repo,
                ["hook", "claude", "pre-edit"],
                json.dumps(
                    {
                        "hook_event_name": "PreToolUse",
                        "cwd": str(bare_repo),
                        "tool_name": "Edit",
                        "tool_input": {"file_path": str(bare_repo / "a.py")},
                    }
                ).encode("utf-8"),
            )
            self.assertEqual(code, cli.EXIT_OK)
            self.assertIn("ai-guard doctor", json.loads(out)["hookSpecificOutput"]["permissionDecisionReason"])

            # Internal exception from evaluate_event -> Pre* denies, Stop warns + neutral
            repo = _init_hook_repo(base / "valid_repo")
            with mock.patch("ai_guard.core.rules.evaluate_event", side_effect=RuntimeError("boom")):
                code, out, _err = _run_hook_in_dir(
                    repo,
                    ["hook", "antigravity", "pre-tool"],
                    _load_hook_fixture("antigravity", "pre-tool-write-file.json", repo),
                )
                self.assertEqual(code, cli.EXIT_OK)
                exc_out = json.loads(out)
                self.assertEqual(exc_out["decision"], "deny")
                self.assertIn("ai-guard internal error: boom", exc_out["reason"])

                code, out, err = _run_hook_in_dir(
                    repo,
                    ["hook", "claude", "stop"],
                    _load_hook_fixture("claude", "stop.json", repo),
                )
                self.assertEqual(code, cli.EXIT_OK)
                self.assertEqual(out, "")
                self.assertIn("boom", err)

            # Subdirectory cwd resolves to repo root cleanly
            sub_payload = {
                "hook_event_name": "PreToolUse",
                "cwd": str(repo / "src"),
                "tool_name": "Edit",
                "tool_input": {"file_path": str(repo / "pyproject.toml")},
            }
            code, out, _err = _run_hook_in_dir(
                repo / "src",
                ["hook", "claude", "pre-edit"],
                json.dumps(sub_payload).encode("utf-8"),
            )
            self.assertEqual(code, cli.EXIT_OK)
            self.assertEqual(json.loads(out)["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_subprocess_utf8_hook_invocation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = _init_hook_repo(Path(tmp))
            payload = {
                "hook_event_name": "PreToolUse",
                "cwd": str(root),
                "prompt": "Kiểm tra tiếng Việt UTF-8",
                "tool_name": "Edit",
                "tool_input": {"file_path": str(root / "pyproject.toml")},
            }
            env = dict(os.environ)
            env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
            proc = subprocess.run(
                [sys.executable, "-m", "ai_guard", "hook", "claude", "pre-edit"],
                input=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                cwd=root,
                env=env,
                capture_output=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0)
            out = json.loads(proc.stdout.decode("utf-8"))
            self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_pre_hooks_avoid_spawning_git_subprocess(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = _init_hook_repo(Path(tmp))
            with mock.patch(
                "subprocess.run", side_effect=AssertionError("unexpected subprocess")
            ):
                code, out, err = _run_hook_in_dir(
                    root,
                    ["hook", "antigravity", "pre-tool"],
                    _load_hook_fixture("antigravity", "pre-tool-write-file.json", root),
                )
                self.assertEqual(code, cli.EXIT_OK)
                self.assertEqual(out, "")
                self.assertEqual(err, "")

                code, out, err = _run_hook_in_dir(
                    root,
                    ["hook", "claude", "pre-edit"],
                    _load_hook_fixture("claude", "pre-edit-pyproject.json", root),
                )
                self.assertEqual(code, cli.EXIT_OK)
                self.assertEqual(err, "")
                self.assertEqual(
                    json.loads(out)["hookSpecificOutput"]["permissionDecision"], "deny"
                )

                code, out, err = _run_hook_in_dir(
                    root,
                    ["hook", "antigravity", "pre-tool"],
                    _load_hook_fixture("antigravity", "pre-tool-no-verify.json", root),
                )
                self.assertEqual(code, cli.EXIT_OK)
                self.assertEqual(err, "")
                self.assertEqual(json.loads(out)["decision"], "deny")

    def test_get_git_dir_and_common_dir_fast_paths(self) -> None:
        from ai_guard.core.gitutil import get_git_common_dir, get_git_dir

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            main_repo = base / "main_repo"
            (main_repo / ".git").mkdir(parents=True)
            with (
                mock.patch.dict(os.environ, {}, clear=False),
                mock.patch(
                    "subprocess.run", side_effect=AssertionError("unexpected subprocess")
                ),
            ):
                os.environ.pop("GIT_DIR", None)
                os.environ.pop("GIT_COMMON_DIR", None)
                self.assertEqual(get_git_common_dir(main_repo), (main_repo / ".git").resolve())

            wt = base / "wt"
            wt.mkdir()
            target_dir = base / "main" / ".git" / "worktrees" / "wt"
            target_dir.mkdir(parents=True)
            (target_dir / "commondir").write_text("../..\n", encoding="utf-8")
            (wt / ".git").write_text(f"gitdir: {target_dir}\n", encoding="utf-8")

            with (
                mock.patch.dict(os.environ, {}, clear=False),
                mock.patch(
                    "subprocess.run", side_effect=AssertionError("unexpected subprocess")
                ),
            ):
                os.environ.pop("GIT_DIR", None)
                os.environ.pop("GIT_COMMON_DIR", None)
                self.assertEqual(get_git_dir(wt), target_dir.resolve())
                self.assertEqual(get_git_common_dir(wt), (base / "main" / ".git").resolve())

            rel_wt = base / "rel_wt"
            rel_wt.mkdir()
            rel_target = rel_wt / ".worktrees" / "wt2"
            rel_target.mkdir(parents=True)
            (rel_wt / ".git").write_text("gitdir: .worktrees/wt2\n", encoding="utf-8")
            with (
                mock.patch.dict(os.environ, {}, clear=False),
                mock.patch(
                    "subprocess.run", side_effect=AssertionError("unexpected subprocess")
                ),
            ):
                os.environ.pop("GIT_DIR", None)
                self.assertEqual(get_git_dir(rel_wt), rel_target.resolve())

    def test_pre_edit_hook_with_autonomy_enabled_avoids_git_subprocess(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = _init_hook_repo(Path(tmp))
            _write_blueprint(
                root,
                {
                    "engine": ">=0.1.6,<0.2",
                    "protected_files": ["pyproject.toml"],
                    "autonomy": {"enabled": True, "backlog": "docs/BACKLOG.md"},
                },
            )
            save_auto_state(root, AutoState(active=True, run_id="hook-run"))
            (root / "docs").mkdir(exist_ok=True)
            (root / "docs" / "BACKLOG.md").write_text("- [ ] docs/specs/a.md\n", encoding="utf-8")
            payload = {
                "hook_event_name": "PreToolUse",
                "cwd": str(root),
                "tool_name": "Edit",
                "tool_input": {"file_path": str(root / "docs" / "BACKLOG.md")},
            }
            with mock.patch(
                "subprocess.run", side_effect=AssertionError("unexpected subprocess")
            ):
                code, out, err = _run_hook_in_dir(
                    root,
                    ["hook", "claude", "pre-edit"],
                    json.dumps(payload).encode("utf-8"),
                )
            self.assertEqual(code, cli.EXIT_OK)
            self.assertEqual(err, "")
            self.assertEqual(
                json.loads(out)["hookSpecificOutput"]["permissionDecision"], "deny"
            )


class AutoCliTests(unittest.TestCase):
    def test_auto_start_next_status_stop_resume_and_corrupt_state_through_cli(self) -> None:
        from ai_guard.core.state import AutoState, AutoTaskRecord, auto_state_path, save_auto_state

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            root = base / "repo"
            root.mkdir()
            try:
                _init_git_repo(root)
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
                _write_blueprint(root, {"engine": ">=0.1.6,<0.2"})

                # Disabled: status succeeds, start/next/resume fail with fix:
                code, stdout, stderr = _run_in_dir(root, ["auto", "status"])
                self.assertEqual(code, cli.EXIT_OK)
                self.assertEqual(stderr, "")
                self.assertIn("enabled: false", stdout)

                for subcmd in ("start", "next", "review", "ship", "resume"):
                    code, stdout, stderr = _run_in_dir(root, ["auto", subcmd])
                    self.assertEqual(code, cli.EXIT_FAIL)
                    self.assertEqual(stdout, "")
                    self.assertIn("autonomy is disabled", stderr)
                    self.assertIn("fix:", stderr)

                # Enable autonomy: missing backlog returns EXIT_CONFIG (3)
                fake_reviewer = base / "fake_reviewer.py"
                fake_reviewer.write_text(
                    "import os, re, sys\n"
                    "bundle = sys.stdin.read()\n"
                    "m = re.search(r'^fingerprint:\\s*(\\S+)', bundle, re.M)\n"
                    "fp = m.group(1) if m else 'missing'\n"
                    "verdict = os.environ.get('FAKE_CLI_REVIEW_VERDICT', 'pass')\n"
                    "sys.stdout.write(f'---\\nverdict: {verdict}\\nreviewer: openai/gpt-5\\ndiff_sha256: {fp}\\n---\\n## Findings\\nCLI check.\\n')\n",
                    encoding="utf-8",
                )
                _write_blueprint(
                    root,
                    {
                        "engine": ">=0.1.6,<0.2",
                        "autonomy": {
                            "enabled": True,
                            "executor": "anthropic/claude-sonnet-4",
                            "reviewers": {"openai/gpt-5": [sys.executable, str(fake_reviewer)]},
                        },
                    },
                )
                (root / "docs" / "specs").mkdir(parents=True)
                (root / "docs" / "specs" / "feat.md").write_text(
                    "---\nstatus: APPROVED\ntier: 2\ntouch:\n  - +src/feat.py\n---\n# Feat\n",
                    encoding="utf-8",
                )
                (root / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
                subprocess.run(
                    ["git", "add", "-A"],
                    cwd=root,
                    check=True,
                    capture_output=True,
                    text=True,
                )
                subprocess.run(
                    ["git", "commit", "-m", "blueprint and spec"],
                    cwd=root,
                    check=True,
                    capture_output=True,
                    text=True,
                )

                with (
                    mock.patch(
                        "ai_guard.core.ci_review.check_github_base_protection",
                        return_value=(True, "ok", None),
                    ),
                    mock.patch(
                        "ai_guard.core.ci_review.check_remote_autonomy_pause",
                        return_value=(False, None, None),
                    ),
                ):
                    code, _stdout, stderr = _run_in_dir(root, ["auto", "start"])
                    self.assertEqual(code, cli.EXIT_CONFIG)
                    self.assertIn("BACKLOG.md", stderr)

                # Add valid backlog and commit, then run auto start + auto next
                (root / "docs" / "BACKLOG.md").write_text(
                    "- [ ] docs/specs/feat.md\n", encoding="utf-8"
                )
                subprocess.run(
                    ["git", "add", "docs/BACKLOG.md"],
                    cwd=root,
                    check=True,
                    capture_output=True,
                    text=True,
                )
                subprocess.run(
                    ["git", "commit", "-m", "add backlog"],
                    cwd=root,
                    check=True,
                    capture_output=True,
                    text=True,
                )

                with (
                    mock.patch(
                        "ai_guard.core.ci_review.check_github_base_protection",
                        return_value=(True, "ok", None),
                    ),
                    mock.patch(
                        "ai_guard.core.ci_review.check_remote_autonomy_pause",
                        return_value=(False, None, None),
                    ),
                ):
                    code, stdout, stderr = _run_in_dir(
                        root, ["auto", "start", "--executor", "anthropic/claude-sonnet-4"]
                    )
                    self.assertEqual(code, cli.EXIT_OK, stderr)
                    self.assertIn("Started autonomous session", stdout)

                    code, stdout, stderr = _run_in_dir(root, ["auto", "next"])
                    self.assertEqual(code, cli.EXIT_OK, stderr)
                    self.assertIn("Started autonomous task", stdout)
                    self.assertIn("worktree:", stdout)

                from ai_guard.core.fingerprint import compute_tree_fingerprint
                from ai_guard.core.review import review_path
                from ai_guard.core.state import load_auto_state, load_state
                from ai_guard.core.verify import CheckRunResult, write_report

                wt_root = Path(load_auto_state(root).active_worktree or "").resolve()
                (wt_root / "src").mkdir(exist_ok=True)
                (wt_root / "src" / "feat.py").write_text("x = 1\n", encoding="utf-8")
                fp = compute_tree_fingerprint(wt_root)
                write_report(
                    wt_root,
                    engine_version=__version__,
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
                with mock.patch.dict(os.environ, {"FAKE_CLI_REVIEW_VERDICT": "fail"}, clear=False):
                    code, stdout, stderr = _run_in_dir(wt_root, ["auto", "review"])
                self.assertEqual(code, cli.EXIT_FAIL)
                self.assertEqual(stdout, "")
                self.assertIn("verdict: fail", stderr)
                self.assertIn("fix:", stderr)
                self.assertFalse(review_path(wt_root).exists())

                with mock.patch.dict(os.environ, {"FAKE_CLI_REVIEW_VERDICT": "pass"}, clear=False):
                    code, stdout, stderr = _run_in_dir(wt_root, ["auto", "review"])
                self.assertEqual(code, cli.EXIT_OK, stderr)
                self.assertIn("Autonomous review passed", stdout)
                self.assertTrue(review_path(wt_root).is_file())

                code, stdout, stderr = _run_in_dir(root, ["auto", "status"])
                self.assertEqual(code, cli.EXIT_OK, stderr)
                self.assertIn("- docs/specs/feat.md: in_progress", stdout)

                # Exercise stop + resume with needs_human reset
                save_auto_state(
                    root,
                    AutoState(
                        active=True,
                        run_id="cli-run",
                        tasks={"docs/specs/feat.md": AutoTaskRecord(status="needs_human")},
                    ),
                )

                code, stdout, stderr = _run_in_dir(
                    root, ["auto", "stop", "--reason", "cli halt"]
                )
                self.assertEqual(code, cli.EXIT_OK)
                self.assertEqual(stderr, "")
                self.assertIn("cli halt", stdout)

                code, stdout, stderr = _run_in_dir(
                    root, ["auto", "resume", "--spec", "docs/specs/feat.md"]
                )
                self.assertEqual(code, cli.EXIT_OK)
                self.assertEqual(stderr, "")
                self.assertIn("reset docs/specs/feat.md to pending", stdout)

                # Corrupt auto-state.json -> EXIT_CONFIG (3) on status
                auto_state_path(root).write_text("{corrupt", encoding="utf-8")
                code, _stdout, stderr = _run_in_dir(root, ["auto", "status"])
                self.assertEqual(code, cli.EXIT_CONFIG)
                self.assertIn("ai-guard auto stop", stderr)
            finally:
                for dirpath, _dirnames, filenames in os.walk(base):
                    for name in filenames:
                        try:
                            os.chmod(Path(dirpath) / name, 0o644)
                        except OSError:
                            pass

    def test_check_pre_push_cli_validation_and_exit_codes(self) -> None:
        from ai_guard.core.gitutil import ZERO_SHA, get_head_sha

        with tempfile.TemporaryDirectory() as tmp:
            root = _init_hook_repo(
                Path(tmp),
                blueprint_overrides={"engine": ">=0.1.6,<0.2", "autonomy": {"enabled": False}},
            )
            c1 = get_head_sha(root)
            assert c1 is not None

            # Usage errors: stray args on --working or >2 args on --pre-push
            code, _out, err = _run_in_dir(root, ["check", "--working", "origin"])
            self.assertEqual(code, cli.EXIT_USAGE)
            self.assertIn("--pre-push", err)

            code, _out, err = _run_in_dir(root, ["check", "--pre-push", "a", "b", "c"])
            self.assertEqual(code, cli.EXIT_USAGE)
            self.assertIn("at most 2", err)

            # Disabled autonomy -> exit 0 even for base push
            code, out, err = _run_hook_in_dir(
                root,
                ["check", "--pre-push", "origin", "https://example.com/repo.git"],
                f"refs/heads/main {c1} refs/heads/main {ZERO_SHA}\n".encode("utf-8"),
            )
            self.assertEqual(code, cli.EXIT_OK)
            self.assertEqual(out, "")
            self.assertEqual(err, "")

            # Enabled autonomy -> blocks base/tag/delete, allows ai/*, unlocked emits notice exit 0
            _write_blueprint(
                root,
                {
                    "engine": ">=0.1.6,<0.2",
                    "autonomy": {"enabled": True, "base": "main", "branch_prefix": "ai/"},
                },
            )
            for ref in ("refs/heads/main", "refs/tags/v0.1.0"):
                code, out, _err = _run_hook_in_dir(
                    root,
                    ["check", "--pre-push", "origin", "https://example.com/repo.git"],
                    f"{ref} {c1} {ref} {ZERO_SHA}\n".encode("utf-8"),
                )
                self.assertEqual(code, cli.EXIT_FAIL)
                self.assertIn("fix:", out)

            code, out, _err = _run_hook_in_dir(
                root,
                ["check", "--pre-push", "origin", "https://example.com/repo.git"],
                f"(delete) {ZERO_SHA} refs/heads/ai/t1 {c1}\n".encode("utf-8"),
            )
            self.assertEqual(code, cli.EXIT_FAIL)
            self.assertIn("fix:", out)

            code, out, _err = _run_hook_in_dir(
                root,
                ["check", "--pre-push", "origin", "https://example.com/repo.git"],
                f"refs/heads/ai/t1 {c1} refs/heads/ai/t1 {ZERO_SHA}\n".encode("utf-8"),
            )
            self.assertEqual(code, cli.EXIT_OK, out)

            save_state(root, TaskState(unlocked=True))
            code, out, _err = _run_hook_in_dir(
                root,
                ["check", "--pre-push", "origin", "https://example.com/repo.git"],
                f"refs/heads/main {c1} refs/heads/main {ZERO_SHA}\n".encode("utf-8"),
            )
            self.assertEqual(code, cli.EXIT_OK)
            self.assertIn("notice", out)

    def test_auto_ship_through_cli_with_bare_remote_and_fake_gh(self) -> None:
        import shutil
        from ai_guard.core.fingerprint import compute_tree_fingerprint
        from ai_guard.core.state import load_auto_state, load_state
        from ai_guard.core.verify import CheckRunResult, write_report

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            remote = base / "remote.git"
            subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
            root = base / "repo"
            try:
                _init_hook_repo(
                    root,
                    blueprint_overrides={
                        "engine": ">=0.1.6,<0.2",
                        "stacks": [],
                        "harnesses": [],
                        "autonomy": {
                            "enabled": True,
                            "executor": "anthropic/claude-sonnet-4",
                            "review_gates": ["ci"],
                            "merge": "auto",
                            "notifications": {"pr_comment": True, "issue_on_stuck": False},
                        },
                    },
                )
                subprocess.run(["git", "branch", "-M", "main"], cwd=root, check=True, capture_output=True)
                subprocess.run(
                    ["git", "config", "core.hooksPath", ".githooks"],
                    cwd=root,
                    check=True,
                    capture_output=True,
                )
                subprocess.run(
                    ["git", "remote", "add", "origin", str(remote)],
                    cwd=root,
                    check=True,
                    capture_output=True,
                )
                (root / "docs" / "specs").mkdir(parents=True)
                (root / "docs" / "specs" / "feat.md").write_text(
                    "---\nstatus: APPROVED\ntier: 2\ntouch:\n  - +src/feat.py\n---\n# CLI Ship Spec\n",
                    encoding="utf-8",
                )
                (root / "docs" / "BACKLOG.md").write_text("- [ ] docs/specs/feat.md\n", encoding="utf-8")
                subprocess.run(["git", "add", "-A"], cwd=root, check=True, capture_output=True)
                subprocess.run(["git", "commit", "-m", "backlog"], cwd=root, check=True, capture_output=True)
                subprocess.run(["git", "push", "-u", "origin", "main"], cwd=root, check=True, capture_output=True)

                with (
                    mock.patch(
                        "ai_guard.core.ci_review.check_github_base_protection",
                        return_value=(True, "ok", None),
                    ),
                    mock.patch(
                        "ai_guard.core.ci_review.check_remote_autonomy_pause",
                        return_value=(False, None, None),
                    ),
                ):
                    code, _out, err = _run_in_dir(root, ["auto", "start"])
                    self.assertEqual(code, cli.EXIT_OK, err)
                    code, _out, err = _run_in_dir(root, ["auto", "next"])
                    self.assertEqual(code, cli.EXIT_OK, err)

                wt_root = Path(load_auto_state(root).active_worktree or "").resolve()
                branch = load_state(wt_root).worktree_branch
                assert branch is not None
                (wt_root / "src").mkdir(exist_ok=True)
                (wt_root / "src" / "feat.py").write_text("def cli_ship() -> int:\n    return 1\n", encoding="utf-8")
                fp = compute_tree_fingerprint(wt_root)
                write_report(
                    wt_root,
                    engine_version=__version__,
                    head=fp.head,
                    fingerprint=fp.fingerprint,
                    task=load_state(wt_root).task_id or "t1",
                    tier="2",
                    results=[CheckRunResult(name="noop", argv=("noop",), returncode=0, seconds=0.0, output_tail=())],
                )

                real_run = subprocess.run
                real_which = shutil.which

                def _gh_which(name: str) -> str | None:
                    return "/usr/bin/gh" if name == "gh" else real_which(name)

                def _fake_gh_run(
                    cmd: object, *args: object, **kwargs: object
                ) -> subprocess.CompletedProcess[str]:
                    if isinstance(cmd, (list, tuple)) and cmd and cmd[0] == "/usr/bin/gh":
                        argv = [str(x) for x in cmd]
                        if argv[1:3] == ["pr", "create"]:
                            return subprocess.CompletedProcess(
                                args=argv,
                                returncode=0,
                                stdout="https://github.com/OWNER/REPO/pull/202\n",
                                stderr="",
                            )
                        return subprocess.CompletedProcess(args=argv, returncode=0, stdout="", stderr="")
                    return real_run(cmd, *args, **kwargs)  # type: ignore[arg-type]

                with (
                    mock.patch("shutil.which", side_effect=_gh_which),
                    mock.patch("subprocess.run", side_effect=_fake_gh_run),
                    mock.patch(
                        "ai_guard.core.ci_review.check_github_base_protection",
                        return_value=(True, "ok", None),
                    ),
                ):
                    code, out, _err = _run_in_dir(wt_root, ["auto", "ship"])

                self.assertEqual(code, cli.EXIT_OK, out)
                self.assertIn("https://github.com/OWNER/REPO/pull/202", out)
                final_auto = load_auto_state(root)
                rec = final_auto.tasks["docs/specs/feat.md"]
                self.assertEqual(rec.status, "done")
                self.assertEqual(rec.pr_url, "https://github.com/OWNER/REPO/pull/202")
                msg = subprocess.run(
                    ["git", "log", "-1", "--format=%B", f"refs/heads/{branch}"],
                    cwd=remote,
                    check=True,
                    capture_output=True,
                    text=True,
                ).stdout
                self.assertIn("AI-Reviewer: ci-pending", msg)
                self.assertIn(f"AI-Fingerprint: {fp.fingerprint}", msg)
            finally:
                for dirpath, _dirnames, filenames in os.walk(base):
                    for name in filenames:
                        try:
                            os.chmod(Path(dirpath) / name, 0o644)
                        except OSError:
                            pass

    def test_auto_ci_review_cli_compat_passthrough_and_verdicts(self) -> None:
        from ai_guard.core.fingerprint import compute_range_fingerprint

        with tempfile.TemporaryDirectory() as tmp:
            root = _init_hook_repo(
                Path(tmp),
                blueprint_overrides={"engine": ">=99.0,<100.0"},
            )
            code, _out, err = _run_in_dir(
                root,
                ["auto", "ci-review", "--base", "main", "--head-ref", "ai/t1"],
            )
            self.assertEqual(code, cli.EXIT_CONFIG)
            self.assertIn("engine", err)

            _write_blueprint(
                root,
                {
                    "engine": ">=0.1.6,<0.2",
                    "stacks": [],
                    "harnesses": [],
                    "autonomy": {
                        "enabled": True,
                        "base": "main",
                        "branch_prefix": "ai/",
                        "review_gates": ["ci"],
                        "executor": "anthropic/claude-sonnet-4",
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
            (root / "docs" / "specs").mkdir(parents=True)
            (root / "docs" / "specs" / "feat.md").write_text(
                "---\nstatus: APPROVED\ntier: 2\ntouch:\n  - +src/feat.py\n---\n# Feat\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "add", "-A"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "spec"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "branch", "-M", "main"], cwd=root, check=True, capture_output=True)

            # Human PR pass-through -> exit 0
            code, out, err = _run_in_dir(
                root,
                ["auto", "ci-review", "--base", "main", "--head-ref", "feat/human"],
            )
            self.assertEqual(code, cli.EXIT_OK, err)
            self.assertIn("skipped", out)

            # Autonomous PR -> mocked HTTP verdict pass (exit 0) and fail (exit 1)
            subprocess.run(["git", "checkout", "-b", "ai/t1"], cwd=root, check=True, capture_output=True)
            (root / "src").mkdir(exist_ok=True)
            (root / "src" / "feat.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "-A"], cwd=root, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "wip"], cwd=root, check=True, capture_output=True)
            fp = compute_range_fingerprint(root, "main", "HEAD").fingerprint
            subprocess.run(
                [
                    "git",
                    "commit",
                    "--amend",
                    "-m",
                    (
                        "auto(t1): Feat\n\n"
                        "AI-Task: t1\n"
                        "AI-Spec: docs/specs/feat.md\n"
                        "AI-Executor: anthropic/claude-sonnet-4\n"
                        "AI-Reviewer: ci-pending\n"
                        f"AI-Fingerprint: {fp}"
                    ),
                ],
                cwd=root,
                check=True,
                capture_output=True,
            )

            class _FakeResp:
                def __init__(self, verdict: str) -> None:
                    self._raw = json.dumps(
                        {
                            "choices": [
                                {
                                    "message": {
                                        "content": (
                                            f"---\nverdict: {verdict}\nreviewer: openai/gpt-5\ndiff_sha256: {fp}\n---\n"
                                            "## Findings\nCLI review.\n"
                                        )
                                    }
                                }
                            ]
                        }
                    ).encode("utf-8")

                def read(self) -> bytes:
                    return self._raw

                def __enter__(self) -> _FakeResp:
                    return self

                def __exit__(self, *_exc: object) -> None:
                    return None

            with (
                mock.patch.dict(os.environ, {"AI_REVIEW_API_KEY": "tok"}, clear=False),
                mock.patch("urllib.request.urlopen", return_value=_FakeResp("pass")),
            ):
                code, out, err = _run_in_dir(
                    root,
                    ["auto", "ci-review", "--base", "main", "--head-ref", "ai/t1"],
                )
            self.assertEqual(code, cli.EXIT_OK, err)
            self.assertIn("CI review passed", out)

            with (
                mock.patch.dict(os.environ, {"AI_REVIEW_API_KEY": "tok"}, clear=False),
                mock.patch("urllib.request.urlopen", return_value=_FakeResp("fail")),
            ):
                code, out, err = _run_in_dir(
                    root,
                    ["auto", "ci-review", "--base", "main", "--head-ref", "ai/t1"],
                )
            self.assertEqual(code, cli.EXIT_FAIL)
            self.assertIn("verdict: fail", err)
            self.assertIn("fix:", err)


if __name__ == "__main__":
    unittest.main()
