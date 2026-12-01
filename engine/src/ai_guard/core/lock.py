"""OS read-only lock, unlock, status, and WSL/root environment warnings."""

from __future__ import annotations

import os
import stat
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from ai_guard.core.guardrails import (
    expand_protected_files,
    get_adapter_protected_paths,
    get_protected_patterns,
)
from ai_guard.core.policy import Policy
from ai_guard.core.state import TaskState, load_state, set_unlocked

_DEFAULT_PROC_VERSION = Path("/proc/version")
_DEFAULT_PROC_MOUNTS = Path("/proc/mounts")

WSL_METADATA_WARNING = (
    "warning: WSL /mnt/ mount lacks 'metadata' option; "
    'add [automount] -> options = "metadata" to /etc/wsl.conf, '
    "then run `wsl --shutdown`"
)
ROOT_PERMISSION_WARNING = (
    "warning: running as root (euid=0); root ignores read-only permissions"
)


@dataclass(frozen=True, slots=True)
class LockResult:
    """Result of applying the OS read-only lock to protected files."""

    locked_files: tuple[str, ...]
    unmatched_patterns: tuple[str, ...]
    still_writable: tuple[str, ...]
    warnings: tuple[str, ...]
    state: TaskState


@dataclass(frozen=True, slots=True)
class UnlockResult:
    """Result of removing the OS read-only lock from protected files."""

    unlocked_files: tuple[str, ...]
    unmatched_patterns: tuple[str, ...]
    state: TaskState


@dataclass(frozen=True, slots=True)
class ProtectedFileStatus:
    """Lock status for a single protected file."""

    path: str
    writable: bool
    expected_writable: bool


@dataclass(frozen=True, slots=True)
class RepoStatus:
    """Combined task phase, protected file lock status, and environment warnings."""

    state: TaskState
    files: tuple[ProtectedFileStatus, ...]
    unmatched_patterns: tuple[str, ...]
    warnings: tuple[str, ...]
    windows_hint: bool


def is_file_writable(path: Path, *, is_windows: bool | None = None) -> bool:
    """Return True if path has write permission bits according to platform semantics."""
    windows = (os.name == "nt") if is_windows is None else is_windows
    mode = stat.S_IMODE(path.stat().st_mode)
    if windows:
        return bool(mode & stat.S_IWRITE)
    return bool(mode & 0o222)


def _mount_has_metadata(repo_posix: str, mounts_text: str) -> bool:
    best_mount: str | None = None
    best_options: set[str] = set()

    for raw_line in mounts_text.splitlines():
        parts = raw_line.split()
        if len(parts) < 4:
            continue
        mountpoint = parts[1].replace("\\040", " ")
        if mountpoint == "/":
            matches = True
        else:
            prefix = mountpoint.rstrip("/")
            matches = repo_posix == prefix or repo_posix.startswith(prefix + "/")
        if not matches:
            continue
        if best_mount is None or len(mountpoint) > len(best_mount):
            best_mount = mountpoint
            best_options = set(parts[3].split(","))

    return best_mount is not None and "metadata" in best_options


def detect_environment_warnings(
    repo_root: Path,
    *,
    proc_version_path: Path = _DEFAULT_PROC_VERSION,
    proc_mounts_path: Path = _DEFAULT_PROC_MOUNTS,
    euid: int | None = None,
) -> tuple[str, ...]:
    """Detect WSL drvfs-without-metadata and root-user conditions."""
    warnings: list[str] = []

    try:
        version_text = proc_version_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        version_text = ""

    if "microsoft" in version_text.lower():
        repo_posix = repo_root.as_posix().replace("\\", "/")
        if repo_posix == "/mnt" or repo_posix.startswith("/mnt/"):
            try:
                mounts_text = proc_mounts_path.read_text(
                    encoding="utf-8", errors="replace"
                )
            except OSError:
                mounts_text = ""
            if not _mount_has_metadata(repo_posix, mounts_text):
                warnings.append(WSL_METADATA_WARNING)

    effective_uid = (
        euid
        if euid is not None
        else (os.geteuid() if hasattr(os, "geteuid") else None)
    )
    if effective_uid == 0:
        warnings.append(ROOT_PERMISSION_WARNING)

    return tuple(warnings)


def lock_repo(
    repo_root: Path,
    policy: Policy,
    *,
    extra_protected: Sequence[str] = (),
    is_windows: bool | None = None,
    proc_version_path: Path = _DEFAULT_PROC_VERSION,
    proc_mounts_path: Path = _DEFAULT_PROC_MOUNTS,
    euid: int | None = None,
) -> LockResult:
    """Apply OS read-only permissions to protected files and mark state locked."""
    windows = (os.name == "nt") if is_windows is None else is_windows
    matched, unmatched = expand_protected_files(
        repo_root,
        get_protected_patterns(policy, extra_protected=extra_protected),
        extra_files=get_adapter_protected_paths(policy, extra_protected),
    )

    still_writable: list[str] = []
    for rel in matched:
        full = repo_root / rel
        if windows:
            os.chmod(full, stat.S_IREAD)
        else:
            mode = stat.S_IMODE(full.stat().st_mode)
            os.chmod(full, mode & ~0o222)
        if is_file_writable(full, is_windows=windows):
            still_writable.append(rel)

    state = set_unlocked(repo_root, False)
    env_warnings = detect_environment_warnings(
        repo_root,
        proc_version_path=proc_version_path,
        proc_mounts_path=proc_mounts_path,
        euid=euid,
    )

    warnings: list[str] = []
    if still_writable:
        warnings.append(
            f"warning: filesystem ignores permissions ({', '.join(still_writable)})"
        )
    warnings.extend(env_warnings)

    return LockResult(
        locked_files=matched,
        unmatched_patterns=unmatched,
        still_writable=tuple(still_writable),
        warnings=tuple(warnings),
        state=state,
    )


def unlock_repo(
    repo_root: Path,
    policy: Policy,
    *,
    extra_protected: Sequence[str] = (),
    is_windows: bool | None = None,
) -> UnlockResult:
    """Restore write permissions on protected files and mark state unlocked."""
    windows = (os.name == "nt") if is_windows is None else is_windows
    matched, unmatched = expand_protected_files(
        repo_root,
        get_protected_patterns(policy, extra_protected=extra_protected),
        extra_files=get_adapter_protected_paths(policy, extra_protected),
    )

    for rel in matched:
        full = repo_root / rel
        if windows:
            os.chmod(full, stat.S_IREAD | stat.S_IWRITE)
        else:
            mode = stat.S_IMODE(full.stat().st_mode)
            os.chmod(full, mode | 0o200)

    state = set_unlocked(repo_root, True)
    return UnlockResult(
        unlocked_files=matched,
        unmatched_patterns=unmatched,
        state=state,
    )


def get_lock_status(
    repo_root: Path,
    policy: Policy,
    *,
    extra_protected: Sequence[str] = (),
    is_windows: bool | None = None,
    proc_version_path: Path = _DEFAULT_PROC_VERSION,
    proc_mounts_path: Path = _DEFAULT_PROC_MOUNTS,
    euid: int | None = None,
) -> RepoStatus:
    """Inspect current protected-file permissions, task state, and environment."""
    windows = (os.name == "nt") if is_windows is None else is_windows
    state = load_state(repo_root)
    matched, unmatched = expand_protected_files(
        repo_root,
        get_protected_patterns(policy, extra_protected=extra_protected),
        extra_files=get_adapter_protected_paths(policy, extra_protected),
    )

    files = tuple(
        ProtectedFileStatus(
            path=rel,
            writable=is_file_writable(repo_root / rel, is_windows=windows),
            expected_writable=state.unlocked,
        )
        for rel in matched
    )
    warnings = detect_environment_warnings(
        repo_root,
        proc_version_path=proc_version_path,
        proc_mounts_path=proc_mounts_path,
        euid=euid,
    )
    windows_hint = windows and (
        not state.unlocked or any(not item.writable for item in files)
    )

    return RepoStatus(
        state=state,
        files=files,
        unmatched_patterns=unmatched,
        warnings=warnings,
        windows_hint=windows_hint,
    )


def format_lock_result(result: LockResult) -> str:
    """Format LockResult stdout lines."""
    lines = [f"Locked {len(result.locked_files)} protected file(s)."]
    for pattern in result.unmatched_patterns:
        lines.append(f"notice: pattern matched no files: {pattern}")
    return "\n".join(lines)


def format_unlock_result(result: UnlockResult) -> str:
    """Format UnlockResult stdout lines."""
    lines = [f"Unlocked {len(result.unlocked_files)} protected file(s)."]
    for pattern in result.unmatched_patterns:
        lines.append(f"notice: pattern matched no files: {pattern}")
    return "\n".join(lines)


def format_status(status: RepoStatus) -> str:
    """Format RepoStatus stdout lines."""
    lines = [
        f"phase: {status.state.phase}",
        f"lock: {'unlocked' if status.state.unlocked else 'locked'}",
    ]
    for item in status.files:
        lines.append(
            f"{item.path}: writable={str(item.writable).lower()} "
            f"expected={str(item.expected_writable).lower()}"
        )
    for pattern in status.unmatched_patterns:
        lines.append(f"notice: pattern matched no files: {pattern}")
    if status.windows_hint:
        lines.append(
            "hint: Windows git cannot replace read-only files; run ai-guard unlock first"
        )
    return "\n".join(lines)
