"""Minimal task and lock state persistence in <git-dir>/ai-guard/state.json."""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from ai_guard.core.gitutil import get_git_common_dir, get_git_dir
from ai_guard.core.globs import normalize_path

STATE_SCHEMA_VERSION = 1
AUTO_STATE_SCHEMA_VERSION = 1
VALID_PHASES: frozenset[str] = frozenset({"idle", "execute", "review"})
Phase = Literal["idle", "execute", "review"]
AutoTaskStatus = Literal["pending", "in_progress", "done", "stuck", "needs_human"]
VALID_AUTO_TASK_STATUSES: frozenset[str] = frozenset(
    {"pending", "in_progress", "done", "stuck", "needs_human"}
)
_CORRUPT_HINT = " (run 'ai-guard task done --abort' to reset)"
_AUTO_CORRUPT_HINT = " (fix: run 'ai-guard auto stop' or remove auto-state.json)"

_OPTIONAL_STR_FIELDS: tuple[str, ...] = (
    "task_id",
    "spec",
    "spec_sha256",
    "base",
    "executor",
    "started",
    "worktree_branch",
)
_AUTO_STR_FIELDS: tuple[str, ...] = (
    "stop_reason",
    "run_id",
    "run_started",
    "executor",
    "active_task_id",
    "active_spec",
    "active_worktree",
    "active_branch",
)
_AUTO_TASK_STR_FIELDS: tuple[str, ...] = (
    "task_id",
    "branch",
    "worktree",
    "started",
    "updated",
    "pr_url",
    "issue_url",
    "reason",
)


class StateError(ValueError):
    """Raised when state.json cannot be read, parsed, or validated."""


@dataclass(frozen=True, slots=True)
class TaskState:
    """Validated state stored in <git-dir>/ai-guard/state.json."""

    schema: int = STATE_SCHEMA_VERSION
    phase: Phase = "idle"
    task_id: str | None = None
    tier: int | None = None
    spec: str | None = None
    spec_sha256: str | None = None
    base: str | None = None
    executor: str | None = None
    unlocked: bool = False
    started: str | None = None
    worktree: bool = False
    worktree_branch: str | None = None
    auto: bool = False


@dataclass(frozen=True, slots=True)
class AutoTaskRecord:
    """Per-spec autonomous execution record stored inside auto-state.json."""

    status: AutoTaskStatus = "pending"
    task_id: str | None = None
    branch: str | None = None
    worktree: str | None = None
    started: str | None = None
    updated: str | None = None
    iterations: int = 0
    consecutive_failures: int = 0
    tokens_reported: int | None = None
    pr_url: str | None = None
    issue_url: str | None = None
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class AutoState:
    """Cross-worktree autonomous session state in <git-common-dir>/ai-guard/auto-state.json."""

    schema: int = AUTO_STATE_SCHEMA_VERSION
    active: bool = False
    stopped: bool = False
    stop_reason: str | None = None
    run_id: str | None = None
    run_started: str | None = None
    executor: str | None = None
    run_tasks_completed: int = 0
    run_consecutive_failures: int = 0
    active_task_id: str | None = None
    active_spec: str | None = None
    active_worktree: str | None = None
    active_branch: str | None = None
    tasks: dict[str, AutoTaskRecord] = field(default_factory=dict)


def _is_strict_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def state_path(repo_root: Path) -> Path:
    """Return the path to ai-guard/state.json inside the repo git directory."""
    return get_git_dir(repo_root) / "ai-guard" / "state.json"


def _parse_state(data: object, *, source: Path) -> TaskState:
    if not isinstance(data, dict):
        raise StateError(f"{source}: top-level value must be a JSON object{_CORRUPT_HINT}")

    schema = data.get("schema")
    if not _is_strict_int(schema) or schema != STATE_SCHEMA_VERSION:
        raise StateError(
            f"{source}: unsupported state schema {schema!r} (expected {STATE_SCHEMA_VERSION}){_CORRUPT_HINT}"
        )

    phase = data.get("phase")
    if not isinstance(phase, str) or phase not in VALID_PHASES:
        raise StateError(f"{source}: invalid phase {phase!r}{_CORRUPT_HINT}")

    unlocked = data.get("unlocked", False)
    if not isinstance(unlocked, bool):
        raise StateError(f"{source}: 'unlocked' must be a boolean{_CORRUPT_HINT}")

    worktree = data.get("worktree", False)
    if not isinstance(worktree, bool):
        raise StateError(f"{source}: 'worktree' must be a boolean{_CORRUPT_HINT}")

    auto = data.get("auto", False)
    if not isinstance(auto, bool):
        raise StateError(f"{source}: 'auto' must be a boolean{_CORRUPT_HINT}")

    tier = data.get("tier")
    if tier is not None and not _is_strict_int(tier):
        raise StateError(f"{source}: 'tier' must be an integer or null{_CORRUPT_HINT}")

    str_values: dict[str, str | None] = {}
    for field in _OPTIONAL_STR_FIELDS:
        val = data.get(field)
        if val is not None and not isinstance(val, str):
            raise StateError(f"{source}: {field!r} must be a string or null{_CORRUPT_HINT}")
        str_values[field] = val

    return TaskState(
        schema=schema,
        phase=phase,  # type: ignore[arg-type]
        task_id=str_values["task_id"],
        tier=tier,
        spec=str_values["spec"],
        spec_sha256=str_values["spec_sha256"],
        base=str_values["base"],
        executor=str_values["executor"],
        unlocked=unlocked,
        started=str_values["started"],
        worktree=worktree,
        worktree_branch=str_values["worktree_branch"],
        auto=auto,
    )


def load_state(repo_root: Path) -> TaskState:
    """Load TaskState from state.json, returning idle/locked defaults if missing."""
    path = state_path(repo_root)
    if not path.exists():
        return TaskState()

    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise StateError(f"Unable to read {path}: {exc}{_CORRUPT_HINT}") from exc

    try:
        raw_data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise StateError(
            f"{path}: invalid JSON at line {exc.lineno}, column {exc.colno}: {exc.msg}{_CORRUPT_HINT}"
        ) from exc

    return _parse_state(raw_data, source=path)


def _atomic_write_text(path: Path, payload: str, *, prefix: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=prefix,
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_name = handle.name
            handle.write(payload)
        os.replace(tmp_name, path)
    except OSError as exc:
        if tmp_name is not None:
            try:
                Path(tmp_name).unlink(missing_ok=True)
            except OSError:
                pass
        raise StateError(f"Unable to write {path}: {exc}") from exc
    return path


def save_state(repo_root: Path, state: TaskState) -> Path:
    """Atomically write TaskState to state.json and return its path."""
    path = state_path(repo_root)
    payload = json.dumps(asdict(state), indent=2) + "\n"
    return _atomic_write_text(path, payload, prefix="state-")


def set_unlocked(repo_root: Path, unlocked: bool) -> TaskState:
    """Update only the unlocked flag in state.json while preserving task fields."""
    current = load_state(repo_root)
    updated = replace(current, unlocked=unlocked)
    save_state(repo_root, updated)
    return updated


def reset_state(repo_root: Path, *, preserve_unlocked: bool = True) -> TaskState:
    """Reset state.json to idle, tolerating corrupt JSON/schema."""
    unlocked = False
    if preserve_unlocked:
        try:
            unlocked = load_state(repo_root).unlocked
        except StateError:
            unlocked = False
    reset = TaskState(unlocked=unlocked)
    save_state(repo_root, reset)
    return reset


def auto_state_path(repo_root: Path) -> Path:
    """Return the path to ai-guard/auto-state.json inside the git common directory."""
    return get_git_common_dir(repo_root) / "ai-guard" / "auto-state.json"


def auto_stop_path(repo_root: Path) -> Path:
    """Return the path to ai-guard/AUTO_STOP inside the git common directory."""
    return get_git_common_dir(repo_root) / "ai-guard" / "AUTO_STOP"


def auto_state_exists(repo_root: Path) -> bool:
    """Return True if auto-state.json exists in the git common directory."""
    return auto_state_path(repo_root).is_file()


def _require_non_negative_int(
    value: object,
    field_name: str,
    *,
    source: Path,
    hint: str,
) -> int:
    if not _is_strict_int(value) or value < 0:
        raise StateError(f"{source}: {field_name!r} must be a non-negative integer{hint}")
    return value


def _parse_auto_task_record(
    spec_key: object,
    raw: object,
    *,
    source: Path,
) -> tuple[str, AutoTaskRecord]:
    if not isinstance(spec_key, str) or not spec_key.strip():
        raise StateError(
            f"{source}: 'tasks' keys must be non-empty spec path strings{_AUTO_CORRUPT_HINT}"
        )
    norm_key = normalize_path(spec_key)
    if not norm_key:
        raise StateError(
            f"{source}: 'tasks' key {spec_key!r} is empty after normalization{_AUTO_CORRUPT_HINT}"
        )
    if not isinstance(raw, dict):
        raise StateError(
            f"{source}: 'tasks[{norm_key!r}]' must be a JSON object{_AUTO_CORRUPT_HINT}"
        )

    status = raw.get("status")
    if not isinstance(status, str) or status not in VALID_AUTO_TASK_STATUSES:
        raise StateError(
            f"{source}: 'tasks[{norm_key!r}].status' invalid ({status!r}){_AUTO_CORRUPT_HINT}"
        )

    str_values: dict[str, str | None] = {}
    for field_name in _AUTO_TASK_STR_FIELDS:
        val = raw.get(field_name)
        if val is not None and not isinstance(val, str):
            raise StateError(
                f"{source}: 'tasks[{norm_key!r}].{field_name}' must be a string or null{_AUTO_CORRUPT_HINT}"
            )
        str_values[field_name] = val

    iterations = _require_non_negative_int(
        raw.get("iterations", 0),
        f"tasks[{norm_key!r}].iterations",
        source=source,
        hint=_AUTO_CORRUPT_HINT,
    )
    consecutive_failures = _require_non_negative_int(
        raw.get("consecutive_failures", 0),
        f"tasks[{norm_key!r}].consecutive_failures",
        source=source,
        hint=_AUTO_CORRUPT_HINT,
    )
    raw_tokens = raw.get("tokens_reported")
    if raw_tokens is None:
        tokens_reported: int | None = None
    else:
        tokens_reported = _require_non_negative_int(
            raw_tokens,
            f"tasks[{norm_key!r}].tokens_reported",
            source=source,
            hint=_AUTO_CORRUPT_HINT,
        )

    return norm_key, AutoTaskRecord(
        status=status,  # type: ignore[arg-type]
        task_id=str_values["task_id"],
        branch=str_values["branch"],
        worktree=str_values["worktree"],
        started=str_values["started"],
        updated=str_values["updated"],
        iterations=iterations,
        consecutive_failures=consecutive_failures,
        tokens_reported=tokens_reported,
        pr_url=str_values["pr_url"],
        issue_url=str_values["issue_url"],
        reason=str_values["reason"],
    )


def _parse_auto_state(data: object, *, source: Path) -> AutoState:
    if not isinstance(data, dict):
        raise StateError(
            f"{source}: top-level value must be a JSON object{_AUTO_CORRUPT_HINT}"
        )

    schema = data.get("schema")
    if not _is_strict_int(schema) or schema != AUTO_STATE_SCHEMA_VERSION:
        raise StateError(
            f"{source}: unsupported auto-state schema {schema!r} (expected {AUTO_STATE_SCHEMA_VERSION}){_AUTO_CORRUPT_HINT}"
        )

    active = data.get("active", False)
    if not isinstance(active, bool):
        raise StateError(f"{source}: 'active' must be a boolean{_AUTO_CORRUPT_HINT}")

    stopped = data.get("stopped", False)
    if not isinstance(stopped, bool):
        raise StateError(f"{source}: 'stopped' must be a boolean{_AUTO_CORRUPT_HINT}")

    run_tasks_completed = _require_non_negative_int(
        data.get("run_tasks_completed", 0),
        "run_tasks_completed",
        source=source,
        hint=_AUTO_CORRUPT_HINT,
    )
    run_consecutive_failures = _require_non_negative_int(
        data.get("run_consecutive_failures", 0),
        "run_consecutive_failures",
        source=source,
        hint=_AUTO_CORRUPT_HINT,
    )

    str_values: dict[str, str | None] = {}
    for field_name in _AUTO_STR_FIELDS:
        val = data.get(field_name)
        if val is not None and not isinstance(val, str):
            raise StateError(
                f"{source}: {field_name!r} must be a string or null{_AUTO_CORRUPT_HINT}"
            )
        str_values[field_name] = val

    raw_tasks = data.get("tasks", {})
    if not isinstance(raw_tasks, dict):
        raise StateError(f"{source}: 'tasks' must be a JSON object{_AUTO_CORRUPT_HINT}")
    tasks: dict[str, AutoTaskRecord] = {}
    for raw_key, raw_record in raw_tasks.items():
        norm_key, record = _parse_auto_task_record(raw_key, raw_record, source=source)
        tasks[norm_key] = record

    return AutoState(
        schema=schema,
        active=active,
        stopped=stopped,
        stop_reason=str_values["stop_reason"],
        run_id=str_values["run_id"],
        run_started=str_values["run_started"],
        executor=str_values["executor"],
        run_tasks_completed=run_tasks_completed,
        run_consecutive_failures=run_consecutive_failures,
        active_task_id=str_values["active_task_id"],
        active_spec=str_values["active_spec"],
        active_worktree=str_values["active_worktree"],
        active_branch=str_values["active_branch"],
        tasks=tasks,
    )


def load_auto_state(repo_root: Path) -> AutoState:
    """Load AutoState from auto-state.json, returning defaults if missing."""
    path = auto_state_path(repo_root)
    if not path.exists():
        return AutoState()

    try:
        raw_text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise StateError(f"Unable to read {path}: {exc}{_AUTO_CORRUPT_HINT}") from exc

    try:
        raw_data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise StateError(
            f"{path}: invalid JSON at line {exc.lineno}, column {exc.colno}: {exc.msg}{_AUTO_CORRUPT_HINT}"
        ) from exc

    return _parse_auto_state(raw_data, source=path)


def save_auto_state(repo_root: Path, state: AutoState) -> Path:
    """Atomically write AutoState to auto-state.json and return its path."""
    path = auto_state_path(repo_root)
    payload = json.dumps(asdict(state), indent=2) + "\n"
    return _atomic_write_text(path, payload, prefix="auto-state-")


def is_auto_stop_set(repo_root: Path) -> bool:
    """Return True if the AUTO_STOP kill-switch sentinel exists."""
    return auto_stop_path(repo_root).exists()


def read_auto_stop_reason(repo_root: Path) -> str | None:
    """Read AUTO_STOP sentinel content, or return None if absent."""
    path = auto_stop_path(repo_root)
    if not path.exists():
        return None
    try:
        text = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError as exc:
        raise StateError(f"Unable to read {path}: {exc}") from exc
    return text or None


def write_auto_stop(
    repo_root: Path,
    reason: str,
    *,
    timestamp: str | None = None,
) -> Path:
    """Atomically write the AUTO_STOP kill-switch sentinel file."""
    ts = timestamp if timestamp is not None else datetime.now(timezone.utc).isoformat(timespec="seconds")
    cleaned = reason.strip() or "stopped by user"
    payload = f"{ts} {cleaned}\n"
    return _atomic_write_text(auto_stop_path(repo_root), payload, prefix="auto-stop-")


def clear_auto_stop(repo_root: Path) -> bool:
    """Remove the AUTO_STOP sentinel if present; return True when removed."""
    path = auto_stop_path(repo_root)
    if not path.exists():
        return False
    try:
        path.unlink()
    except OSError as exc:
        raise StateError(f"Unable to remove {path}: {exc}") from exc
    return True
