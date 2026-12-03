"""Cursor harness adapter."""

from __future__ import annotations

import json
from typing import Any

from ai_guard.adapters.base import (
    SKILL_SPECS,
    build_skill_files,
    relativize_repo_path,
    resolve_repo_root,
)
from ai_guard.core.events import Decision, Event
from ai_guard.core.policy import Policy

_EDIT_TOOLS = frozenset({"Write", "StrReplace", "Edit", "MultiEdit", "Delete"})

_HOOKS_PAYLOAD: dict[str, Any] = {
    "version": 1,
    "hooks": {
        "preToolUse": [
            {
                "matcher": "Write|StrReplace|Edit|MultiEdit|Delete",
                "command": "ai-guard hook cursor pre-edit",
                "failClosed": True,
            }
        ],
        "beforeShellExecution": [
            {
                "command": "ai-guard hook cursor pre-shell",
                "failClosed": True,
            }
        ],
        "afterFileEdit": [
            {
                "command": "ai-guard hook cursor post-edit",
            }
        ],
        "stop": [
            {
                "command": "ai-guard hook cursor stop",
            }
        ],
    },
}

_OWNED_PATHS: tuple[str, ...] = (
    ".cursor/hooks.json",
    *(f".cursor/skills/{name}/SKILL.md" for name, _, _ in SKILL_SPECS),
)

_PRE_KINDS = frozenset(
    {
        "preedit",
        "preshell",
        "pre-edit",
        "pre-shell",
        "pre-tool",
        "pretooluse",
        "before-shell",
        "beforeshellexecution",
    }
)
_POST_KINDS = frozenset(
    {
        "postedit",
        "post-edit",
        "post-tool",
        "posttooluse",
        "after-file-edit",
        "afterfileedit",
    }
)
_STOP_KINDS = frozenset({"stop"})


def _parse_loop_count(raw_loop: object) -> int:
    if raw_loop is None or isinstance(raw_loop, bool):
        return int(raw_loop) if isinstance(raw_loop, bool) else 0
    try:
        return int(raw_loop)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0


class CursorAdapter:
    """Adapter for Cursor hooks and skills (AGENTS.md is loaded natively)."""

    name = "cursor"

    def owned_paths(self) -> tuple[str, ...]:
        return _OWNED_PATHS

    def files(self, policy: Policy) -> dict[str, str]:
        del policy
        generated: dict[str, str] = {
            ".cursor/hooks.json": json.dumps(_HOOKS_PAYLOAD, indent=2) + "\n",
        }
        generated.update(build_skill_files(".cursor/skills"))
        return generated

    def parse(self, event: str, payload: dict[str, Any]) -> Event | None:
        if not isinstance(payload, dict):
            return None
        repo_root = resolve_repo_root(payload)
        hook_event_key = str(payload.get("hook_event_name") or "").strip().lower()
        event_key = event.strip().lower()

        if event_key in ("stop",) or hook_event_key == "stop":
            status = payload.get("status")
            if status is not None and status != "completed":
                return None
            loop_count = _parse_loop_count(payload.get("loop_count", 0))
            return Event(kind="Stop", repo_root=repo_root, loop_guard=loop_count > 0)

        tool_name = str(payload.get("tool_name") or "").strip()
        raw_input = payload.get("tool_input")
        tool_input = raw_input if isinstance(raw_input, dict) else {}

        is_post = (
            event_key in ("post-edit", "post-tool", "after-file-edit", "afterfileedit", "posttooluse")
            or hook_event_key in ("afterfileedit", "posttooluse")
        )
        if not is_post and (
            event_key in ("pre-shell", "before-shell", "beforeshellexecution")
            or hook_event_key == "beforeshellexecution"
            or (
                tool_name == "Shell"
                and (
                    event_key in ("pre-tool", "pretooluse", "")
                    or hook_event_key == "pretooluse"
                )
            )
        ):
            if tool_name and tool_name != "Shell":
                return None
            candidates = (
                (payload.get("command"), tool_input.get("command"))
                if hook_event_key == "beforeshellexecution"
                else (tool_input.get("command"), payload.get("command"))
            )
            cmd = next(
                (val for val in candidates if isinstance(val, str) and val.strip()),
                None,
            )
            if cmd is None:
                return None
            return Event(kind="PreShell", repo_root=repo_root, command=cmd)

        is_pre = (
            event_key in ("pre-edit", "pre-tool", "pretooluse")
            or hook_event_key == "pretooluse"
        )
        if not (is_pre or is_post):
            return None
        if tool_name and tool_name not in _EDIT_TOOLS:
            return None

        raw_path = None
        for container in (tool_input, payload):
            for key in ("file_path", "path"):
                val = container.get(key)
                if isinstance(val, str) and val.strip():
                    raw_path = val
                    break
            if raw_path is not None:
                break
        if raw_path is None:
            return None

        rel = relativize_repo_path(repo_root, raw_path)
        if rel is None:
            return None

        canonical_kind = "PostEdit" if is_post else "PreEdit"
        return Event(kind=canonical_kind, repo_root=repo_root, paths=(rel,))

    def render(self, kind: str, decision: Decision) -> str:
        kind_key = kind.strip().lower()
        if kind_key in _PRE_KINDS:
            if decision.action in ("deny", "ask"):
                return json.dumps(
                    {
                        "permission": decision.action,
                        "user_message": decision.reason,
                        "agent_message": decision.reason,
                    }
                )
            return "{}"
        if kind_key in _POST_KINDS:
            return "{}"
        if kind_key in _STOP_KINDS:
            if decision.action == "deny":
                return json.dumps({"followup_message": decision.reason})
            return "{}"
        return "{}"
