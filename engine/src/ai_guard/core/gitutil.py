"""Git subprocess helpers and repo-root discovery."""

from __future__ import annotations

import subprocess
from collections.abc import Sequence
from pathlib import Path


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
