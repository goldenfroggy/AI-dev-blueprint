"""Autonomous mode session commands: status, stop, and resume."""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

from ai_guard.core.backlog import BacklogError, BacklogItem, load_backlog
from ai_guard.core.gitutil import GitError, get_main_repo_root
from ai_guard.core.policy import Policy
from ai_guard.core.state import (
    AutoState,
    StateError,
    auto_state_exists,
    clear_auto_stop,
    is_auto_stop_set,
    load_auto_state,
    read_auto_stop_reason,
    save_auto_state,
    write_auto_stop,
)
from ai_guard.core.task import resolve_spec_rel_path

AUTONOMY_DISABLED_MESSAGE = (
    "autonomy is disabled in .blueprint.json; "
    "fix: continue with manual 'ai-guard task start' or ask a human to unlock "
    ".blueprint.json and set autonomy.enabled=true."
)


@dataclass(frozen=True, slots=True)
class AutoCommandResult:
    """Outcome of an `ai-guard auto *` operation."""

    passed: bool
    message: str
    warnings: tuple[str, ...] = ()
    auto_state: AutoState | None = None


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def auto_log_path(repo_root: Path, run_id: str | None) -> Path:
    """Return the JSONL session log path under <main_repo_root>/.verify/auto/."""
    slug = run_id.strip() if run_id and run_id.strip() else "none"
    return get_main_repo_root(repo_root) / ".verify" / "auto" / f"run-{slug}.jsonl"


def append_auto_log(
    repo_root: Path,
    *,
    run_id: str | None,
    event: str,
    spec: str | None = None,
    task_id: str | None = None,
    detail: str | None = None,
    tokens: int | None = None,
) -> Path:
    """Append a single JSONL audit entry to the autonomous session log."""
    path = auto_log_path(repo_root, run_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    entry: dict[str, object] = {
        "ts": _utc_now_iso(),
        "event": event,
        "spec": spec,
        "task_id": task_id,
        "detail": detail,
    }
    if tokens is not None:
        entry["tokens"] = tokens
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return path


def auto_stop(repo_root: Path, *, reason: str | None = None) -> AutoCommandResult:
    """Activate the autonomous kill switch without deleting worktrees or branches."""
    effective_reason = (reason or "").strip() or "stopped by user"
    warnings: list[str] = []

    write_auto_stop(repo_root, effective_reason)
    try:
        current = load_auto_state(repo_root)
    except StateError as exc:
        warnings.append(
            f"warning: reset corrupt auto-state.json while stopping ({exc})"
        )
        current = AutoState()

    updated = replace(
        current,
        active=False,
        stopped=True,
        stop_reason=effective_reason,
    )
    save_auto_state(repo_root, updated)

    try:
        append_auto_log(
            repo_root,
            run_id=updated.run_id,
            event="auto_stop",
            spec=updated.active_spec,
            task_id=updated.active_task_id,
            detail=effective_reason,
        )
    except (OSError, GitError) as exc:
        warnings.append(f"warning: failed to write autonomous session log: {exc}")

    return AutoCommandResult(
        passed=True,
        message=f"Autonomous mode stopped ({effective_reason}); worktrees and branches preserved.",
        warnings=tuple(warnings),
        auto_state=updated,
    )


def auto_resume(
    repo_root: Path,
    policy: Policy,
    *,
    spec: str | None = None,
    cwd: Path | None = None,
) -> AutoCommandResult:
    """Clear the kill switch and resume an existing autonomous session."""
    if not policy.autonomy.enabled:
        return AutoCommandResult(passed=False, message=AUTONOMY_DISABLED_MESSAGE)

    if not auto_state_exists(repo_root):
        return AutoCommandResult(
            passed=False,
            message=(
                "No autonomous session found in auto-state.json; "
                "fix: run 'ai-guard auto start' to begin a new session."
            ),
        )

    current = load_auto_state(repo_root)
    tasks = dict(current.tasks)
    reset_spec: str | None = None

    if spec is not None:
        reset_spec = resolve_spec_rel_path(repo_root, spec, cwd=cwd)
        record = tasks.get(reset_spec)
        if record is None:
            return AutoCommandResult(
                passed=False,
                message=(
                    f"Spec {reset_spec!r} is not tracked in auto-state.json; "
                    "fix: run 'ai-guard auto status' to list tracked specs."
                ),
            )
        if record.status not in ("stuck", "needs_human"):
            return AutoCommandResult(
                passed=False,
                message=(
                    f"Spec {reset_spec!r} has status {record.status!r} and cannot be reset; "
                    "fix: omit '--spec' to resume the session or pass a 'stuck'/'needs_human' spec."
                ),
            )
        tasks[reset_spec] = replace(
            record,
            status="pending",
            iterations=0,
            consecutive_failures=0,
            reason=None,
            updated=_utc_now_iso(),
        )

    clear_auto_stop(repo_root)
    updated = replace(
        current,
        active=True,
        stopped=False,
        stop_reason=None,
        run_consecutive_failures=0,
        tasks=tasks,
    )
    save_auto_state(repo_root, updated)

    detail = f"reset {reset_spec} to pending" if reset_spec is not None else "resumed session"
    append_auto_log(
        repo_root,
        run_id=updated.run_id,
        event="auto_resume",
        spec=reset_spec or updated.active_spec,
        task_id=updated.active_task_id,
        detail=detail,
    )

    msg = (
        f"Autonomous session resumed and reset {reset_spec} to pending; next: run 'ai-guard auto next'."
        if reset_spec is not None
        else "Autonomous session resumed; next: run 'ai-guard auto next'."
    )
    return AutoCommandResult(passed=True, message=msg, auto_state=updated)


def _format_bool(value: bool) -> str:
    return "true" if value else "false"


def auto_status(repo_root: Path, policy: Policy) -> AutoCommandResult:
    """Return formatted autonomous session, kill-switch, budget, and backlog summary."""
    auto_state = load_auto_state(repo_root)
    kill_switch = is_auto_stop_set(repo_root)
    stop_file_reason = read_auto_stop_reason(repo_root)
    warnings: list[str] = []

    backlog_file = repo_root / policy.autonomy.backlog
    backlog_items: tuple[BacklogItem, ...] = ()
    backlog_state = "missing"
    if backlog_file.is_file():
        try:
            backlog_items = load_backlog(repo_root, policy.autonomy.backlog)
            backlog_state = f"{len(backlog_items)} item(s)"
        except BacklogError as exc:
            backlog_state = "invalid"
            warnings.append(f"warning: {exc}")

    effective_executor = auto_state.executor or policy.autonomy.executor or "none"
    lines = [
        f"enabled: {_format_bool(policy.autonomy.enabled)}",
        f"active: {_format_bool(auto_state.active)}",
        f"stopped: {_format_bool(auto_state.stopped)}",
    ]
    effective_stop_reason = auto_state.stop_reason or stop_file_reason
    if effective_stop_reason:
        lines.append(f"stop_reason: {effective_stop_reason}")
    lines.extend(
        [
            f"kill_switch_file: {'present' if kill_switch else 'absent'}",
            f"run_id: {auto_state.run_id or 'none'}",
            f"executor: {effective_executor}",
            f"active_spec: {auto_state.active_spec or 'none'}",
            f"active_worktree: {auto_state.active_worktree or 'none'}",
        ]
    )
    if auto_state.active_branch:
        lines.append(f"active_branch: {auto_state.active_branch}")
    lines.extend(
        [
            (
                "run_tasks_completed: "
                f"{auto_state.run_tasks_completed}/{policy.autonomy.budgets.max_run_tasks}"
            ),
            (
                "run_consecutive_failures: "
                f"{auto_state.run_consecutive_failures}/{policy.autonomy.budgets.max_run_consecutive_failures}"
            ),
            f"backlog: {policy.autonomy.backlog} ({backlog_state})",
            "tasks:",
        ]
    )

    seen_specs: set[str] = set()
    for item in backlog_items:
        seen_specs.add(item.spec)
        rec = auto_state.tasks.get(item.spec)
        if rec is not None:
            status_label = rec.status
            if item.checked and rec.status != "done":
                status_label = f"{rec.status} (checked)"
            detail = f" ({rec.reason})" if rec.reason else ""
            lines.append(f"- {item.spec}: {status_label}{detail}")
        elif item.checked:
            lines.append(f"- {item.spec}: done (checked)")
        else:
            lines.append(f"- {item.spec}: pending")

    for spec_key, rec in auto_state.tasks.items():
        if spec_key in seen_specs:
            continue
        detail = f" ({rec.reason})" if rec.reason else ""
        lines.append(f"- {spec_key}: {rec.status}{detail} [not in backlog]")

    if not backlog_items and not auto_state.tasks:
        lines.append("- (none)")

    return AutoCommandResult(
        passed=True,
        message="\n".join(lines),
        warnings=tuple(warnings),
        auto_state=auto_state,
    )
