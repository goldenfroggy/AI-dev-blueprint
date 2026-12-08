"""Autonomous mode session commands, queue orchestration, budgets, and stuck parking."""

from __future__ import annotations

import json
import shutil
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

from ai_guard.adapters import enabled_owned_paths
from ai_guard.core.backlog import (
    BacklogError,
    BacklogItem,
    is_dependency_satisfied,
    load_backlog,
)
from ai_guard.core.gitutil import (
    GitError,
    add_worktree,
    delete_branch,
    get_head_sha,
    get_main_repo_root,
    is_linked_worktree,
    list_dirty_paths_vs_head,
    remove_worktree,
)
from ai_guard.core.globs import normalize_path
from ai_guard.core.guardrails import get_protected_patterns
from ai_guard.core.lock import lock_repo, unlock_repo
from ai_guard.core.policy import Policy, ReviewerCommandConfig
from ai_guard.core.review import extract_vendor
from ai_guard.core.spec_gate import SpecError, TouchRule, load_spec
from ai_guard.core.state import (
    AutoState,
    AutoTaskRecord,
    StateError,
    TaskState,
    auto_state_exists,
    clear_auto_stop,
    is_auto_stop_set,
    load_auto_state,
    read_auto_stop_reason,
    save_auto_state,
    save_state,
    write_auto_stop,
)
from ai_guard.core.task import (
    generate_task_id,
    resolve_spec_rel_path,
    resolve_worktree_allocation,
)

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


def _utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _utc_now_iso(now: datetime | None = None) -> str:
    return _utc_now(now).isoformat(timespec="seconds")


def _elapsed_minutes(started_iso: str | None, *, now: datetime) -> float | None:
    if not started_iso:
        return None
    try:
        parsed = datetime.fromisoformat(started_iso)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    else:
        parsed = parsed.astimezone(timezone.utc)
    return max(0.0, (now - parsed).total_seconds() / 60.0)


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
    now: datetime | None = None,
) -> Path:
    """Append a single JSONL audit entry to the autonomous session log."""
    path = auto_log_path(repo_root, run_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    entry: dict[str, object] = {
        "ts": _utc_now_iso(now),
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


def _collapse_stars(segment: str) -> str:
    out: list[str] = []
    for ch in segment:
        if ch == "*" and out and out[-1] == "*":
            continue
        out.append(ch)
    return "".join(out)


@lru_cache(maxsize=512)
def _segments_overlap(seg_a: str, seg_b: str) -> bool:
    """Return True if two single-segment globs can match a common non-empty segment."""
    a = _collapse_stars(seg_a)
    b = _collapse_stars(seg_b)
    if not a or not b:
        return False
    len_a = len(a)
    len_b = len(b)

    @lru_cache(maxsize=None)
    def _dp(i: int, j: int, matched_any: bool) -> bool:
        if i == len_a and j == len_b:
            return matched_any

        ch_a = a[i] if i < len_a else None
        ch_b = b[j] if j < len_b else None

        if ch_a == "*" and ch_b == "*":
            return (
                _dp(i + 1, j, matched_any)
                or _dp(i, j + 1, matched_any)
                or (not matched_any and _dp(i, j, True))
            )
        if ch_a == "*":
            if _dp(i + 1, j, matched_any):
                return True
            if ch_b is not None and _dp(i, j + 1, True):
                return True
            return False
        if ch_b == "*":
            if _dp(i, j + 1, matched_any):
                return True
            if ch_a is not None and _dp(i + 1, j, True):
                return True
            return False

        if ch_a is None or ch_b is None:
            return False
        if ch_a == "?" or ch_b == "?" or ch_a == ch_b:
            return _dp(i + 1, j + 1, True)
        return False

    return _dp(0, 0, False)


def _expand_glob_segments(pattern: str) -> tuple[str, ...]:
    norm = normalize_path(pattern).strip("/")
    if not norm:
        return ()
    collapsed: list[str] = []
    for seg in norm.split("/"):
        if not seg:
            continue
        if seg == "**" and collapsed and collapsed[-1] == "**":
            continue
        collapsed.append(seg)
    if not collapsed:
        return ()

    expanded: list[str] = []
    last_idx = len(collapsed) - 1
    for idx, seg in enumerate(collapsed):
        if seg == "**":
            if idx == last_idx:
                expanded.extend(("*", "**0"))
            else:
                expanded.append("**0")
        else:
            expanded.append(seg)
    return tuple(expanded)


@lru_cache(maxsize=512)
def globs_overlap(pattern_a: str, pattern_b: str) -> bool:
    """Return True if two repo-relative globs could match at least one common path."""
    segs_a = _expand_glob_segments(pattern_a)
    segs_b = _expand_glob_segments(pattern_b)
    if not segs_a or not segs_b:
        return False

    len_a = len(segs_a)
    len_b = len(segs_b)

    @lru_cache(maxsize=None)
    def _dp(i: int, j: int) -> bool:
        if i == len_a and j == len_b:
            return True
        if i < len_a and segs_a[i] == "**0":
            if _dp(i + 1, j):
                return True
            return j < len_b and _dp(i, j + 1)
        if j < len_b and segs_b[j] == "**0":
            if _dp(i, j + 1):
                return True
            return i < len_a and _dp(i + 1, j)
        if i == len_a or j == len_b:
            return False
        return _segments_overlap(segs_a[i], segs_b[j]) and _dp(i + 1, j + 1)

    return _dp(0, 0)


def find_protected_touch_overlaps(
    touch: Sequence[TouchRule],
    protected_patterns: Sequence[str],
) -> tuple[tuple[str, str], ...]:
    """Return deduplicated (touch_raw, protected_pattern) pairs that overlap."""
    overlaps: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for rule in touch:
        for prot in protected_patterns:
            norm_prot = normalize_path(prot)
            if not norm_prot:
                continue
            if globs_overlap(rule.pattern, norm_prot):
                pair = (rule.raw, norm_prot)
                if pair not in seen:
                    seen.add(pair)
                    overlaps.append(pair)
    return tuple(overlaps)


def _is_valid_vendor_model(value: str | None) -> bool:
    if not value or any(ch.isspace() for ch in value):
        return False
    if value.count("/") != 1:
        return False
    vendor, model = value.split("/", 1)
    return bool(vendor and model)


def find_cross_vendor_reviewer(
    policy: Policy,
    executor: str | None,
) -> ReviewerCommandConfig | None:
    """Return the first configured reviewer whose vendor differs from executor."""
    exec_vendor = extract_vendor(executor)
    if exec_vendor is None:
        return None
    for reviewer in policy.autonomy.reviewers:
        rev_vendor = extract_vendor(reviewer.id)
        if rev_vendor is not None and rev_vendor != exec_vendor:
            return reviewer
    return None


def is_session_stopped(repo_root: Path, auto_state: AutoState) -> tuple[bool, str | None]:
    """Return (True, reason) if AUTO_STOP sentinel exists or auto_state.stopped is True."""
    if is_auto_stop_set(repo_root):
        reason = read_auto_stop_reason(repo_root) or auto_state.stop_reason or "AUTO_STOP set"
        return True, reason
    if auto_state.stopped:
        return True, auto_state.stop_reason or "stopped"
    return False, None


def check_run_budget(
    auto_state: AutoState,
    policy: Policy,
    *,
    now: datetime | None = None,
) -> str | None:
    """Return breach description if run-level budgets are exhausted, else None."""
    budgets = policy.autonomy.budgets
    if auto_state.run_tasks_completed >= budgets.max_run_tasks:
        return (
            f"run task budget reached ({auto_state.run_tasks_completed}/{budgets.max_run_tasks})"
        )
    if auto_state.run_consecutive_failures >= budgets.max_run_consecutive_failures:
        return (
            "run consecutive failure budget reached "
            f"({auto_state.run_consecutive_failures}/{budgets.max_run_consecutive_failures})"
        )
    elapsed = _elapsed_minutes(auto_state.run_started, now=_utc_now(now))
    if elapsed is not None and elapsed >= budgets.max_run_minutes:
        return (
            f"run wall-clock budget reached ({elapsed:.1f}m >= {budgets.max_run_minutes}m)"
        )
    return None


def check_task_budget(
    record: AutoTaskRecord,
    policy: Policy,
    *,
    now: datetime | None = None,
) -> str | None:
    """Return breach description if task-level budgets are exhausted, else None."""
    budgets = policy.autonomy.budgets
    if record.iterations > budgets.max_task_iterations:
        return (
            f"task iteration budget exceeded ({record.iterations} > {budgets.max_task_iterations})"
        )
    if record.consecutive_failures >= budgets.max_task_consecutive_failures:
        return (
            "task consecutive failure budget reached "
            f"({record.consecutive_failures}/{budgets.max_task_consecutive_failures})"
        )
    elapsed = _elapsed_minutes(record.started, now=_utc_now(now))
    if elapsed is not None and elapsed >= budgets.max_task_minutes:
        return (
            f"task wall-clock budget reached ({elapsed:.1f}m >= {budgets.max_task_minutes}m)"
        )
    return None


def stop_run_for_budget(
    repo_root: Path,
    auto_state: AutoState,
    reason: str,
    *,
    now: datetime | None = None,
) -> AutoState:
    """Write AUTO_STOP, mark session stopped, save auto-state.json, and log budget_exhausted."""
    dt = _utc_now(now)
    ts = _utc_now_iso(dt)
    write_auto_stop(repo_root, reason, timestamp=ts)
    updated = replace(
        auto_state,
        active=False,
        stopped=True,
        stop_reason=reason,
    )
    save_auto_state(repo_root, updated)
    append_auto_log(
        repo_root,
        run_id=updated.run_id,
        event="budget_exhausted",
        spec=updated.active_spec,
        task_id=updated.active_task_id,
        detail=reason,
        now=dt,
    )
    return updated


def _maybe_create_stuck_issue(
    main_root: Path,
    policy: Policy,
    *,
    spec: str,
    task_id: str | None,
    branch: str | None,
    reason: str,
) -> tuple[str | None, str | None]:
    if not policy.autonomy.notifications.issue_on_stuck:
        return None, None
    gh_bin = shutil.which("gh")
    if gh_bin is None:
        return (
            None,
            "warning: gh CLI not found; skipped stuck issue notification "
            "(fix: install GitHub CLI 'gh' and run 'gh auth login', "
            "or set autonomy.notifications.issue_on_stuck=false)",
        )
    title = f"[ai-guard] Stuck autonomous task: {spec}"
    body_lines = [
        f"Autonomous task `{task_id or spec}` was parked as `stuck`.",
        "",
        f"- **Spec:** `{spec}`",
        f"- **Branch:** `{branch or 'none'}`",
        f"- **Reason:** {reason}",
        "",
        f"Resume after resolving: `ai-guard auto resume --spec {spec}`",
    ]
    try:
        proc = subprocess.run(
            [gh_bin, "issue", "create", "--title", title, "--body", "\n".join(body_lines)],
            cwd=main_root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return (
            None,
            f"warning: failed to create GitHub issue for stuck task {spec} ({exc}); "
            "fix: run 'gh auth login' or create the issue manually",
        )
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
        return (
            None,
            f"warning: failed to create GitHub issue for stuck task {spec} ({detail}); "
            "fix: run 'gh auth login' or create the issue manually",
        )
    lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    return (lines[-1] if lines else None), None


def park_task_stuck(
    repo_root: Path,
    policy: Policy,
    *,
    spec: str,
    reason: str,
    now: datetime | None = None,
) -> tuple[AutoState, tuple[str, ...]]:
    """Park a task as 'stuck' while preserving its worktree, branch, and commits."""
    dt = _utc_now(now)
    ts = _utc_now_iso(dt)
    norm_spec = normalize_path(spec)
    current = load_auto_state(repo_root)
    tasks = dict(current.tasks)
    existing = tasks.get(norm_spec) or AutoTaskRecord(status="in_progress")

    main_root = get_main_repo_root(repo_root)
    task_id = existing.task_id or (current.active_task_id if current.active_spec == norm_spec else None)
    branch = existing.branch or (current.active_branch if current.active_spec == norm_spec else None)
    issue_url, issue_warning = _maybe_create_stuck_issue(
        main_root,
        policy,
        spec=norm_spec,
        task_id=task_id,
        branch=branch,
        reason=reason,
    )
    warnings: list[str] = [issue_warning] if issue_warning else []

    tasks[norm_spec] = replace(
        existing,
        status="stuck",
        reason=reason,
        updated=ts,
        issue_url=issue_url or existing.issue_url,
    )

    next_run_failures = current.run_consecutive_failures + 1
    budgets = policy.autonomy.budgets
    elapsed = _elapsed_minutes(current.run_started, now=dt)
    stop_reason: str | None = None
    if next_run_failures >= budgets.max_run_consecutive_failures:
        stop_reason = (
            "run consecutive failure budget reached "
            f"({next_run_failures}/{budgets.max_run_consecutive_failures})"
        )
    elif elapsed is not None and elapsed >= budgets.max_run_minutes:
        stop_reason = f"run wall-clock budget reached ({elapsed:.1f}m >= {budgets.max_run_minutes}m)"
    elif current.run_tasks_completed >= budgets.max_run_tasks:
        stop_reason = f"run task budget reached ({current.run_tasks_completed}/{budgets.max_run_tasks})"

    active = current.active
    stopped = current.stopped
    final_stop_reason = current.stop_reason
    if stop_reason is not None:
        write_auto_stop(repo_root, stop_reason, timestamp=ts)
        active = False
        stopped = True
        final_stop_reason = stop_reason

    updated = replace(
        current,
        active=active,
        stopped=stopped,
        stop_reason=final_stop_reason,
        run_consecutive_failures=next_run_failures,
        active_task_id=None,
        active_spec=None,
        active_worktree=None,
        active_branch=None,
        tasks=tasks,
    )
    save_auto_state(repo_root, updated)
    append_auto_log(
        repo_root,
        run_id=updated.run_id,
        event="task_stuck",
        spec=norm_spec,
        task_id=task_id,
        detail=reason,
        now=dt,
    )
    if stop_reason is not None:
        append_auto_log(
            repo_root,
            run_id=updated.run_id,
            event="auto_stop",
            spec=norm_spec,
            task_id=task_id,
            detail=stop_reason,
            now=dt,
        )
    return updated, tuple(warnings)


def is_backlog_complete(
    items: Sequence[BacklogItem],
    tasks: Mapping[str, AutoTaskRecord],
) -> bool:
    """Return True if every item in items is checked or marked 'done' in auto-state."""
    for item in items:
        if item.checked:
            continue
        rec = tasks.get(item.spec)
        if rec is None or rec.status != "done":
            return False
    return True


def has_ready_backlog_item(
    items: Sequence[BacklogItem],
    auto_state: AutoState,
) -> bool:
    """Return True if at least one unchecked pending item has all dependencies satisfied."""
    items_by_spec = {item.spec: item for item in items}
    for item in items:
        if item.checked:
            continue
        rec = auto_state.tasks.get(item.spec)
        if rec is not None and rec.status != "pending":
            continue
        if all(is_dependency_satisfied(dep, items_by_spec, auto_state) for dep in item.depends):
            return True
    return False


def auto_start(
    repo_root: Path,
    policy: Policy,
    *,
    executor: str | None = None,
    now: datetime | None = None,
) -> AutoCommandResult:
    """Start an autonomous session after validating preconditions, backlog, and reviewer."""
    if not policy.autonomy.enabled:
        return AutoCommandResult(passed=False, message=AUTONOMY_DISABLED_MESSAGE)

    if is_linked_worktree(repo_root):
        main_root = get_main_repo_root(repo_root)
        return AutoCommandResult(
            passed=False,
            message=(
                "cannot run 'ai-guard auto start' inside a linked worktree; "
                f'fix: run \'ai-guard auto start\' from main checkout "{main_root}"'
            ),
        )

    head_sha = get_head_sha(repo_root)
    if head_sha is None:
        return AutoCommandResult(
            passed=False,
            message=(
                "initial commit required before starting autonomous mode; "
                'fix: run \'git add -A && git commit -m "initial"\' first'
            ),
        )

    dirty = list_dirty_paths_vs_head(repo_root, ignore_verify=True)
    if dirty:
        return AutoCommandResult(
            passed=False,
            message=(
                f"working tree is not clean ({', '.join(dirty[:5])}); "
                "fix: commit or stash changes before 'ai-guard auto start'"
            ),
        )

    current = load_auto_state(repo_root)
    if current.active and not current.stopped and not is_auto_stop_set(repo_root):
        return AutoCommandResult(
            passed=False,
            message=(
                f"autonomous session {current.run_id or '(active)'} is already active; "
                "fix: run 'ai-guard auto next', 'ai-guard auto status', or 'ai-guard auto stop' first"
            ),
        )
    if current.active_spec is not None:
        return AutoCommandResult(
            passed=False,
            message=(
                f"task {current.active_spec} is still in progress ({current.active_worktree or 'worktree'}); "
                "fix: run 'ai-guard auto resume' to continue it or 'ai-guard auto stop' to clear"
            ),
        )

    load_backlog(repo_root, policy.autonomy.backlog)

    effective_executor = executor.strip() if executor is not None else policy.autonomy.executor
    if not _is_valid_vendor_model(effective_executor):
        return AutoCommandResult(
            passed=False,
            message=(
                "valid '<vendor>/<model>' executor is required for autonomous mode; "
                "fix: pass '--executor <vendor>/<model>' or set 'autonomy.executor' in .blueprint.json"
            ),
        )
    assert effective_executor is not None

    if "local" in policy.autonomy.review_gates:
        if find_cross_vendor_reviewer(policy, effective_executor) is None:
            return AutoCommandResult(
                passed=False,
                message=(
                    f"local review gate requires a cross-vendor reviewer for executor {effective_executor!r}; "
                    "fix: configure a reviewer from a different vendor in 'autonomy.reviewers' in .blueprint.json, "
                    "or remove 'local' from 'autonomy.review_gates'"
                ),
            )

    dt = _utc_now(now)
    ts = _utc_now_iso(dt)
    base_run_id = dt.strftime("%Y%m%d-%H%M%S")
    run_id = base_run_id
    suffix = 2
    while run_id == current.run_id:
        run_id = f"{base_run_id}-{suffix}"
        suffix += 1

    clear_auto_stop(repo_root)
    updated = AutoState(
        schema=1,
        active=True,
        stopped=False,
        stop_reason=None,
        run_id=run_id,
        run_started=ts,
        executor=effective_executor,
        run_tasks_completed=0,
        run_consecutive_failures=0,
        active_task_id=None,
        active_spec=None,
        active_worktree=None,
        active_branch=None,
        tasks=dict(current.tasks),
    )
    save_auto_state(repo_root, updated)
    append_auto_log(
        repo_root,
        run_id=run_id,
        event="auto_start",
        detail=f"executor={effective_executor}",
        now=dt,
    )
    return AutoCommandResult(
        passed=True,
        message=(
            f"Started autonomous session {run_id} (executor={effective_executor}); "
            "next: run 'ai-guard auto next'."
        ),
        auto_state=updated,
    )


def auto_next(
    repo_root: Path,
    policy: Policy,
    *,
    now: datetime | None = None,
) -> AutoCommandResult:
    """Pick the next ready backlog task and start it in an isolated sibling worktree."""
    if not policy.autonomy.enabled:
        return AutoCommandResult(passed=False, message=AUTONOMY_DISABLED_MESSAGE)

    current = load_auto_state(repo_root)
    stopped, stop_reason = is_session_stopped(repo_root, current)
    if stopped:
        return AutoCommandResult(
            passed=False,
            message=(
                f"autonomous session is stopped ({stop_reason}); "
                "fix: ask a human to run 'ai-guard auto resume' or 'ai-guard auto start'"
            ),
        )
    if not current.active:
        return AutoCommandResult(
            passed=False,
            message=(
                "no active autonomous session; "
                "fix: ask a human to run 'ai-guard auto start'"
            ),
        )
    if current.active_spec is not None:
        return AutoCommandResult(
            passed=False,
            message=(
                f"task {current.active_spec} is already in progress ({current.active_worktree or 'worktree'}); "
                "fix: finish and ship the active task or run 'ai-guard auto stop'"
            ),
        )

    dt = _utc_now(now)
    ts = _utc_now_iso(dt)
    budget_breach = check_run_budget(current, policy, now=dt)
    if budget_breach is not None:
        stopped_state = stop_run_for_budget(repo_root, current, budget_breach, now=dt)
        return AutoCommandResult(
            passed=False,
            message=(
                f"autonomous session stopped: {budget_breach}; "
                "fix: review progress and ask a human to run 'ai-guard auto start' or 'ai-guard auto resume'"
            ),
            auto_state=stopped_state,
        )

    main_root = get_main_repo_root(repo_root)
    head_sha = get_head_sha(main_root)
    if head_sha is None:
        return AutoCommandResult(
            passed=False,
            message=(
                "initial commit required before running 'ai-guard auto next'; "
                'fix: run \'git add -A && git commit -m "initial"\' first'
            ),
        )
    dirty = list_dirty_paths_vs_head(main_root, ignore_verify=True)
    if dirty:
        return AutoCommandResult(
            passed=False,
            message=(
                f"main checkout is not clean ({', '.join(dirty[:5])}); "
                f'fix: commit or stash changes in "{main_root}" before \'ai-guard auto next\''
            ),
        )

    items = load_backlog(main_root, policy.autonomy.backlog)
    items_by_spec = {item.spec: item for item in items}
    tasks = dict(current.tasks)
    snapshot = replace(current, tasks=tasks)
    protected_patterns = get_protected_patterns(
        policy, extra_protected=enabled_owned_paths(policy.harnesses)
    )

    skip_warnings: list[str] = []
    tasks_changed = False

    for item in items:
        if item.checked:
            continue
        existing = tasks.get(item.spec)
        if existing is not None and existing.status != "pending":
            continue
        if not all(is_dependency_satisfied(dep, items_by_spec, snapshot) for dep in item.depends):
            continue

        try:
            spec_data = load_spec(main_root, item.spec)
        except SpecError as exc:
            reason = f"invalid or missing spec ({exc}); fix: restore valid spec and set status: APPROVED"
            tasks[item.spec] = AutoTaskRecord(status="needs_human", updated=ts, reason=reason)
            tasks_changed = True
            snapshot = replace(current, tasks=tasks)
            skip_warnings.append(f"needs-human: {item.spec} ({reason})")
            append_auto_log(
                main_root,
                run_id=current.run_id,
                event="task_needs_human",
                spec=item.spec,
                detail=reason,
                now=dt,
            )
            continue

        if spec_data.status != "APPROVED":
            reason = (
                f"spec status is {spec_data.status} (must be APPROVED); "
                f"fix: set 'status: APPROVED' in {item.spec} and commit it"
            )
            tasks[item.spec] = AutoTaskRecord(status="needs_human", updated=ts, reason=reason)
            tasks_changed = True
            snapshot = replace(current, tasks=tasks)
            skip_warnings.append(f"needs-human: {item.spec} ({reason})")
            append_auto_log(
                main_root,
                run_id=current.run_id,
                event="task_needs_human",
                spec=item.spec,
                detail=reason,
                now=dt,
            )
            continue

        overlaps = find_protected_touch_overlaps(spec_data.touch, protected_patterns)
        if overlaps:
            overlap_desc = ", ".join(f"{touch} <-> {prot}" for touch, prot in overlaps[:3])
            reason = (
                f"touch scope overlaps protected file(s) ({overlap_desc}); "
                f"fix: handle {item.spec} manually after 'ai-guard unlock' or narrow spec touch scope"
            )
            tasks[item.spec] = AutoTaskRecord(status="needs_human", updated=ts, reason=reason)
            tasks_changed = True
            snapshot = replace(current, tasks=tasks)
            skip_warnings.append(f"needs-human: {item.spec} ({reason})")
            append_auto_log(
                main_root,
                run_id=current.run_id,
                event="task_needs_human",
                spec=item.spec,
                detail=reason,
                now=dt,
            )
            continue

        base_id = generate_task_id(Path(item.spec).stem, now=dt)
        task_id, branch, wt_path = resolve_worktree_allocation(
            main_root,
            base_id,
            branch_prefix=policy.autonomy.branch_prefix,
        )
        effective_executor = current.executor or policy.autonomy.executor
        wt_root = add_worktree(main_root, wt_path, branch, head_sha)
        try:
            lock_res = lock_repo(wt_root, policy)
            wt_state = TaskState(
                schema=1,
                phase="execute",
                task_id=task_id,
                tier=2,
                spec=item.spec,
                spec_sha256=spec_data.sha256,
                base=head_sha,
                executor=effective_executor,
                unlocked=lock_res.state.unlocked,
                started=ts,
                worktree=True,
                worktree_branch=branch,
                auto=True,
            )
            save_state(wt_root, wt_state)
        except Exception:
            try:
                unlock_repo(wt_root, policy)
            except Exception:
                pass
            try:
                remove_worktree(main_root, wt_root)
            except Exception:
                pass
            try:
                delete_branch(main_root, branch)
            except Exception:
                pass
            raise

        tasks[item.spec] = AutoTaskRecord(
            status="in_progress",
            task_id=task_id,
            branch=branch,
            worktree=str(wt_root),
            started=ts,
            updated=ts,
            iterations=0,
            consecutive_failures=0,
            reason=None,
        )
        updated = replace(
            current,
            active_task_id=task_id,
            active_spec=item.spec,
            active_worktree=str(wt_root),
            active_branch=branch,
            tasks=tasks,
        )
        save_auto_state(main_root, updated)
        append_auto_log(
            main_root,
            run_id=updated.run_id,
            event="auto_next",
            spec=item.spec,
            task_id=task_id,
            detail=f"branch={branch} worktree={wt_root}",
            now=dt,
        )

        lines = [
            f"Started autonomous task {task_id} for {item.spec} (base {head_sha[:12]}, branch {branch})",
            f"worktree: {wt_root}",
            f'next: cd "{wt_root}"',
        ]
        if "typescript" in policy.stacks and not (wt_root / "node_modules").exists():
            lines.append("note: run 'npm install' inside the worktree before 'ai-guard verify'")
        return AutoCommandResult(
            passed=True,
            message="\n".join(lines),
            warnings=tuple((*skip_warnings, *lock_res.warnings)),
            auto_state=updated,
        )

    if is_backlog_complete(items, tasks):
        updated = replace(current, active=False, tasks=tasks)
        save_auto_state(main_root, updated)
        append_auto_log(
            main_root,
            run_id=updated.run_id,
            event="queue_complete",
            detail="all backlog tasks done",
            now=dt,
        )
        return AutoCommandResult(
            passed=True,
            message="Autonomous queue complete: all backlog tasks are done (active=false).",
            warnings=tuple(skip_warnings),
            auto_state=updated,
        )

    updated = replace(current, tasks=tasks)
    if tasks_changed:
        save_auto_state(main_root, updated)

    blocked_parts: list[str] = []
    for item in items:
        if item.checked:
            continue
        rec = tasks.get(item.spec)
        if rec is not None and rec.status != "done":
            blocked_parts.append(f"{item.spec} [{rec.status}]")
        elif rec is None:
            unmet = [dep for dep in item.depends if not is_dependency_satisfied(dep, items_by_spec, updated)]
            if unmet:
                blocked_parts.append(f"{item.spec} [waiting on {', '.join(unmet)}]")
            else:
                blocked_parts.append(f"{item.spec} [pending]")

    summary = ", ".join(blocked_parts) if blocked_parts else "none"
    return AutoCommandResult(
        passed=False,
        message=(
            f"No ready tasks in backlog ({summary}); "
            "fix: resolve needs-human/stuck tasks or run 'ai-guard auto resume --spec <path>' / 'ai-guard auto stop'"
        ),
        warnings=tuple(skip_warnings),
        auto_state=updated,
    )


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
