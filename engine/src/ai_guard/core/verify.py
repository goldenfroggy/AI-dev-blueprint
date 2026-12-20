"""Stack check execution, REPORT.md attestation, verify, and staged pipelines."""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from ai_guard import __version__
from ai_guard.core.fingerprint import compute_tree_fingerprint
from ai_guard.core.frontmatter import FrontmatterError, dump_frontmatter, parse_frontmatter
from ai_guard.core.gitutil import list_unstaged_changed_paths, list_untracked_files
from ai_guard.core.globs import match_glob
from ai_guard.core.guardrails import (
    Finding,
    check_repo,
    format_findings,
    has_blocking_findings,
)
from ai_guard.core.policy import CleanCodeConfig, MediaConfig, Policy
from ai_guard.core.review import check_review_gate
from ai_guard.core.spec_gate import run_task_gate
from ai_guard.core.state import TaskState, load_state
from ai_guard.stacks import Check, get_stack_checks
from ai_guard.stacks.csharp import csharp_restore_argv_if_needed
from ai_guard.stacks.media import MediaFileEvidence, run_media_decode, run_media_probe

REPORT_REL_PATH = Path(".verify") / "REPORT.md"
_OUTPUT_TAIL_LINES = 40
_STACK_FIX_HINTS: dict[str, str] = {
    "ruff-lint": "Fix the lint violations reported above (or run 'uv run ruff check --fix .').",
    "ruff-format": "Run 'uv run ruff format .' to format the modified files.",
    "import-linter": "Fix the layer import violation so modules respect the contracts in .importlinter.",
    "pyright": "Fix the type errors at the reported file and line numbers.",
    "pytest": "Fix the failing implementation or test assertions so 'uv run pytest -q' passes.",
    "pytest-cov": (
        "Fix failing tests or add tests for uncovered lines to meet clean_code.coverage.min_percent "
        "(if '--cov' is unrecognized, add 'pytest-cov' to [dependency-groups] dev and run 'uv sync')."
    ),
    "vulture": (
        "Remove the dead code reported above, or ask a human to unlock and add legitimate dynamic "
        "entrypoints to clean_code.vulture.whitelist (if 'vulture' is missing, add 'vulture' to "
        "[dependency-groups] dev and run 'uv sync')."
    ),
    "biome-check": (
        "Fix the lint/formatting violations reported above (or run 'npm exec --no -- biome check --write .'); "
        "if dependencies are missing, run 'npm install'."
    ),
    "depcruise": "Fix the layer or circular dependency violation so imports respect .dependency-cruiser.cjs.",
    "tsc": "Fix the TypeScript compiler errors at the reported file and line numbers (or run 'npm exec --no -- tsc --noEmit').",
    "vitest": "Fix the failing implementation or test assertions so 'npm exec --no -- vitest run' passes.",
    "dotnet-restore": "Fix the NuGet restore errors reported above (or run 'dotnet restore'; if packages.lock.json drifted, run 'dotnet restore --force-evaluate').",
    "dotnet-format": "Fix formatting or analyzer style violations (or run 'dotnet format'); if restore assets are missing, run 'dotnet restore'.",
    "dotnet-build": "Fix the C# compiler or analyzer errors reported above (or run 'dotnet build --no-restore -warnaserror'); if restore assets are missing, run 'dotnet restore'.",
    "dotnet-test": "Fix the failing implementation or test assertions so 'dotnet test --no-build' passes.",
    "media-probe": "Render valid media output into .verify/media/ (or check media constraints in .blueprint.json) and re-run 'ai-guard verify --runtime'.",
    "media-decode": "Fix the corrupt stream or encoding pipeline reported by ffmpeg above and re-run 'ai-guard verify --runtime'.",
}

_PYTEST_COV_MISSING_HINT = (
    "Install pytest-cov: run 'ai-guard unlock', add 'pytest-cov' to "
    "[dependency-groups] dev in pyproject.toml, run 'uv sync', commit, and run 'ai-guard lock'."
)
_VULTURE_MISSING_HINT = (
    "Install vulture: run 'ai-guard unlock', add 'vulture' to "
    "[dependency-groups] dev in pyproject.toml, run 'uv sync', commit, and run 'ai-guard lock'."
)

CommandRunner = Callable[[Sequence[str], Path], tuple[int, str]]
TaskGateFn = Callable[[Path, Policy, TaskState], Sequence[Finding]]
AdapterDriftFn = Callable[[Path, Policy], Sequence[Finding]]


class ToolMissingError(RuntimeError):
    """Raised when a required verification tool (e.g. uv) is not installed."""


@dataclass(frozen=True, slots=True)
class GateRunResult:
    """Execution outcome for a passed engine gate recorded in REPORT.md."""

    name: str
    seconds: float


@dataclass(frozen=True, slots=True)
class CheckRunResult:
    """Execution outcome for a single stack check."""

    name: str
    argv: tuple[str, ...]
    returncode: int
    seconds: float
    output_tail: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class StackRunResult:
    """Aggregated outcome for sequential stack checks."""

    passed: bool
    results: tuple[CheckRunResult, ...]
    failed: CheckRunResult | None = None
    media_evidence: tuple[MediaFileEvidence, ...] = ()


@dataclass(frozen=True, slots=True)
class ReportData:
    """Parsed front-matter fields from .verify/REPORT.md."""

    engine: str
    created: str
    head: str
    fingerprint: str
    task: str
    tier: str
    checks: tuple[str, ...]
    gates: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class VerifyResult:
    """Combined outcome of the ai-guard verify pipeline."""

    passed: bool
    guardrail_findings: tuple[Finding, ...]
    task_findings: tuple[Finding, ...]
    stack_result: StackRunResult | None
    report_written: bool
    report_path: Path | None
    fingerprint: str | None


@dataclass(frozen=True, slots=True)
class StagedPipelineResult:
    """Combined outcome of the ai-guard check --staged pipeline."""

    passed: bool
    findings: tuple[Finding, ...]
    stack_result: StackRunResult | None


def _tool_missing_error(tool: str) -> ToolMissingError:
    if tool == "uv":
        return ToolMissingError(
            "uv not found on PATH; install uv (https://docs.astral.sh/uv/) to run stack checks"
        )
    if tool == "npm":
        return ToolMissingError(
            "npm not found on PATH; install Node.js 20+ LTS (https://nodejs.org/) to run TypeScript stack checks"
        )
    if tool == "dotnet":
        return ToolMissingError(
            "dotnet not found on PATH; install .NET 10 SDK (https://dotnet.microsoft.com/download/dotnet/10.0) to run C# stack checks"
        )
    if tool == "ffprobe":
        return ToolMissingError(
            "ffprobe not found on PATH; install FFmpeg (https://ffmpeg.org/download.html) to run media runtime checks"
        )
    if tool == "ffmpeg":
        return ToolMissingError(
            "ffmpeg not found on PATH; install FFmpeg (https://ffmpeg.org/download.html) to run media runtime checks"
        )
    return ToolMissingError(f"Required tool {tool!r} not found on PATH")


def _run_subprocess(
    argv: Sequence[str],
    cwd: Path,
    *,
    extra_env: Mapping[str, str] | None = None,
) -> tuple[int, str]:
    cmd = list(argv)
    tool = cmd[0] if cmd else "<command>"
    if cmd:
        resolved = shutil.which(tool)
        if resolved is None:
            raise _tool_missing_error(tool)
        cmd[0] = resolved
    env = {**os.environ, **extra_env} if extra_env else None
    try:
        proc = subprocess.run(
            cmd,
            cwd=cwd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except FileNotFoundError as exc:
        raise _tool_missing_error(tool) from exc
    except OSError as exc:
        raise ToolMissingError(f"Failed to execute {tool!r}: {exc}") from exc
    return proc.returncode, proc.stdout


def _default_runner(argv: Sequence[str], cwd: Path) -> tuple[int, str]:
    return _run_subprocess(argv, cwd)


def _tail_lines(output: str, limit: int = _OUTPUT_TAIL_LINES) -> tuple[str, ...]:
    lines = output.splitlines()
    if len(lines) <= limit:
        return tuple(lines)
    return tuple(lines[-limit:])


def run_stack_checks(
    repo_root: Path,
    stacks: Sequence[str],
    *,
    fast_only: bool = False,
    include_runtime: bool = False,
    media_config: MediaConfig | None = None,
    clean_code_config: CleanCodeConfig | None = None,
    runner: CommandRunner | None = None,
) -> StackRunResult:
    """Run stack checks sequentially, stopping at the first failure."""
    checks: tuple[Check, ...] = get_stack_checks(
        stacks,
        fast_only=fast_only,
        include_runtime=include_runtime,
        clean_code=clean_code_config,
    )
    exec_fn = _default_runner if runner is None else runner
    active_media_config = MediaConfig() if media_config is None else media_config
    results: list[CheckRunResult] = []
    media_evidence: tuple[MediaFileEvidence, ...] = ()
    csharp_restore_checked = False

    for check in checks:
        if not csharp_restore_checked and check.name.startswith("dotnet-"):
            csharp_restore_checked = True
            restore_argv = csharp_restore_argv_if_needed(repo_root)
            if restore_argv is not None:
                restore_start = time.monotonic()
                restore_rc, restore_output = exec_fn(restore_argv, repo_root)
                restore_elapsed = time.monotonic() - restore_start
                if restore_rc != 0:
                    restore_entry = CheckRunResult(
                        name="dotnet-restore",
                        argv=tuple(restore_argv),
                        returncode=restore_rc,
                        seconds=restore_elapsed,
                        output_tail=_tail_lines(restore_output),
                    )
                    results.append(restore_entry)
                    return StackRunResult(
                        passed=False,
                        results=tuple(results),
                        failed=restore_entry,
                    )

        start = time.monotonic()
        if check.name == "media-probe":
            returncode, output, media_evidence = run_media_probe(
                repo_root,
                active_media_config,
                exec_fn,
            )
        elif check.name == "media-decode":
            returncode, output, media_evidence = run_media_decode(
                repo_root,
                active_media_config,
                exec_fn,
                probed=media_evidence,
            )
        elif check.name == "pytest-cov" and runner is None:
            (repo_root / ".verify").mkdir(parents=True, exist_ok=True)
            cov_file = str((repo_root / ".verify" / ".coverage").resolve())
            returncode, output = _run_subprocess(
                check.argv,
                repo_root,
                extra_env={"COVERAGE_FILE": cov_file},
            )
        else:
            returncode, output = exec_fn(check.argv, repo_root)
        elapsed = time.monotonic() - start
        entry = CheckRunResult(
            name=check.name,
            argv=tuple(check.argv),
            returncode=returncode,
            seconds=elapsed,
            output_tail=_tail_lines(output),
        )
        results.append(entry)
        if returncode != 0:
            return StackRunResult(
                passed=False,
                results=tuple(results),
                failed=entry,
            )

    return StackRunResult(
        passed=True,
        results=tuple(results),
        failed=None,
        media_evidence=media_evidence,
    )


def report_path(repo_root: Path) -> Path:
    """Return the path to .verify/REPORT.md inside repo_root."""
    return repo_root / REPORT_REL_PATH


def delete_report(repo_root: Path) -> bool:
    """Delete .verify/REPORT.md if it exists; return True if removed."""
    target = report_path(repo_root)
    if target.is_file():
        target.unlink()
        return True
    return False


def _escape_table_cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def write_report(
    repo_root: Path,
    *,
    engine_version: str,
    head: str,
    fingerprint: str,
    task: str,
    tier: str,
    results: Sequence[CheckRunResult],
    gates: Sequence[GateRunResult] = (),
    media_evidence: Sequence[MediaFileEvidence] = (),
    created: str | None = None,
) -> Path:
    """Write .verify/REPORT.md with front-matter and timing summary."""
    timestamp = (
        created
        if created is not None
        else datetime.now().astimezone().isoformat(timespec="seconds")
    )
    target = report_path(repo_root)
    target.parent.mkdir(parents=True, exist_ok=True)

    header = dump_frontmatter(
        {
            "engine": engine_version,
            "created": timestamp,
            "head": head,
            "fingerprint": fingerprint,
            "task": task,
            "tier": tier,
            "gates": [item.name for item in gates],
            "checks": [item.name for item in results],
        }
    )

    body_lines = [
        "# Verify report",
        "",
        "All checks passed.",
        "",
    ]
    if gates:
        body_lines.extend(
            [
                "| gate | status | seconds |",
                "| :--- | :--- | ---: |",
            ]
        )
        for gate in gates:
            body_lines.append(f"| {gate.name} | pass | {gate.seconds:.1f} |")
        body_lines.append("")

    body_lines.extend(
        [
            "| check | seconds |",
            "| :--- | ---: |",
        ]
    )
    for item in results:
        body_lines.append(f"| {item.name} | {item.seconds:.1f} |")
    if media_evidence:
        body_lines.extend(
            [
                "",
                "## Media evidence",
                "",
                "| file | duration_s | video | audio | decode |",
                "| :--- | ---: | :--- | :--- | :--- |",
            ]
        )
        for ev in media_evidence:
            body_lines.append(
                f"| {_escape_table_cell(ev.path)} | {ev.duration_s:.2f} | "
                f"{_escape_table_cell(ev.video)} | {_escape_table_cell(ev.audio)} | "
                f"{_escape_table_cell(ev.decode)} |"
            )
    body = "\n".join(body_lines) + "\n"

    with target.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(header + body)
    return target


def read_report(repo_root: Path) -> ReportData:
    """Read and validate .verify/REPORT.md front-matter."""
    target = report_path(repo_root)
    try:
        raw = target.read_text(encoding="utf-8")
    except OSError as exc:
        raise FrontmatterError(f"Unable to read {target}: {exc}") from exc

    data, _body = parse_frontmatter(raw)
    required_str = ("engine", "created", "head", "fingerprint", "task", "tier")
    for key in required_str:
        val = data.get(key)
        if not isinstance(val, str) or not val:
            raise FrontmatterError(f"{target}: missing or invalid string key {key!r}")

    gates_val = data.get("gates")
    if gates_val is not None and not isinstance(gates_val, list):
        raise FrontmatterError(f"{target}: invalid list key 'gates'")

    checks_val = data.get("checks")
    if not isinstance(checks_val, list):
        raise FrontmatterError(f"{target}: missing or invalid list key 'checks'")

    return ReportData(
        engine=str(data["engine"]),
        created=str(data["created"]),
        head=str(data["head"]),
        fingerprint=str(data["fingerprint"]),
        task=str(data["task"]),
        tier=str(data["tier"]),
        checks=tuple(checks_val),
        gates=tuple(gates_val) if gates_val is not None else (),
    )


def run_verify(
    repo_root: Path,
    policy: Policy,
    *,
    fast: bool = False,
    runtime: bool = False,
    no_report: bool = False,
    engine_version: str = __version__,
    task_gate: TaskGateFn | None = None,
    runner: CommandRunner | None = None,
) -> VerifyResult:
    """Run guardrails, optional task gates, stack checks, and write REPORT.md."""
    guardrail_start = time.monotonic()
    guardrail_findings = check_repo(repo_root, policy, mode="working")
    guardrail_elapsed = time.monotonic() - guardrail_start
    if has_blocking_findings(guardrail_findings):
        delete_report(repo_root)
        return VerifyResult(
            passed=False,
            guardrail_findings=guardrail_findings,
            task_findings=(),
            stack_result=None,
            report_written=False,
            report_path=None,
            fingerprint=None,
        )

    passed_gates: list[GateRunResult] = [
        GateRunResult(name="guardrails", seconds=guardrail_elapsed),
    ]

    state = load_state(repo_root)
    task_findings: tuple[Finding, ...] = ()
    active_task_gate = run_task_gate if task_gate is None else task_gate
    if state.phase != "idle":
        gate_start = time.monotonic()
        task_findings = tuple(active_task_gate(repo_root, policy, state))
        gate_elapsed = time.monotonic() - gate_start
        if has_blocking_findings(task_findings):
            delete_report(repo_root)
            return VerifyResult(
                passed=False,
                guardrail_findings=guardrail_findings,
                task_findings=task_findings,
                stack_result=None,
                report_written=False,
                report_path=None,
                fingerprint=None,
            )
        if state.tier == 2:
            gate_name = "spec-gate"
        elif state.tier == 1:
            gate_name = "tier1-budget"
        else:
            gate_name = "task-gate"
        passed_gates.append(GateRunResult(name=gate_name, seconds=gate_elapsed))

    try:
        stack_result = run_stack_checks(
            repo_root,
            policy.stacks,
            fast_only=fast,
            include_runtime=runtime,
            media_config=policy.media,
            clean_code_config=policy.clean_code,
            runner=runner,
        )
    except ToolMissingError:
        delete_report(repo_root)
        raise

    if not stack_result.passed:
        delete_report(repo_root)
        return VerifyResult(
            passed=False,
            guardrail_findings=guardrail_findings,
            task_findings=task_findings,
            stack_result=stack_result,
            report_written=False,
            report_path=None,
            fingerprint=None,
        )

    if no_report:
        return VerifyResult(
            passed=True,
            guardrail_findings=guardrail_findings,
            task_findings=task_findings,
            stack_result=stack_result,
            report_written=False,
            report_path=None,
            fingerprint=None,
        )

    fp = compute_tree_fingerprint(repo_root)
    written = write_report(
        repo_root,
        engine_version=engine_version,
        head=fp.head,
        fingerprint=fp.fingerprint,
        task=state.task_id if state.task_id is not None else "none",
        tier=str(state.tier) if state.tier is not None else "none",
        results=stack_result.results,
        gates=tuple(passed_gates),
        media_evidence=stack_result.media_evidence,
    )
    return VerifyResult(
        passed=True,
        guardrail_findings=guardrail_findings,
        task_findings=task_findings,
        stack_result=stack_result,
        report_written=True,
        report_path=written,
        fingerprint=fp.fingerprint,
    )


def _resolve_stack_fix_hint(failed: CheckRunResult) -> str | None:
    joined_lower = "\n".join(failed.output_tail).lower()
    if failed.name == "pytest-cov" and "unrecognized arguments: --cov" in joined_lower:
        return _PYTEST_COV_MISSING_HINT
    if failed.name == "vulture" and (
        "failed to spawn" in joined_lower or "no such file" in joined_lower
    ):
        return _VULTURE_MISSING_HINT
    return _STACK_FIX_HINTS.get(failed.name)


def format_stack_failure(failed: CheckRunResult) -> str:
    """Format the failing stack check name, trailing output lines, and fix hint."""
    lines = [f"check failed: {failed.name} (exit {failed.returncode})"]
    lines.extend(failed.output_tail)
    hint = _resolve_stack_fix_hint(failed)
    if hint:
        lines.append(f"fix: {hint}")
    return "\n".join(lines)


def format_verify_result(result: VerifyResult) -> str:
    """Format VerifyResult for CLI output."""
    sections: list[str] = []
    if result.guardrail_findings:
        sections.append(format_findings(result.guardrail_findings))
    if result.task_findings:
        sections.append(format_findings(result.task_findings))
    if result.stack_result is not None and result.stack_result.failed is not None:
        sections.append(format_stack_failure(result.stack_result.failed))
    if result.passed:
        count = len(result.stack_result.results) if result.stack_result is not None else 0
        report_note = " (REPORT.md written)" if result.report_written else ""
        sections.append(f"verify passed: {count} check(s){report_note}")
    return "\n".join(sections)


def _check_staged_clean_worktree(repo_root: Path) -> tuple[Finding, ...]:
    leftover = set(list_unstaged_changed_paths(repo_root)) | set(
        list_untracked_files(repo_root)
    )
    paths = sorted(p for p in leftover if not match_glob(p, ".verify/**"))
    return tuple(
        Finding(
            rule="task-staged",
            message="commit all changes in task mode",
            path=path,
            hint=(
                "Stage all intended changes with 'git add -A' (or discard unwanted changes), "
                "then re-run 'ai-guard verify' before committing."
            ),
        )
        for path in paths
    )


def _check_report_attestation(
    repo_root: Path,
    expected_head: str,
    expected_fp: str,
) -> tuple[Finding, ...]:
    rel = ".verify/REPORT.md"
    report_hint = (
        "Run 'ai-guard verify' after your latest edits and do not edit files before committing."
    )
    target = report_path(repo_root)
    if not target.is_file():
        return (
            Finding(
                rule="report",
                message="REPORT.md missing: run ai-guard verify",
                path=rel,
                hint=report_hint,
            ),
        )
    try:
        report = read_report(repo_root)
    except FrontmatterError as exc:
        return (
            Finding(
                rule="report",
                message=f"invalid REPORT.md: {exc}",
                path=rel,
                hint=report_hint,
            ),
        )
    if report.head != expected_head or report.fingerprint != expected_fp:
        return (
            Finding(
                rule="report",
                message="fingerprint mismatch: run ai-guard verify",
                path=rel,
                hint=report_hint,
            ),
        )
    return ()


def run_staged_pipeline(
    repo_root: Path,
    policy: Policy,
    *,
    adapter_drift_check: AdapterDriftFn | None = None,
    runner: CommandRunner | None = None,
) -> StagedPipelineResult:
    """Run the pre-commit pipeline in idle or task mode."""
    guardrail_findings = check_repo(repo_root, policy, mode="staged")
    if has_blocking_findings(guardrail_findings):
        return StagedPipelineResult(
            passed=False,
            findings=guardrail_findings,
            stack_result=None,
        )

    combined_findings: tuple[Finding, ...] = guardrail_findings
    if adapter_drift_check is None:
        from ai_guard.adapters import check_adapter_drift

        drift_findings = tuple(check_adapter_drift(repo_root, policy))
    else:
        drift_findings = tuple(adapter_drift_check(repo_root, policy))
    if drift_findings:
        combined_findings = (*combined_findings, *drift_findings)
    if has_blocking_findings(combined_findings):
        return StagedPipelineResult(
            passed=False,
            findings=combined_findings,
            stack_result=None,
        )

    state = load_state(repo_root)
    if state.phase != "idle":
        clean_findings = _check_staged_clean_worktree(repo_root)
        if clean_findings:
            combined_findings = (*combined_findings, *clean_findings)
            return StagedPipelineResult(
                passed=False,
                findings=combined_findings,
                stack_result=None,
            )

    stack_result = run_stack_checks(
        repo_root,
        policy.stacks,
        fast_only=True,
        runner=runner,
    )
    if not stack_result.passed:
        return StagedPipelineResult(
            passed=False,
            findings=combined_findings,
            stack_result=stack_result,
        )

    if state.phase != "idle":
        fp = compute_tree_fingerprint(repo_root)
        report_findings = _check_report_attestation(repo_root, fp.head, fp.fingerprint)
        if report_findings:
            combined_findings = (*combined_findings, *report_findings)
            if has_blocking_findings(combined_findings):
                return StagedPipelineResult(
                    passed=False,
                    findings=combined_findings,
                    stack_result=stack_result,
                )
        if state.tier == 2:
            skip_local_review = (
                state.auto
                and policy.autonomy.enabled
                and "local" not in policy.autonomy.review_gates
            )
            if not skip_local_review:
                review_findings = check_review_gate(repo_root, state, fp.fingerprint)
                if review_findings:
                    combined_findings = (*combined_findings, *review_findings)

    return StagedPipelineResult(
        passed=not has_blocking_findings(combined_findings),
        findings=combined_findings,
        stack_result=stack_result,
    )


def format_staged_result(result: StagedPipelineResult) -> str:
    """Format StagedPipelineResult for CLI output."""
    if result.stack_result is not None and result.stack_result.failed is not None:
        parts = []
        if result.findings:
            parts.append(format_findings(result.findings))
        parts.append(format_stack_failure(result.stack_result.failed))
        return "\n".join(parts)
    return format_findings(result.findings)
