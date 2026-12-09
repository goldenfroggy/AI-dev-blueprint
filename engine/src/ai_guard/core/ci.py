"""CI floor orchestration for ai-guard ci --base REF."""

from __future__ import annotations

import os
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from ai_guard.core.gitutil import EMPTY_TREE_SHA, GitError, ref_exists
from ai_guard.core.guardrails import (
    Finding,
    check_repo,
    format_findings,
    has_blocking_findings,
)
from ai_guard.core.policy import Policy
from ai_guard.core.verify import (
    AdapterDriftFn,
    CommandRunner,
    StackRunResult,
    format_stack_failure,
    run_stack_checks,
)

RangeCheckerFn = Callable[[Path, Policy, str], Sequence[Finding]]


@dataclass(frozen=True, slots=True)
class CiResult:
    """Aggregated result of the ai-guard ci pipeline."""

    passed: bool
    diff_range: str
    drift_findings: tuple[Finding, ...]
    range_findings: tuple[Finding, ...]
    protected_notices: tuple[Finding, ...]
    stack_result: StackRunResult
    summary_written: bool
    autonomy_findings: tuple[Finding, ...] = ()


def build_ci_diff_range(base: str) -> str:
    """Return two-dot range for empty-tree SHA and three-dot range for commit refs."""
    if base == EMPTY_TREE_SHA:
        return f"{base}..HEAD"
    return f"{base}...HEAD"


def append_step_summary(
    summary_path: Path,
    protected_notices: Sequence[Finding],
) -> bool:
    """Append protected-file change notices to GITHUB_STEP_SUMMARY."""
    if not protected_notices:
        return False
    summary_path.parent.mkdir(parents=True, exist_ok=True)
    lines = ["## Protected files changed", ""]
    for notice in protected_notices:
        path = notice.path or "<unknown>"
        lines.append(f"- `{path}` ({notice.message})")
    payload = "\n".join(lines) + "\n\n"
    with summary_path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(payload)
    return True


def run_ci(
    repo_root: Path,
    policy: Policy,
    *,
    base: str,
    head_ref: str | None = None,
    adapter_drift_check: AdapterDriftFn | None = None,
    range_checker: RangeCheckerFn | None = None,
    runner: CommandRunner | None = None,
    step_summary_path: Path | None = None,
) -> CiResult:
    """Run CI floor checks: adapter drift hook, range guardrails, and all stack checks."""
    if adapter_drift_check is None:
        from ai_guard.adapters import check_adapter_drift

        drift_findings = tuple(check_adapter_drift(repo_root, policy))
    else:
        drift_findings = tuple(adapter_drift_check(repo_root, policy))

    diff_range = build_ci_diff_range(base)
    if range_checker is None:
        if base != EMPTY_TREE_SHA and not ref_exists(repo_root, base):
            raise GitError(f"base not found: {base}")
        range_findings = check_repo(
            repo_root,
            policy,
            mode="range",
            diff_range=diff_range,
        )
    else:
        range_findings = tuple(range_checker(repo_root, policy, diff_range))

    protected_notices = tuple(
        finding
        for finding in range_findings
        if finding.notice and finding.rule == "protected"
    )

    summary_target = step_summary_path
    if summary_target is None:
        env_summary = os.environ.get("GITHUB_STEP_SUMMARY", "").strip()
        if env_summary:
            summary_target = Path(env_summary)
    summary_written = (
        append_step_summary(summary_target, protected_notices)
        if summary_target is not None and protected_notices
        else False
    )

    stack_result = run_stack_checks(
        repo_root,
        policy.stacks,
        fast_only=False,
        clean_code_config=policy.clean_code,
        runner=runner,
    )

    autonomy_findings: tuple[Finding, ...] = ()
    cleaned_head = (head_ref or "").strip()
    if (
        policy.autonomy.enabled
        and cleaned_head
        and cleaned_head.startswith(policy.autonomy.branch_prefix)
    ):
        from ai_guard.core.ci_review import verify_autonomous_pr

        autonomy_findings = verify_autonomous_pr(
            repo_root,
            policy,
            base=base,
            head_ref=cleaned_head,
        )

    passed = (
        not has_blocking_findings(drift_findings)
        and not has_blocking_findings(range_findings)
        and not has_blocking_findings(autonomy_findings)
        and stack_result.passed
    )
    return CiResult(
        passed=passed,
        diff_range=diff_range,
        drift_findings=drift_findings,
        range_findings=range_findings,
        protected_notices=protected_notices,
        stack_result=stack_result,
        summary_written=summary_written,
        autonomy_findings=autonomy_findings,
    )


def format_ci_result(result: CiResult) -> str:
    """Format CiResult for CLI stdout."""
    sections: list[str] = []
    if result.drift_findings:
        sections.append(format_findings(result.drift_findings))
    if result.range_findings:
        sections.append(format_findings(result.range_findings))
    if result.autonomy_findings:
        sections.append(format_findings(result.autonomy_findings))
    if result.stack_result.failed is not None:
        sections.append(format_stack_failure(result.stack_result.failed))
    count = len(result.stack_result.results)
    status = "ci passed" if result.passed else "ci failed"
    sections.append(f"{status}: range={result.diff_range}, checks={count}")
    return "\n".join(sections)
