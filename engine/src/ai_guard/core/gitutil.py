"""Git subprocess helpers and repo-root discovery."""

from __future__ import annotations

import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Literal

from ai_guard.core.globs import normalize_path

EMPTY_TREE_SHA = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"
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
) -> subprocess.CompletedProcess[str]:
    """Run a git subcommand with core.quotePath=false."""
    cmd = ["git", "-c", "core.quotePath=false", *args]
    try:
        result = subprocess.run(
            cmd,
            cwd=cwd,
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
