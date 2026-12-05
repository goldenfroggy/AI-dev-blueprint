"""Minimal task and lock state persistence in <git-dir>/ai-guard/state.json."""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Literal

from ai_guard.core.gitutil import get_git_dir

STATE_SCHEMA_VERSION = 1
VALID_PHASES: frozenset[str] = frozenset({"idle", "execute", "review"})
Phase = Literal["idle", "execute", "review"]
_CORRUPT_HINT = " (run 'ai-guard task done --abort' to reset)"

_OPTIONAL_STR_FIELDS: tuple[str, ...] = (
    "task_id",
    "spec",
    "spec_sha256",
    "base",
    "executor",
    "started",
    "worktree_branch",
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


def save_state(repo_root: Path, state: TaskState) -> Path:
    """Atomically write TaskState to state.json and return its path."""
    import tempfile

    path = state_path(repo_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(asdict(state), indent=2) + "\n"

    tmp_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix="state-",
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
