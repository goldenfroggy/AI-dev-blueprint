"""Unit and integration tests for ai_guard.stacks and ai_guard.core.verify."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ai_guard import __version__
from ai_guard.core.fingerprint import compute_tree_fingerprint
from ai_guard.core.guardrails import Finding
from ai_guard.core.policy import (
    CleanCodeConfig,
    CoverageGateConfig,
    Policy,
    VultureGateConfig,
    load_policy,
)
from ai_guard.core.state import TaskState, save_state
from ai_guard.core.verify import (
    CheckRunResult,
    ToolMissingError,
    format_stack_failure,
    format_verify_result,
    read_report,
    report_path,
    run_stack_checks,
    run_verify,
    write_report,
)
from ai_guard.core.version import satisfies
from ai_guard.stacks import STACK_REGISTRY, get_stack_checks
from ai_guard.stacks.csharp import CHECKS as CSHARP_CHECKS
from ai_guard.stacks.media import CHECKS as MEDIA_CHECKS
from ai_guard.stacks.python import CHECKS as PYTHON_CHECKS
from ai_guard.stacks.typescript import CHECKS as TYPESCRIPT_CHECKS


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
    _run_git(root, "config", "core.hooksPath", ".githooks")


def _write_blueprint(root: Path, stacks: list[str] | None = None) -> Policy:
    data = {
        "schema_version": 1,
        "engine": ">=0.1,<0.2",
        "engine_source": "git+https://github.com/OWNER/ai-dev-blueprint",
        "stacks": ["python"] if stacks is None else stacks,
        "harnesses": ["antigravity", "claude"],
        "protected_files": [".blueprint.json"],
    }
    (root / ".blueprint.json").write_text(json.dumps(data), encoding="utf-8")
    return load_policy(root)


class StackRegistryTests(unittest.TestCase):
    def test_python_stack_order_and_fast_filter(self) -> None:
        self.assertIn("python", STACK_REGISTRY)
        all_checks = get_stack_checks(["python"])
        self.assertEqual(
            [c.name for c in all_checks],
            ["ruff-lint", "ruff-format", "import-linter", "pyright", "pytest"],
        )
        self.assertEqual(list(all_checks), PYTHON_CHECKS)

        fast_checks = get_stack_checks(["python"], fast_only=True)
        self.assertEqual(
            [c.name for c in fast_checks],
            ["ruff-lint", "ruff-format", "import-linter"],
        )
        self.assertEqual(get_stack_checks([]), ())

    def test_typescript_and_multistack_order_and_fast_filter(self) -> None:
        self.assertIn("typescript", STACK_REGISTRY)
        ts_checks = get_stack_checks(["typescript"])
        self.assertEqual(
            [c.name for c in ts_checks],
            ["biome-check", "depcruise", "tsc", "vitest"],
        )
        self.assertEqual(list(ts_checks), TYPESCRIPT_CHECKS)
        self.assertEqual(
            [c.argv for c in ts_checks],
            [
                ["npm", "exec", "--no", "--", "biome", "check", "."],
                [
                    "npm",
                    "exec",
                    "--no",
                    "--",
                    "depcruise",
                    "src",
                    "--config",
                    ".dependency-cruiser.cjs",
                ],
                ["npm", "exec", "--no", "--", "tsc", "--noEmit"],
                ["npm", "exec", "--no", "--", "vitest", "run"],
            ],
        )

        ts_fast = get_stack_checks(["typescript"], fast_only=True)
        self.assertEqual([c.name for c in ts_fast], ["biome-check", "depcruise"])

        multi_checks = get_stack_checks(["python", "typescript"])
        self.assertEqual(
            [c.name for c in multi_checks],
            [
                "ruff-lint",
                "ruff-format",
                "import-linter",
                "pyright",
                "pytest",
                "biome-check",
                "depcruise",
                "tsc",
                "vitest",
            ],
        )
        multi_fast = get_stack_checks(["python", "typescript"], fast_only=True)
        self.assertEqual(
            [c.name for c in multi_fast],
            ["ruff-lint", "ruff-format", "import-linter", "biome-check", "depcruise"],
        )

    def test_media_stack_runtime_filtering_and_fix_hints(self) -> None:
        self.assertIn("media", STACK_REGISTRY)
        self.assertTrue(all(c.runtime for c in MEDIA_CHECKS))
        self.assertEqual([c.name for c in MEDIA_CHECKS], ["media-probe", "media-decode"])
        self.assertEqual(get_stack_checks(["media"]), ())
        self.assertEqual(get_stack_checks(["media"], fast_only=True, include_runtime=True), ())
        self.assertEqual(
            [c.name for c in get_stack_checks(["python", "media"])],
            ["ruff-lint", "ruff-format", "import-linter", "pyright", "pytest"],
        )
        self.assertEqual(
            [c.name for c in get_stack_checks(["python", "media"], include_runtime=True)],
            [
                "ruff-lint",
                "ruff-format",
                "import-linter",
                "pyright",
                "pytest",
                "media-probe",
                "media-decode",
            ],
        )

        for name in ("media-probe", "media-decode"):
            with self.subTest(check=name):
                entry = CheckRunResult(
                    name=name,
                    argv=(name,),
                    returncode=1,
                    seconds=0.1,
                    output_tail=("error detail",),
                )
                formatted = format_stack_failure(entry)
                self.assertIn(f"check failed: {name} (exit 1)", formatted)
                self.assertIn("fix:", formatted)

    def test_csharp_and_multistack_order_and_fast_filter(self) -> None:
        self.assertIn("csharp", STACK_REGISTRY)
        self.assertTrue(satisfies("0.1.5.dev0", ">=0.1.5,<0.2"))
        self.assertTrue(satisfies(__version__, ">=0.1.5,<0.2"))
        self.assertFalse(satisfies("0.1.4", ">=0.1.5,<0.2"))

        cs_checks = get_stack_checks(["csharp"])
        self.assertEqual(
            [c.name for c in cs_checks],
            ["dotnet-format", "dotnet-build", "dotnet-test"],
        )
        self.assertEqual(list(cs_checks), CSHARP_CHECKS)
        self.assertEqual(
            [c.argv for c in cs_checks],
            [
                ["dotnet", "format", "--verify-no-changes", "--no-restore"],
                ["dotnet", "build", "--no-restore", "-warnaserror"],
                ["dotnet", "test", "--no-build"],
            ],
        )

        cs_fast = get_stack_checks(["csharp"], fast_only=True)
        self.assertEqual([c.name for c in cs_fast], ["dotnet-format"])

        multi_checks = get_stack_checks(["python", "typescript", "csharp"])
        self.assertEqual(
            [c.name for c in multi_checks],
            [
                "ruff-lint",
                "ruff-format",
                "import-linter",
                "pyright",
                "pytest",
                "biome-check",
                "depcruise",
                "tsc",
                "vitest",
                "dotnet-format",
                "dotnet-build",
                "dotnet-test",
            ],
        )
        multi_fast = get_stack_checks(["python", "typescript", "csharp"], fast_only=True)
        self.assertEqual(
            [c.name for c in multi_fast],
            [
                "ruff-lint",
                "ruff-format",
                "import-linter",
                "biome-check",
                "depcruise",
                "dotnet-format",
            ],
        )


class StackRunnerTests(unittest.TestCase):
    def test_stops_at_first_failure_and_keeps_last_40_lines(self) -> None:
        calls: list[list[str]] = []
        long_output = "\n".join(f"line-{idx}" for idx in range(1, 61))

        def fake_runner(argv: object, _cwd: Path) -> tuple[int, str]:
            cmd = list(argv)  # type: ignore[arg-type]
            calls.append(cmd)
            if len(calls) == 1:
                return 0, "ok\n"
            return 1, long_output

        res = run_stack_checks(Path("."), ["python"], runner=fake_runner)
        self.assertFalse(res.passed)
        self.assertEqual(len(calls), 2)
        self.assertIsNotNone(res.failed)
        assert res.failed is not None
        self.assertEqual(res.failed.name, "ruff-format")
        self.assertEqual(len(res.failed.output_tail), 40)
        self.assertEqual(res.failed.output_tail[0], "line-21")
        self.assertEqual(res.failed.output_tail[-1], "line-60")

    def test_missing_uv_raises_tool_missing_error(self) -> None:
        with mock.patch("subprocess.run", side_effect=FileNotFoundError("uv")):
            with self.assertRaises(ToolMissingError) as ctx:
                run_stack_checks(Path("."), ["python"])
        self.assertIn("uv", str(ctx.exception))

    def test_default_runner_resolves_npm_via_which_without_shell(self) -> None:
        resolved_npm = r"C:\Program Files\nodejs\npm.cmd"
        completed = mock.Mock(returncode=0, stdout="ok\n")
        with (
            mock.patch("shutil.which", return_value=resolved_npm) as which_mock,
            mock.patch("subprocess.run", return_value=completed) as run_mock,
        ):
            res = run_stack_checks(Path("."), ["typescript"], fast_only=True)

        self.assertTrue(res.passed)
        which_mock.assert_called_with("npm")
        self.assertEqual(run_mock.call_count, 2)
        first_call_args, first_call_kwargs = run_mock.call_args_list[0]
        self.assertEqual(
            first_call_args[0],
            [resolved_npm, "exec", "--no", "--", "biome", "check", "."],
        )
        self.assertNotIn("shell", first_call_kwargs)

    def test_missing_npm_raises_tool_missing_error(self) -> None:
        with (
            mock.patch("shutil.which", return_value=None),
            mock.patch("subprocess.run") as run_mock,
        ):
            with self.assertRaises(ToolMissingError) as ctx:
                run_stack_checks(Path("."), ["typescript"])
        self.assertIn("npm", str(ctx.exception))
        self.assertIn("Node.js 20+ LTS", str(ctx.exception))
        run_mock.assert_not_called()

        with (
            mock.patch("shutil.which", return_value="/usr/bin/npm"),
            mock.patch("subprocess.run", side_effect=FileNotFoundError("npm")),
        ):
            with self.assertRaises(ToolMissingError) as ctx_fnf:
                run_stack_checks(Path("."), ["typescript"])
        self.assertIn("npm", str(ctx_fnf.exception))
        self.assertIn("Node.js 20+ LTS", str(ctx_fnf.exception))

    def test_typescript_stack_failure_fix_hints(self) -> None:
        for name in ("biome-check", "depcruise", "tsc", "vitest"):
            with self.subTest(check=name):
                entry = CheckRunResult(
                    name=name,
                    argv=("npm", "exec", "--no", "--", name),
                    returncode=1,
                    seconds=0.1,
                    output_tail=("error detail",),
                )
                formatted = format_stack_failure(entry)
                self.assertIn(f"check failed: {name} (exit 1)", formatted)
                self.assertIn("fix:", formatted)

    def test_default_runner_resolves_dotnet_via_which_without_shell(self) -> None:
        resolved_dotnet = r"C:\Program Files\dotnet\dotnet.exe"
        completed = mock.Mock(returncode=0, stdout="ok\n")
        with (
            mock.patch("shutil.which", return_value=resolved_dotnet) as which_mock,
            mock.patch("subprocess.run", return_value=completed) as run_mock,
        ):
            res = run_stack_checks(Path("."), ["csharp"], fast_only=True)

        self.assertTrue(res.passed)
        which_mock.assert_called_with("dotnet")
        self.assertEqual(run_mock.call_count, 1)
        first_call_args, first_call_kwargs = run_mock.call_args_list[0]
        self.assertEqual(
            first_call_args[0],
            [resolved_dotnet, "format", "--verify-no-changes", "--no-restore"],
        )
        self.assertNotIn("shell", first_call_kwargs)

    def test_missing_dotnet_raises_tool_missing_error(self) -> None:
        with (
            mock.patch("shutil.which", return_value=None),
            mock.patch("subprocess.run") as run_mock,
        ):
            with self.assertRaises(ToolMissingError) as ctx:
                run_stack_checks(Path("."), ["csharp"])
        self.assertIn("dotnet", str(ctx.exception))
        self.assertIn(".NET 10 SDK", str(ctx.exception))
        run_mock.assert_not_called()

        with (
            mock.patch("shutil.which", return_value="/usr/bin/dotnet"),
            mock.patch("subprocess.run", side_effect=FileNotFoundError("dotnet")),
        ):
            with self.assertRaises(ToolMissingError) as ctx_fnf:
                run_stack_checks(Path("."), ["csharp"])
        self.assertIn("dotnet", str(ctx_fnf.exception))
        self.assertIn(".NET 10 SDK", str(ctx_fnf.exception))

    def test_csharp_stack_failure_fix_hints(self) -> None:
        for name in ("dotnet-restore", "dotnet-format", "dotnet-build", "dotnet-test"):
            with self.subTest(check=name):
                entry = CheckRunResult(
                    name=name,
                    argv=("dotnet", name),
                    returncode=1,
                    seconds=0.1,
                    output_tail=("error detail",),
                )
                formatted = format_stack_failure(entry)
                self.assertIn(f"check failed: {name} (exit 1)", formatted)
                self.assertIn("fix:", formatted)

    def _make_csharp_repo(
        self,
        root: Path,
        *,
        restored: bool,
        lockfile: bool = False,
    ) -> None:
        proj_dir = root / "src" / "Demo.Core"
        proj_dir.mkdir(parents=True)
        (proj_dir / "Demo.Core.csproj").write_text("<Project />", encoding="utf-8")
        if restored:
            obj_dir = proj_dir / "obj"
            obj_dir.mkdir()
            (obj_dir / "project.assets.json").write_text("{}", encoding="utf-8")
        if lockfile:
            (proj_dir / "packages.lock.json").write_text("{}", encoding="utf-8")

    def test_csharp_lazy_restore_with_lockfile_runs_once(self) -> None:
        for fast_only, expected_checks in (
            (True, ["dotnet-format"]),
            (False, ["dotnet-format", "dotnet-build", "dotnet-test"]),
        ):
            with self.subTest(fast_only=fast_only):
                with tempfile.TemporaryDirectory() as tmp:
                    root = Path(tmp)
                    self._make_csharp_repo(root, restored=False, lockfile=True)
                    calls: list[list[str]] = []

                    def fake_runner(argv: object, _cwd: Path) -> tuple[int, str]:
                        calls.append(list(argv))  # type: ignore[arg-type]
                        return 0, "ok\n"

                    res = run_stack_checks(
                        root,
                        ["csharp"],
                        fast_only=fast_only,
                        runner=fake_runner,
                    )
                    self.assertTrue(res.passed)
                    self.assertEqual([r.name for r in res.results], expected_checks)
                    self.assertEqual(
                        calls[0],
                        ["dotnet", "restore", "--locked-mode"],
                    )
                    self.assertEqual(len(calls), 1 + len(expected_checks))

    def test_csharp_lazy_restore_without_lockfile(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._make_csharp_repo(root, restored=False, lockfile=False)
            calls: list[list[str]] = []

            def fake_runner(argv: object, _cwd: Path) -> tuple[int, str]:
                calls.append(list(argv))  # type: ignore[arg-type]
                return 0, "ok\n"

            res = run_stack_checks(root, ["csharp"], fast_only=True, runner=fake_runner)
            self.assertTrue(res.passed)
            self.assertEqual([r.name for r in res.results], ["dotnet-format"])
            self.assertEqual(
                calls,
                [
                    ["dotnet", "restore"],
                    ["dotnet", "format", "--verify-no-changes", "--no-restore"],
                ],
            )

    def test_csharp_lazy_restore_skipped_when_assets_exist(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._make_csharp_repo(root, restored=True, lockfile=True)
            calls: list[list[str]] = []

            def fake_runner(argv: object, _cwd: Path) -> tuple[int, str]:
                calls.append(list(argv))  # type: ignore[arg-type]
                return 0, "ok\n"

            res = run_stack_checks(root, ["csharp"], runner=fake_runner)
            self.assertTrue(res.passed)
            self.assertEqual(
                [r.name for r in res.results],
                ["dotnet-format", "dotnet-build", "dotnet-test"],
            )
            self.assertTrue(all(cmd[1] != "restore" for cmd in calls))

    def test_csharp_lazy_restore_failure_stops_pipeline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._make_csharp_repo(root, restored=False, lockfile=True)
            calls: list[list[str]] = []

            def fake_runner(argv: object, _cwd: Path) -> tuple[int, str]:
                calls.append(list(argv))  # type: ignore[arg-type]
                return 1, "NU1004: lock file mismatch\n"

            res = run_stack_checks(root, ["csharp"], runner=fake_runner)
            self.assertFalse(res.passed)
            self.assertEqual(calls, [["dotnet", "restore", "--locked-mode"]])
            self.assertIsNotNone(res.failed)
            assert res.failed is not None
            self.assertEqual(res.failed.name, "dotnet-restore")
            formatted = format_stack_failure(res.failed)
            self.assertIn("check failed: dotnet-restore (exit 1)", formatted)
            self.assertIn("fix:", formatted)

    def test_csharp_lazy_restore_not_called_when_earlier_stack_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._make_csharp_repo(root, restored=False, lockfile=True)
            calls: list[list[str]] = []

            def fake_runner(argv: object, _cwd: Path) -> tuple[int, str]:
                calls.append(list(argv))  # type: ignore[arg-type]
                return 1, "ruff failed\n"

            res = run_stack_checks(root, ["python", "csharp"], runner=fake_runner)
            self.assertFalse(res.passed)
            self.assertIsNotNone(res.failed)
            assert res.failed is not None
            self.assertEqual(res.failed.name, "ruff-lint")
            self.assertEqual(len(calls), 1)
            self.assertNotEqual(calls[0][0], "dotnet")

    def test_clean_code_stack_checks_coverage_env_isolation_and_hints(self) -> None:
        cc = CleanCodeConfig(
            coverage=CoverageGateConfig(enabled=True, min_percent=85, source=("src",)),
            vulture=VultureGateConfig(enabled=True, paths=("src",), min_confidence=80),
        )
        completed = mock.Mock(returncode=0, stdout="ok\n")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with (
                mock.patch("shutil.which", return_value="/usr/bin/uv"),
                mock.patch("subprocess.run", return_value=completed) as run_mock,
            ):
                res = run_stack_checks(root, ["python"], clean_code_config=cc)

            self.assertTrue(res.passed)
            self.assertEqual(
                [r.name for r in res.results],
                ["ruff-lint", "ruff-format", "import-linter", "pyright", "pytest-cov", "vulture"],
            )
            self.assertTrue((root / ".verify").is_dir())
            cov_call = run_mock.call_args_list[4]
            self.assertEqual(
                cov_call.kwargs["env"]["COVERAGE_FILE"],
                str((root / ".verify" / ".coverage").resolve()),
            )
            self.assertIsNone(run_mock.call_args_list[0].kwargs["env"])

        missing_cov = format_stack_failure(
            CheckRunResult(
                name="pytest-cov",
                argv=("uv", "run", "pytest"),
                returncode=4,
                seconds=0.1,
                output_tail=("ERROR: unrecognized arguments: --cov=src",),
            )
        )
        self.assertIn("Install pytest-cov:", missing_cov)

        missing_vul = format_stack_failure(
            CheckRunResult(
                name="vulture",
                argv=("uv", "run", "vulture", "src"),
                returncode=2,
                seconds=0.1,
                output_tail=("error: Failed to spawn: `vulture`",),
            )
        )
        self.assertIn("Install vulture:", missing_vul)


class ReportTests(unittest.TestCase):
    def test_report_write_and_read_roundtrip_and_empty_stacks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root)
            policy = _write_blueprint(root, stacks=[])
            (root / "src").mkdir()
            (root / "src" / "ok.py").write_text("x = 1\n", encoding="utf-8")
            _run_git(root, "add", "-A")
            _run_git(root, "commit", "-m", "initial")

            res = run_verify(root, policy, engine_version="0.1.0")
            self.assertTrue(res.passed)
            self.assertTrue(res.report_written)

            report = read_report(root)
            fp = compute_tree_fingerprint(root)
            self.assertEqual(report.engine, "0.1.0")
            self.assertEqual(report.head, fp.head)
            self.assertEqual(report.fingerprint, fp.fingerprint)
            self.assertEqual(report.task, "none")
            self.assertEqual(report.tier, "none")
            self.assertEqual(report.gates, ("guardrails",))
            self.assertEqual(report.checks, ())

            raw = report_path(root).read_text(encoding="utf-8")
            self.assertIn("\nchecks:\n---\n", raw)
            self.assertIn("| guardrails | pass |", raw)

    def test_write_report_includes_check_timings_table(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            stack_res = run_stack_checks(
                root,
                ["python"],
                fast_only=True,
                runner=lambda _argv, _cwd: (0, "ok"),
            )
            path = write_report(
                root,
                engine_version="0.1.0",
                head="a" * 40,
                fingerprint="b" * 64,
                task="20261129-01-demo",
                tier="2",
                results=stack_res.results,
                created="2026-11-29T18:00:00+07:00",
            )
            parsed = read_report(root)
            self.assertEqual(parsed.gates, ())
            self.assertEqual(parsed.checks, ("ruff-lint", "ruff-format", "import-linter"))
            text = path.read_text(encoding="utf-8")
            self.assertIn("| ruff-lint |", text)
            self.assertIn("| import-linter |", text)

    def test_run_verify_records_task_gates_in_report_for_tier1_and_tier2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root)
            policy = _write_blueprint(root, stacks=[])
            (root / "src").mkdir()
            (root / "src" / "ok.py").write_text("x = 1\n", encoding="utf-8")
            _run_git(root, "add", "-A")
            _run_git(root, "commit", "-m", "initial")

            # Tier 2 execute records guardrails + spec-gate
            save_state(root, TaskState(phase="execute", task_id="t2", tier=2))
            res_t2 = run_verify(
                root,
                policy,
                engine_version="0.1.2",
                task_gate=lambda _r, _p, _s: (),
            )
            self.assertTrue(res_t2.passed)
            rep_t2 = read_report(root)
            self.assertEqual(rep_t2.gates, ("guardrails", "spec-gate"))
            raw_t2 = report_path(root).read_text(encoding="utf-8")
            self.assertIn("| guardrails | pass |", raw_t2)
            self.assertIn("| spec-gate | pass |", raw_t2)

            # Tier 1 execute records guardrails + tier1-budget
            save_state(root, TaskState(phase="execute", task_id="t1", tier=1))
            res_t1 = run_verify(
                root,
                policy,
                engine_version="0.1.2",
                task_gate=lambda _r, _p, _s: (),
            )
            self.assertTrue(res_t1.passed)
            rep_t1 = read_report(root)
            self.assertEqual(rep_t1.gates, ("guardrails", "tier1-budget"))
            raw_t1 = report_path(root).read_text(encoding="utf-8")
            self.assertIn("| tier1-budget | pass |", raw_t1)

            # Legacy REPORT.md without gates key parses with gates=()
            legacy = (
                "---\n"
                "engine: 0.1.1\n"
                "created: 2026-12-01T10:00:00+07:00\n"
                f"head: {rep_t1.head}\n"
                f"fingerprint: {rep_t1.fingerprint}\n"
                "task: none\n"
                "tier: none\n"
                "checks:\n"
                "---\n"
                "# Verify report\n"
            )
            report_path(root).write_text(legacy, encoding="utf-8")
            self.assertEqual(read_report(root).gates, ())


class VerifyPipelineTests(unittest.TestCase):
    def test_verify_fast_and_no_report_options(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root)
            policy = _write_blueprint(root, stacks=["python"])
            _run_git(root, "add", "-A")
            _run_git(root, "commit", "-m", "initial")

            ran: list[list[str]] = []

            def fake_runner(argv: object, _cwd: Path) -> tuple[int, str]:
                ran.append(list(argv))  # type: ignore[arg-type]
                return 0, "ok"

            no_rep = run_verify(
                root,
                policy,
                fast=True,
                no_report=True,
                runner=fake_runner,
            )
            self.assertTrue(no_rep.passed)
            self.assertFalse(no_rep.report_written)
            self.assertFalse(report_path(root).exists())
            self.assertEqual(len(ran), 3)

            with_rep = run_verify(
                root,
                policy,
                fast=False,
                no_report=False,
                engine_version="0.1.0",
                runner=fake_runner,
            )
            self.assertTrue(with_rep.passed)
            self.assertTrue(with_rep.report_written)
            self.assertTrue(report_path(root).is_file())
            self.assertEqual(len(ran), 8)
            self.assertEqual(len(read_report(root).checks), 5)

    def test_verify_runtime_without_media_stack_runs_static_checks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root)
            policy = _write_blueprint(root, stacks=["python"])
            _run_git(root, "add", "-A")
            _run_git(root, "commit", "-m", "initial")

            ran: list[list[str]] = []

            def fake_runner(argv: object, _cwd: Path) -> tuple[int, str]:
                ran.append(list(argv))  # type: ignore[arg-type]
                return 0, "ok"

            res = run_verify(root, policy, runtime=True, runner=fake_runner)
            self.assertTrue(res.passed)
            self.assertEqual(len(ran), 5)
            self.assertEqual(
                read_report(root).checks,
                ("ruff-lint", "ruff-format", "import-linter", "pyright", "pytest"),
            )

    def test_failures_delete_stale_report(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root)
            policy = _write_blueprint(root, stacks=["python"])
            (root / "src").mkdir()
            (root / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
            _run_git(root, "add", "-A")
            _run_git(root, "commit", "-m", "initial")

            # Seed REPORT.md first.
            ok_res = run_verify(
                root, policy, engine_version="0.1.0", runner=lambda _a, _c: (0, "ok")
            )
            self.assertTrue(ok_res.passed)
            self.assertTrue(report_path(root).is_file())

            # 1) Stack check failure deletes REPORT.md.
            def fail_pyright(argv: object, _cwd: Path) -> tuple[int, str]:
                if "pyright" in list(argv):  # type: ignore[arg-type]
                    return 1, "error: type mismatch\n"
                return 0, "ok"

            fail_res = run_verify(root, policy, runner=fail_pyright)
            self.assertFalse(fail_res.passed)
            self.assertFalse(fail_res.report_written)
            self.assertFalse(report_path(root).exists())
            formatted = format_verify_result(fail_res)
            self.assertIn("pyright", formatted)
            self.assertIn("error: type mismatch", formatted)
            self.assertIn("fix:", formatted)

            # Re-seed REPORT.md.
            run_verify(root, policy, runner=lambda _a, _c: (0, "ok"))
            self.assertTrue(report_path(root).is_file())

            # 2) Task gate failure deletes REPORT.md before stack checks run.
            save_state(root, TaskState(phase="execute", task_id="t1", tier=2))
            gate_called: list[str] = []

            def failing_gate(_r: Path, _p: Policy, state: TaskState) -> list[Finding]:
                gate_called.append(state.phase)
                return [Finding(rule="spec-gate", message="out-of-scope: x.py", path="x.py")]

            runner_called = False

            def spy_runner(_a: object, _c: Path) -> tuple[int, str]:
                nonlocal runner_called
                runner_called = True
                return 0, ""

            gate_res = run_verify(
                root, policy, task_gate=failing_gate, runner=spy_runner
            )
            self.assertFalse(gate_res.passed)
            self.assertEqual(gate_called, ["execute"])
            self.assertFalse(runner_called)
            self.assertFalse(report_path(root).exists())

            # 3) Guardrail failure deletes REPORT.md.
            save_state(root, TaskState())
            run_verify(root, policy, runner=lambda _a, _c: (0, "ok"))
            self.assertTrue(report_path(root).is_file())
            (root / "src" / "app.py").write_text("x = 1  # noqa\n", encoding="utf-8")
            guard_res = run_verify(root, policy, runner=lambda _a, _c: (0, "ok"))
            self.assertFalse(guard_res.passed)
            self.assertFalse(report_path(root).exists())


if __name__ == "__main__":
    unittest.main()
