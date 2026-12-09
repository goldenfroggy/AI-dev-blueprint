"""Git subprocess helpers and repo-root discovery."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from ai_guard.core.globs import match_glob, normalize_path

EMPTY_TREE_SHA = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
ZERO_SHA = "0" * 40
DIFF_COMMON_ARGS: tuple[str, ...] = (
    "--no-color",
    "--no-ext-diff",
    "--no-renames",
    "-U0",
)


class GitError(RuntimeError):
    """Raised when git is missing or a git invocation fails."""


def run_git(
    args: Sequence[str],
    *,
    cwd: Path | None = None,
    check: bool = True,
    input_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a git subcommand with core.quotePath=false."""
    cmd = ["git", "-c", "core.quotePath=false", *args]
    try:
        result = subprocess.run(
            cmd,
            cwd=cwd,
            input=input_text,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except OSError as exc:
        raise GitError(f"git unavailable: {exc}") from exc

    if check and result.returncode != 0:
        detail = result.stderr.strip() or f"git {' '.join(args)} failed (exit {result.returncode})"
        raise GitError(detail)
    return result


def find_repo_root(cwd: Path | None = None) -> Path:
    """Return the resolved git repository root for cwd."""
    result = run_git(["rev-parse", "--show-toplevel"], cwd=cwd)
    toplevel = result.stdout.strip()
    if not toplevel:
        raise GitError("Not a git repository")
    return Path(toplevel).resolve()


def has_head(repo_root: Path) -> bool:
    """Return True if the repository has a valid HEAD commit."""
    result = run_git(["rev-parse", "--verify", "--quiet", "HEAD"], cwd=repo_root, check=False)
    return result.returncode == 0


def get_head_sha(repo_root: Path) -> str | None:
    """Return the resolved HEAD commit SHA, or None if HEAD does not exist."""
    result = run_git(["rev-parse", "--verify", "--quiet", "HEAD"], cwd=repo_root, check=False)
    if result.returncode != 0:
        return None
    sha = result.stdout.strip()
    return sha or None


def ref_exists(repo_root: Path, ref: str) -> bool:
    """Return True if ref resolves in repo_root."""
    result = run_git(["rev-parse", "--verify", "--quiet", ref], cwd=repo_root, check=False)
    return result.returncode == 0


def list_changed_paths_vs_head(repo_root: Path) -> tuple[str, ...]:
    """Return normalized repo-relative paths changed relative to HEAD (or empty tree)."""
    base = "HEAD" if has_head(repo_root) else EMPTY_TREE_SHA
    result = run_git(
        ["diff", base, "--name-only", "--no-renames", "-z"],
        cwd=repo_root,
    )
    return tuple(
        normalize_path(entry)
        for entry in result.stdout.split("\0")
        if entry
    )


def hash_object_stdin_paths(repo_root: Path, paths: Sequence[str]) -> dict[str, str]:
    """Compute git blob SHAs for repo-relative paths via a single hash-object process."""
    if not paths:
        return {}
    payload = "\n".join(paths) + "\n"
    result = run_git(
        ["hash-object", "--stdin-paths"],
        cwd=repo_root,
        input_text=payload,
    )
    lines = [
        line[:-1] if line.endswith("\r") else line
        for line in result.stdout.splitlines()
        if line
    ]
    if len(lines) != len(paths):
        raise GitError(
            f"git hash-object returned {len(lines)} hashes for {len(paths)} paths"
        )
    return dict(zip(paths, lines))


def git_diff(
    repo_root: Path,
    *,
    mode: Literal["working", "staged", "range"],
    diff_range: str | None = None,
) -> str:
    """Return unified diff text for working, staged, or range mode."""
    if mode == "working":
        base = "HEAD" if has_head(repo_root) else EMPTY_TREE_SHA
        args = ["diff", *DIFF_COMMON_ARGS, base]
    elif mode == "staged":
        args = ["diff", "--cached", *DIFF_COMMON_ARGS]
        if not has_head(repo_root):
            args.append(EMPTY_TREE_SHA)
    elif mode == "range":
        if not diff_range:
            raise ValueError("diff_range is required for range mode")
        args = ["diff", *DIFF_COMMON_ARGS, diff_range]
    else:
        raise ValueError(f"Unknown diff mode: {mode!r}")

    return run_git(args, cwd=repo_root).stdout


def get_git_dir(repo_root: Path) -> Path:
    """Return the resolved git directory for repo_root."""
    if "GIT_DIR" not in os.environ:
        dot_git = repo_root / ".git"
        if dot_git.is_dir():
            return dot_git.resolve()
        if dot_git.is_file():
            try:
                first_line = dot_git.read_text(encoding="utf-8", errors="replace").splitlines()[0].strip()
            except (OSError, IndexError):
                first_line = ""
            if first_line.lower().startswith("gitdir:"):
                raw_target = first_line[7:].strip()
                if raw_target:
                    target = Path(raw_target)
                    if not target.is_absolute():
                        target = repo_root / target
                    if target.is_dir():
                        return target.resolve()

    result = run_git(["rev-parse", "--git-dir"], cwd=repo_root)
    raw = result.stdout.strip()
    if not raw:
        raise GitError("Unable to determine git directory")
    git_dir = Path(raw)
    if not git_dir.is_absolute():
        git_dir = repo_root / git_dir
    return git_dir.resolve()


def get_git_config(repo_root: Path, key: str) -> str | None:
    """Return the value of a git config key, or None if unset."""
    result = run_git(["config", "--get", key], cwd=repo_root, check=False)
    if result.returncode == 0:
        return result.stdout.strip()
    if result.returncode == 1:
        return None
    detail = result.stderr.strip() or f"git config --get {key} failed (exit {result.returncode})"
    raise GitError(detail)


def list_untracked_files(repo_root: Path) -> tuple[str, ...]:
    """Return normalized repo-relative paths of untracked non-ignored files."""
    result = run_git(["ls-files", "--others", "--exclude-standard", "-z"], cwd=repo_root)
    return tuple(
        normalize_path(entry)
        for entry in result.stdout.split("\0")
        if entry
    )


@dataclass(frozen=True, slots=True)
class NumstatEntry:
    """Parsed per-file entry from `git diff --numstat -z`."""

    path: str
    added: int
    deleted: int
    is_binary: bool


def diff_name_status(
    repo_root: Path,
    base: str,
    head: str | None = None,
) -> tuple[tuple[str, str], ...]:
    """Return (status, normalized_path) pairs from `git diff <base> [<head>] --name-status --no-renames -z`."""
    args = ["diff", base]
    if head is not None:
        args.append(head)
    args.extend(["--name-status", "--no-renames", "-z"])
    result = run_git(args, cwd=repo_root)
    tokens = result.stdout.split("\0")
    if tokens and tokens[-1] == "":
        tokens.pop()
    entries: list[tuple[str, str]] = []
    for idx in range(0, len(tokens) - 1, 2):
        status = tokens[idx]
        path = normalize_path(tokens[idx + 1])
        if path:
            entries.append((status, path))
    return tuple(entries)


def diff_numstat(repo_root: Path, base: str) -> tuple[NumstatEntry, ...]:
    """Return NumstatEntry items from `git diff <base> --numstat --no-renames -z`."""
    result = run_git(
        ["diff", base, "--numstat", "--no-renames", "-z"],
        cwd=repo_root,
    )
    entries: list[NumstatEntry] = []
    for record in result.stdout.split("\0"):
        if not record:
            continue
        parts = record.split("\t", 2)
        if len(parts) != 3:
            continue
        added_raw, deleted_raw, path_raw = parts
        is_binary = added_raw == "-" or deleted_raw == "-"
        added = 0 if is_binary else int(added_raw)
        deleted = 0 if is_binary else int(deleted_raw)
        entries.append(
            NumstatEntry(
                path=normalize_path(path_raw),
                added=added,
                deleted=deleted,
                is_binary=is_binary,
            )
        )
    return tuple(entries)


def is_ancestor(repo_root: Path, ancestor: str, descendant: str = "HEAD") -> bool:
    """Return True if ancestor is an ancestor of descendant."""
    result = run_git(
        ["merge-base", "--is-ancestor", ancestor, descendant],
        cwd=repo_root,
        check=False,
    )
    if result.returncode == 0:
        return True
    if result.returncode in (1, 128):
        return False
    detail = result.stderr.strip() or f"git merge-base failed (exit {result.returncode})"
    raise GitError(detail)


def list_unstaged_changed_paths(repo_root: Path) -> tuple[str, ...]:
    """Return normalized repo-relative paths modified in the working tree vs index."""
    result = run_git(["diff", "--name-only", "--no-renames", "-z"], cwd=repo_root)
    return tuple(
        normalize_path(entry)
        for entry in result.stdout.split("\0")
        if entry
    )


def list_staged_changed_paths(repo_root: Path) -> tuple[str, ...]:
    """Return normalized repo-relative paths staged in the index vs HEAD (or empty tree)."""
    args = ["diff", "--cached", "--name-only", "--no-renames", "-z"]
    if not has_head(repo_root):
        args.append(EMPTY_TREE_SHA)
    result = run_git(args, cwd=repo_root)
    return tuple(
        normalize_path(entry)
        for entry in result.stdout.split("\0")
        if entry
    )


def list_dirty_paths_vs_head(
    repo_root: Path,
    *,
    ignore_verify: bool = True,
) -> tuple[str, ...]:
    """Return sorted union of working/staged changes vs HEAD and untracked non-ignored files."""
    paths = (
        set(list_changed_paths_vs_head(repo_root))
        | set(list_staged_changed_paths(repo_root))
        | set(list_untracked_files(repo_root))
    )
    if ignore_verify:
        paths = {p for p in paths if not match_glob(p, ".verify/**")}
    return tuple(sorted(paths))


def git_diff_from_base(repo_root: Path, base: str) -> str:
    """Return unified diff with standard context from base to working tree."""
    return run_git(
        ["diff", "--no-color", "--no-ext-diff", "--no-renames", base],
        cwd=repo_root,
    ).stdout


@dataclass(frozen=True, slots=True)
class WorktreeInfo:
    """Parsed entry from `git worktree list --porcelain`."""

    path: Path
    head: str | None
    branch: str | None
    bare: bool = False


def get_git_common_dir(repo_root: Path) -> Path:
    """Return the resolved git common directory for repo_root."""
    if "GIT_DIR" not in os.environ and "GIT_COMMON_DIR" not in os.environ:
        dot_git = repo_root / ".git"
        if dot_git.is_dir():
            return dot_git.resolve()
        if dot_git.is_file():
            git_dir = get_git_dir(repo_root)
            common_file = git_dir / "commondir"
            if common_file.is_file():
                try:
                    raw_common = common_file.read_text(encoding="utf-8", errors="replace").splitlines()[0].strip()
                except (OSError, IndexError):
                    raw_common = ""
                if raw_common:
                    target = Path(raw_common)
                    if not target.is_absolute():
                        target = git_dir / target
                    if target.is_dir():
                        return target.resolve()

    result = run_git(["rev-parse", "--git-common-dir"], cwd=repo_root)
    raw = result.stdout.strip()
    if not raw:
        raise GitError("Unable to determine git common directory")
    common_dir = Path(raw)
    if not common_dir.is_absolute():
        common_dir = repo_root / common_dir
    return common_dir.resolve()


def is_linked_worktree(repo_root: Path) -> bool:
    """Return True if repo_root is a linked git worktree rather than the main checkout."""
    return get_git_dir(repo_root) != get_git_common_dir(repo_root)


def list_worktrees(repo_root: Path) -> tuple[WorktreeInfo, ...]:
    """Return parsed WorktreeInfo entries from `git worktree list --porcelain`."""
    result = run_git(["worktree", "list", "--porcelain"], cwd=repo_root)
    entries: list[WorktreeInfo] = []
    cur_path: Path | None = None
    cur_head: str | None = None
    cur_branch: str | None = None
    cur_bare = False

    def _flush() -> None:
        nonlocal cur_path, cur_head, cur_branch, cur_bare
        if cur_path is not None:
            entries.append(
                WorktreeInfo(
                    path=cur_path,
                    head=cur_head,
                    branch=cur_branch,
                    bare=cur_bare,
                )
            )
        cur_path = None
        cur_head = None
        cur_branch = None
        cur_bare = False

    for line in result.stdout.splitlines():
        if not line.strip():
            _flush()
            continue
        if line.startswith("worktree "):
            _flush()
            cur_path = Path(line[len("worktree ") :]).resolve()
        elif line.startswith("HEAD "):
            cur_head = line[len("HEAD ") :].strip() or None
        elif line.startswith("branch "):
            ref = line[len("branch ") :].strip()
            if ref.startswith("refs/heads/"):
                cur_branch = ref[len("refs/heads/") :]
            else:
                cur_branch = ref or None
        elif line == "bare":
            cur_bare = True
        elif line == "detached":
            cur_branch = None

    _flush()
    return tuple(entries)


def get_main_repo_root(repo_root: Path) -> Path:
    """Return the main checkout root for repo_root."""
    worktrees = list_worktrees(repo_root)
    if not worktrees:
        raise GitError("Unable to determine main repository root")
    return worktrees[0].path


def branch_exists(repo_root: Path, branch: str) -> bool:
    """Return True if local branch `refs/heads/<branch>` exists."""
    return ref_exists(repo_root, f"refs/heads/{branch}")


def add_worktree(
    repo_root: Path,
    worktree_path: Path,
    branch: str,
    base_sha: str,
) -> Path:
    """Create a linked worktree at worktree_path on a new branch from base_sha."""
    worktree_path.parent.mkdir(parents=True, exist_ok=True)
    run_git(
        ["worktree", "add", "-b", branch, str(worktree_path), base_sha],
        cwd=repo_root,
    )
    return worktree_path.resolve()


def remove_worktree(main_repo_root: Path, worktree_path: Path) -> None:
    """Remove a linked worktree safely without --force."""
    run_git(["worktree", "remove", str(worktree_path)], cwd=main_repo_root)


def delete_branch(repo_root: Path, branch: str) -> None:
    """Delete a local branch safely using `git branch -d` (never -D)."""
    run_git(["branch", "-d", branch], cwd=repo_root)


def resolve_ref(repo_root: Path, ref: str) -> str | None:
    """Return the resolved SHA for ref, or None if it does not resolve."""
    result = run_git(["rev-parse", "--verify", "--quiet", ref], cwd=repo_root, check=False)
    if result.returncode != 0:
        return None
    sha = result.stdout.strip()
    return sha or None


def stage_all_excluding_verify(repo_root: Path) -> None:
    """Stage all working tree changes while keeping .verify/** unstaged."""
    run_git(["add", "-A"], cwd=repo_root)
    staged_verify = [
        p for p in list_staged_changed_paths(repo_root) if match_glob(p, ".verify/**")
    ]
    if not staged_verify:
        return
    if has_head(repo_root):
        run_git(["reset", "-q", "--", *staged_verify], cwd=repo_root)
    else:
        run_git(["rm", "--cached", "-q", "--", *staged_verify], cwd=repo_root)


def fetch_remote_branch(repo_root: Path, remote: str, branch: str) -> str:
    """Fetch remote branch and return its local tracking ref (or FETCH_HEAD)."""
    run_git(["fetch", remote, branch], cwd=repo_root)
    tracking_ref = f"refs/remotes/{remote}/{branch}"
    if ref_exists(repo_root, tracking_ref):
        return f"{remote}/{branch}"
    return "FETCH_HEAD"


def commit_staged(repo_root: Path, message: str, *, amend: bool = False) -> str:
    """Create (or amend) a commit using git hooks (never --no-verify) and return HEAD SHA."""
    args = ["commit", "--amend", "-m", message] if amend else ["commit", "-m", message]
    run_git(args, cwd=repo_root)
    sha = get_head_sha(repo_root)
    if sha is None:
        raise GitError("HEAD is missing after commit")
    return sha


def rebase_onto(repo_root: Path, upstream: str) -> tuple[bool, str]:
    """Rebase current branch onto upstream; abort cleanly and return error detail on conflict."""
    result = run_git(["rebase", upstream], cwd=repo_root, check=False)
    if result.returncode == 0:
        return True, ""
    detail = (
        result.stderr.strip()
        or result.stdout.strip()
        or f"git rebase failed (exit {result.returncode})"
    )
    run_git(["rebase", "--abort"], cwd=repo_root, check=False)
    return False, detail


def get_merge_base(repo_root: Path, ref_a: str, ref_b: str = "HEAD") -> str:
    """Return the merge-base commit SHA between ref_a and ref_b."""
    result = run_git(["merge-base", ref_a, ref_b], cwd=repo_root)
    sha = result.stdout.strip()
    if not sha:
        raise GitError(f"Unable to determine merge-base between {ref_a} and {ref_b}")
    return sha


def list_changed_paths_range(
    repo_root: Path,
    anchor: str,
    head_ref: str = "HEAD",
) -> tuple[str, ...]:
    """Return normalized repo-relative paths changed between anchor and head_ref."""
    result = run_git(
        ["diff", "--name-only", "--no-renames", "-z", anchor, head_ref],
        cwd=repo_root,
    )
    return tuple(
        normalize_path(entry)
        for entry in result.stdout.split("\0")
        if entry
    )


def ls_tree_blobs(
    repo_root: Path,
    tree_ref: str,
    paths: Sequence[str],
) -> dict[str, str]:
    """Return {normalized_path: blob_sha} at tree_ref in a single ls-tree invocation."""
    if not paths:
        return {}
    wanted = {normalize_path(p) for p in paths if normalize_path(p)}
    if not wanted:
        return {}
    result = run_git(["ls-tree", "-r", "-z", tree_ref], cwd=repo_root)
    blobs: dict[str, str] = {}
    for entry in result.stdout.split("\0"):
        if not entry or "\t" not in entry:
            continue
        meta, raw_path = entry.split("\t", 1)
        parts = meta.split()
        if len(parts) < 3:
            continue
        blob_sha = parts[2]
        norm = normalize_path(raw_path)
        if norm in wanted:
            blobs[norm] = blob_sha
    return blobs


def push_branch(repo_root: Path, remote: str, branch: str) -> None:
    """Push a single branch to remote without force or tag flags."""
    cleaned = branch.strip()
    if not cleaned or cleaned.startswith(("-", "+")) or cleaned.startswith("refs/tags/"):
        raise GitError(f"Refusing unsafe branch push target: {branch!r}")
    run_git(["push", remote, cleaned], cwd=repo_root)
