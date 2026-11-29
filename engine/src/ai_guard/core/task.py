"""Task lifecycle commands: start, review, resume, done, and status."""

from __future__ import annotations

import re
import shutil
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

from ai_guard.core.fingerprint import compute_tree_fingerprint
from ai_guard.core.frontmatter import FrontmatterError
from ai_guard.core.gitutil import get_head_sha, is_ancestor, list_dirty_paths_vs_head
from ai_guard.core.globs import normalize_path
from ai_guard.core.lock import lock_repo
from ai_guard.core.policy import Policy
from ai_guard.core.review import delete_review, write_review_bundle
from ai_guard.core.spec_gate import SpecError, load_spec
from ai_guard.core.state import TaskState, load_state, reset_state, save_state
from ai_guard.core.verify import read_report, report_path

_SLUG_RE = re.compile(r"[^a-zA-Z0-9_-]+")


@dataclass(frozen=True, slots=True)
class TaskCommandResult:
    """Outcome of an `ai-guard task *` operation."""

    passed: bool
    message: str
    warnings: tuple[str, ...] = ()
    state: TaskState | None = None


def generate_task_id(slug: str, *, now: datetime | None = None) -> str:
    """Generate a timestamped task identifier `<YYYYMMDD>-<HHMM>-<slug>`."""
    dt = now if now is not None else datetime.now().astimezone()
    cleaned = _SLUG_RE.sub("-", slug).strip("-") or "task"
    return f"{dt.strftime('%Y%m%d-%H%M')}-{cleaned}"


def resolve_spec_rel_path(
    repo_root: Path,
    raw_spec: str,
    *,
    cwd: Path | None = None,
) -> str:
    """Resolve a user-supplied spec path to a normalized repo-relative path."""
    if not raw_spec.strip():
        raise SpecError("Spec path must not be empty")

    resolved_root = repo_root.resolve()
    raw_path = Path(raw_spec)
    if raw_path.is_absolute():
        candidate = raw_path.resolve()
    elif cwd is not None:
        cwd_candidate = (cwd / raw_path).resolve()
        root_candidate = (resolved_root / raw_path).resolve()
        candidate = cwd_candidate if cwd_candidate.exists() else root_candidate
    else:
        candidate = (resolved_root / raw_path).resolve()

    if not candidate.is_relative_to(resolved_root):
        raise SpecError(f"{raw_spec}: spec path escapes repository root")
    return normalize_path(candidate.relative_to(resolved_root).as_posix())


def _ancestry_warnings(repo_root: Path, base: str | None) -> tuple[str, ...]:
    if base and not is_ancestor(repo_root, base, "HEAD"):
        return (f"warning: HEAD is not a descendant of task base {base[:12]}",)
    return ()


def _clear_verify_dir(repo_root: Path) -> None:
    verify_dir = repo_root / ".verify"
    if not verify_dir.is_dir():
        return
    for entry in verify_dir.iterdir():
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry)
        else:
            entry.unlink()


def task_start(
    repo_root: Path,
    policy: Policy,
    *,
    spec_path: str | None = None,
    micro: bool = False,
    executor: str | None = None,
    cwd: Path | None = None,
    now: datetime | None = None,
) -> TaskCommandResult:
    """Enter execute phase for a Tier 2 approved spec or Tier 1 micro task."""
    if bool(spec_path) == bool(micro):
        return TaskCommandResult(False, "specify exactly one of SPEC or --micro")

    head_sha = get_head_sha(repo_root)
    if head_sha is None:
        return TaskCommandResult(False, "initial commit required")

    current = load_state(repo_root)
    if current.phase != "idle":
        return TaskCommandResult(
            False,
            f"task already active ({current.task_id}, phase={current.phase})",
        )

    dirty = list_dirty_paths_vs_head(repo_root, ignore_verify=True)
    if dirty:
        return TaskCommandResult(
            False,
            f"commit or stash first ({', '.join(dirty[:5])})",
        )

    if micro:
        tier = 1
        spec_rel: str | None = None
        spec_sha: str | None = None
        slug = "micro"
    else:
        assert spec_path is not None
        spec_rel = resolve_spec_rel_path(repo_root, spec_path, cwd=cwd)
        spec = load_spec(repo_root, spec_rel)
        if spec.status != "APPROVED":
            return TaskCommandResult(
                False,
                f"{spec_rel}: spec status is {spec.status} (must be APPROVED)",
            )
        tier = 2
        spec_sha = spec.sha256
        slug = Path(spec_rel).stem

    lock_res = lock_repo(repo_root, policy)
    dt = now if now is not None else datetime.now().astimezone()
    task_id = generate_task_id(slug, now=dt)
    started = dt.isoformat(timespec="seconds")

    next_state = TaskState(
        schema=1,
        phase="execute",
        task_id=task_id,
        tier=tier,
        spec=spec_rel,
        spec_sha256=spec_sha,
        base=head_sha,
        executor=executor,
        unlocked=lock_res.state.unlocked,
        started=started,
    )
    save_state(repo_root, next_state)
    return TaskCommandResult(
        passed=True,
        message=f"Started task {task_id} (tier {tier}, base {head_sha[:12]})",
        warnings=lock_res.warnings,
        state=next_state,
    )


def task_review(repo_root: Path) -> TaskCommandResult:
    """Write .verify/REVIEW_BUNDLE.md, remove stale REVIEW.md, and enter review phase."""
    state = load_state(repo_root)
    if state.phase not in ("execute", "review"):
        return TaskCommandResult(
            False,
            f"task review requires execute or review phase (current: {state.phase})",
        )
    if state.tier != 2:
        return TaskCommandResult(False, "task review is only supported for Tier 2 tasks")

    rep_file = report_path(repo_root)
    if not rep_file.is_file():
        return TaskCommandResult(
            False,
            ".verify/REPORT.md missing; run ai-guard verify first",
        )
    try:
        report = read_report(repo_root)
    except FrontmatterError as exc:
        return TaskCommandResult(
            False,
            f"invalid .verify/REPORT.md ({exc}); run ai-guard verify first",
        )

    fp = compute_tree_fingerprint(repo_root)
    if report.head != fp.head or report.fingerprint != fp.fingerprint:
        return TaskCommandResult(
            False,
            "fingerprint mismatch: run ai-guard verify before task review",
        )

    bundle = write_review_bundle(repo_root, state, fp.fingerprint)
    delete_review(repo_root)
    updated = replace(state, phase="review")
    save_state(repo_root, updated)

    rel_bundle = normalize_path(bundle.relative_to(repo_root).as_posix())
    return TaskCommandResult(
        passed=True,
        message=f"Wrote {rel_bundle} (phase=review)",
        warnings=_ancestry_warnings(repo_root, state.base),
        state=updated,
    )


def task_resume(repo_root: Path) -> TaskCommandResult:
    """Return from review phase back to execute phase."""
    state = load_state(repo_root)
    if state.phase != "review":
        return TaskCommandResult(
            False,
            f"task resume requires review phase (current: {state.phase})",
        )
    updated = replace(state, phase="execute")
    save_state(repo_root, updated)
    return TaskCommandResult(
        passed=True,
        message=f"Resumed task {updated.task_id} (phase=execute)",
        state=updated,
    )


def task_done(repo_root: Path, *, abort: bool = False) -> TaskCommandResult:
    """Complete the active task and clean .verify/, or --abort to reset state."""
    if abort:
        reset = reset_state(repo_root, preserve_unlocked=True)
        lock_label = "unlocked" if reset.unlocked else "locked"
        return TaskCommandResult(
            passed=True,
            message=f"Aborted task; state reset to idle (lock={lock_label})",
            state=reset,
        )

    state = load_state(repo_root)
    if state.phase == "idle":
        return TaskCommandResult(False, "no active task")

    head_sha = get_head_sha(repo_root)
    if not head_sha or not state.base or head_sha == state.base:
        return TaskCommandResult(
            False,
            "no commit since task start; commit changes or run ai-guard task done --abort",
        )

    dirty = list_dirty_paths_vs_head(repo_root, ignore_verify=True)
    if dirty:
        return TaskCommandResult(
            False,
            f"commit or stash remaining changes first ({', '.join(dirty[:5])})",
        )

    _clear_verify_dir(repo_root)
    next_state = TaskState(unlocked=state.unlocked)
    save_state(repo_root, next_state)
    return TaskCommandResult(
        passed=True,
        message=f"Completed task {state.task_id}; phase=idle",
        state=next_state,
    )


def task_status(repo_root: Path) -> TaskCommandResult:
    """Return formatted task state and any branch ancestry warning."""
    state = load_state(repo_root)
    lock_label = "unlocked" if state.unlocked else "locked"
    lines = [
        f"phase: {state.phase}",
        f"lock: {lock_label}",
    ]
    if state.phase != "idle":
        lines.extend(
            [
                f"task_id: {state.task_id}",
                f"tier: {state.tier}",
                f"spec: {state.spec or 'none'}",
                f"base: {state.base or 'none'}",
                f"executor: {state.executor or 'none'}",
                f"started: {state.started or 'none'}",
            ]
        )

    warnings = _ancestry_warnings(repo_root, state.base) if state.phase != "idle" else ()
    return TaskCommandResult(
        passed=True,
        message="\n".join(lines),
        warnings=warnings,
        state=state,
    )
