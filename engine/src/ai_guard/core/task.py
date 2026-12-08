"""Task lifecycle commands: start, review, resume, done, and status."""

from __future__ import annotations

import re
import shutil
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

from ai_guard.core.fingerprint import compute_tree_fingerprint
from ai_guard.core.frontmatter import FrontmatterError
from ai_guard.core.gitutil import (
    GitError,
    WorktreeInfo,
    add_worktree,
    branch_exists,
    delete_branch,
    get_head_sha,
    get_main_repo_root,
    is_ancestor,
    is_linked_worktree,
    list_dirty_paths_vs_head,
    list_worktrees,
    remove_worktree,
)
from ai_guard.core.globs import normalize_path
from ai_guard.core.lock import lock_repo, unlock_repo
from ai_guard.core.policy import Policy, PolicyError, load_policy
from ai_guard.core.review import delete_review, write_review_bundle
from ai_guard.core.spec_gate import SpecError, load_spec
from ai_guard.core.state import StateError, TaskState, load_state, reset_state, save_state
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


def _clear_verify_dir(repo_root: Path, *, remove_dir: bool = False) -> None:
    verify_dir = repo_root / ".verify"
    if not verify_dir.is_dir():
        return
    for entry in verify_dir.iterdir():
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry)
        else:
            entry.unlink()
    if remove_dir:
        try:
            verify_dir.rmdir()
        except OSError:
            pass


def _worktrees_container(main_root: Path) -> Path:
    resolved = main_root.resolve()
    return resolved.parent / f"{resolved.name}-worktrees"


def resolve_worktree_allocation(
    main_root: Path,
    base_id: str,
    *,
    branch_prefix: str = "task/",
) -> tuple[str, str, Path]:
    """Allocate a non-colliding task_id, branch name, and sibling worktree path."""
    container = _worktrees_container(main_root)
    candidate_id = base_id
    counter = 2
    while (
        branch_exists(main_root, f"{branch_prefix}{candidate_id}")
        or (container / candidate_id).exists()
    ):
        candidate_id = f"{base_id}-{counter}"
        counter += 1
    return candidate_id, f"{branch_prefix}{candidate_id}", container / candidate_id


def _try_remove_empty_container(wt_path: Path, main_root: Path) -> None:
    container = _worktrees_container(main_root).resolve()
    if wt_path.resolve().parent == container:
        try:
            container.rmdir()
        except OSError:
            pass


def _is_cwd_inside(target_root: Path, cwd: Path | None) -> bool:
    if cwd is None:
        return False
    try:
        return cwd.resolve().is_relative_to(target_root.resolve())
    except OSError:
        return False


def _policy_for_unlock(target_root: Path, policy: Policy | None) -> Policy:
    if (target_root / ".blueprint.json").is_file():
        try:
            return load_policy(target_root)
        except PolicyError:
            if policy is not None:
                return policy
            raise
    if policy is not None:
        return policy
    return load_policy(target_root)


def _resolve_worktree_target(
    repo_root: Path,
    target: str,
    *,
    cwd: Path | None = None,
) -> tuple[Path | None, str | None]:
    worktrees = list_worktrees(repo_root)
    linked = worktrees[1:]
    if not linked:
        return (
            None,
            f"worktree not found: {target}; fix: run 'git worktree list' to see active worktrees",
        )

    main_root = worktrees[0].path
    container = _worktrees_container(main_root)
    raw = Path(target)
    direct_path = (
        raw.resolve()
        if raw.is_absolute()
        else ((cwd or Path.cwd()) / raw).resolve()
    )
    container_path = (container / target).resolve()

    matches: list[WorktreeInfo] = []
    for wt in linked:
        wt_resolved = wt.path.resolve()
        matched = wt_resolved == direct_path or wt_resolved == container_path
        if not matched:
            try:
                wt_state = load_state(wt_resolved)
                if wt_state.task_id == target:
                    matched = True
            except (StateError, GitError, OSError):
                pass
        if not matched and wt.branch is not None:
            if wt.branch in (target, f"task/{target}"):
                matched = True
        if matched:
            matches.append(wt)

    if not matches:
        return (
            None,
            f"worktree not found: {target}; fix: run 'git worktree list' to see active worktrees",
        )
    if len(matches) > 1:
        matched_paths = ", ".join(str(m.path) for m in matches)
        return (
            None,
            f"ambiguous worktree target {target!r} (matched: {matched_paths}); fix: pass an explicit worktree path",
        )
    return matches[0].path.resolve(), None


def task_start(
    repo_root: Path,
    policy: Policy,
    *,
    spec_path: str | None = None,
    micro: bool = False,
    executor: str | None = None,
    worktree: bool = False,
    cwd: Path | None = None,
    now: datetime | None = None,
) -> TaskCommandResult:
    """Enter execute phase for a Tier 2 approved spec or Tier 1 micro task."""
    if bool(spec_path) == bool(micro):
        return TaskCommandResult(
            False,
            "specify exactly one of SPEC or --micro; fix: run 'ai-guard task start <spec>' or 'ai-guard task start --micro'",
        )

    head_sha = get_head_sha(repo_root)
    if head_sha is None:
        return TaskCommandResult(
            False,
            "initial commit required; fix: run 'git add -A && git commit -m \"initial\"' first",
        )

    if worktree:
        if is_linked_worktree(repo_root):
            main_root = get_main_repo_root(repo_root)
            return TaskCommandResult(
                False,
                f'cannot use --worktree inside a linked worktree; fix: run \'ai-guard task start ... --worktree\' from main checkout "{main_root}"',
            )
    else:
        current = load_state(repo_root)
        if current.phase != "idle":
            return TaskCommandResult(
                False,
                f"task already active ({current.task_id}, phase={current.phase}); fix: run 'ai-guard task done' or 'ai-guard task done --abort'",
            )

    dirty = list_dirty_paths_vs_head(repo_root, ignore_verify=True)
    if dirty:
        return TaskCommandResult(
            False,
            f"commit or stash first ({', '.join(dirty[:5])}); fix: run 'git status' and commit or stash changes before 'ai-guard task start'",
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
                f"{spec_rel}: spec status is {spec.status} (must be APPROVED); fix: set 'status: APPROVED' in {spec_rel} and commit it",
            )
        tier = 2
        spec_sha = spec.sha256
        slug = Path(spec_rel).stem

    dt = now if now is not None else datetime.now().astimezone()
    base_id = generate_task_id(slug, now=dt)
    started = dt.isoformat(timespec="seconds")

    if not worktree:
        lock_res = lock_repo(repo_root, policy)
        next_state = TaskState(
            schema=1,
            phase="execute",
            task_id=base_id,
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
            message=f"Started task {base_id} (tier {tier}, base {head_sha[:12]})",
            warnings=lock_res.warnings,
            state=next_state,
        )

    main_root = repo_root.resolve()
    task_id, branch, wt_path = resolve_worktree_allocation(main_root, base_id)
    wt_root = add_worktree(main_root, wt_path, branch, head_sha)
    try:
        lock_res = lock_repo(wt_root, policy)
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
            worktree=True,
            worktree_branch=branch,
        )
        save_state(wt_root, next_state)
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

    lines = [
        f"Started task {task_id} in worktree (tier {tier}, base {head_sha[:12]}, branch {branch})",
        f"worktree: {wt_root}",
        f'next: cd "{wt_root}"',
    ]
    if "typescript" in policy.stacks and not (wt_root / "node_modules").exists():
        lines.append("note: run 'npm install' inside the worktree before 'ai-guard verify'")
    return TaskCommandResult(
        passed=True,
        message="\n".join(lines),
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


def _abort_task(
    target_root: Path,
    *,
    policy: Policy | None,
    cwd: Path | None,
) -> TaskCommandResult:
    try:
        prev_state: TaskState | None = load_state(target_root)
    except StateError:
        prev_state = None

    reset = reset_state(target_root, preserve_unlocked=True)
    if (
        prev_state is None
        or not prev_state.worktree
        or not is_linked_worktree(target_root)
    ):
        lock_label = "unlocked" if reset.unlocked else "locked"
        return TaskCommandResult(
            passed=True,
            message=f"Aborted task; state reset to idle (lock={lock_label})",
            state=reset,
        )

    main_root = get_main_repo_root(target_root)
    branch = prev_state.worktree_branch
    dirty = list_dirty_paths_vs_head(target_root, ignore_verify=True)
    head_sha = get_head_sha(target_root)
    has_commits = bool(head_sha and prev_state.base and head_sha != prev_state.base)
    unknown_base = not head_sha or not prev_state.base

    if dirty or has_commits or unknown_base:
        reasons: list[str] = []
        if dirty:
            reasons.append("uncommitted changes")
        if has_commits:
            reasons.append("commits since base")
        if unknown_base and not has_commits:
            reasons.append("unknown task base")
        reason_text = " and ".join(reasons)
        branch_hint = f" && git branch -D {branch}" if branch else ""
        warning = (
            f"warning: kept worktree {target_root} and branch {branch or '(none)'} due to {reason_text}; "
            f'fix: inspect worktree or run \'cd "{target_root}" && ai-guard unlock && cd "{main_root}" && git worktree remove --force "{target_root}"{branch_hint}\''
        )
        lock_label = "unlocked" if reset.unlocked else "locked"
        return TaskCommandResult(
            passed=True,
            message=f"Aborted task; state reset to idle (lock={lock_label}); worktree and branch kept",
            warnings=(warning,),
            state=reset,
        )

    cwd_was_inside = _is_cwd_inside(target_root, cwd)
    _clear_verify_dir(target_root, remove_dir=True)
    unlock_repo(target_root, _policy_for_unlock(target_root, policy))
    next_state = TaskState(unlocked=True)
    save_state(target_root, next_state)

    warnings: list[str] = []
    try:
        remove_worktree(main_root, target_root)
    except GitError as exc:
        branch_cmd = f" && git branch -d {branch}" if branch else ""
        warnings.append(
            f"warning: task aborted and unlocked, but could not remove worktree ({exc}); "
            f'fix: run \'cd "{main_root}" && git worktree remove "{target_root}"{branch_cmd}\' (or close processes using that directory)'
        )
        return TaskCommandResult(
            passed=True,
            message="Aborted task; state reset to idle (lock=unlocked)",
            warnings=tuple(warnings),
            state=next_state,
        )

    _try_remove_empty_container(target_root, main_root)
    if cwd_was_inside:
        warnings.append(
            f'warning: current shell directory was removed; fix: run \'cd "{main_root}"\''
        )

    branch_note = "no branch deleted"
    if branch:
        try:
            delete_branch(main_root, branch)
            branch_note = f"deleted branch {branch}"
        except GitError as exc:
            warnings.append(
                f"warning: removed worktree but could not delete branch {branch} ({exc}); "
                f"fix: run 'git branch -d {branch}'"
            )
            branch_note = f"kept branch {branch}"

    return TaskCommandResult(
        passed=True,
        message=f"Aborted task; removed worktree {target_root} ({branch_note})",
        warnings=tuple(warnings),
        state=next_state,
    )


def task_done(
    repo_root: Path,
    *,
    abort: bool = False,
    worktree_target: str | None = None,
    policy: Policy | None = None,
    cwd: Path | None = None,
) -> TaskCommandResult:
    """Complete the active task and clean .verify/, or --abort to reset state."""
    if worktree_target is not None:
        resolved_target, err = _resolve_worktree_target(
            repo_root, worktree_target, cwd=cwd
        )
        if resolved_target is None:
            return TaskCommandResult(False, err or f"worktree not found: {worktree_target}")
        target_root = resolved_target
        try:
            target_state = load_state(target_root)
        except StateError:
            if not abort:
                raise
        else:
            if not target_state.worktree:
                return TaskCommandResult(
                    False,
                    f"worktree {target_root} is not managed by ai-guard; fix: run 'ai-guard task done' inside that worktree instead",
                )
    else:
        target_root = repo_root.resolve()

    if abort:
        return _abort_task(target_root, policy=policy, cwd=cwd)

    state = load_state(target_root)
    if state.phase == "idle":
        return TaskCommandResult(
            False,
            "no active task; fix: run 'ai-guard task start <spec>' or '--micro' first",
        )

    head_sha = get_head_sha(target_root)
    if not head_sha or not state.base or head_sha == state.base:
        return TaskCommandResult(
            False,
            "no commit since task start; commit changes or run ai-guard task done --abort",
        )

    dirty = list_dirty_paths_vs_head(target_root, ignore_verify=True)
    if dirty:
        return TaskCommandResult(
            False,
            f"commit or stash remaining changes first ({', '.join(dirty[:5])}); fix: commit or stash changes before 'ai-guard task done'",
        )

    if not (state.worktree and is_linked_worktree(target_root)):
        _clear_verify_dir(target_root, remove_dir=False)
        next_state = TaskState(unlocked=state.unlocked)
        save_state(target_root, next_state)
        return TaskCommandResult(
            passed=True,
            message=f"Completed task {state.task_id}; phase=idle",
            state=next_state,
        )

    main_root = get_main_repo_root(target_root)
    cwd_was_inside = _is_cwd_inside(target_root, cwd)
    _clear_verify_dir(target_root, remove_dir=True)
    unlock_repo(target_root, _policy_for_unlock(target_root, policy))
    next_state = TaskState(unlocked=True)
    save_state(target_root, next_state)

    warnings: list[str] = []
    try:
        remove_worktree(main_root, target_root)
    except GitError as exc:
        warnings.append(
            f"warning: completed task and unlocked protected files, but could not remove worktree ({exc}); "
            f'fix: run \'cd "{main_root}" && git worktree remove "{target_root}"\' (or close processes using that directory)'
        )
        return TaskCommandResult(
            passed=True,
            message=f"Completed task {state.task_id}; phase=idle",
            warnings=tuple(warnings),
            state=next_state,
        )

    _try_remove_empty_container(target_root, main_root)
    if cwd_was_inside:
        warnings.append(
            f'warning: current shell directory was removed; fix: run \'cd "{main_root}"\''
        )
    branch_label = state.worktree_branch or "current branch"
    return TaskCommandResult(
        passed=True,
        message=f"Completed task {state.task_id}; removed worktree {target_root} (branch {branch_label} kept for merge/PR)",
        warnings=tuple(warnings),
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
        if state.worktree:
            lines.extend(
                [
                    "worktree: managed",
                    f"branch: {state.worktree_branch or 'none'}",
                ]
            )

    warnings = _ancestry_warnings(repo_root, state.base) if state.phase != "idle" else ()
    return TaskCommandResult(
        passed=True,
        message="\n".join(lines),
        warnings=warnings,
        state=state,
    )
