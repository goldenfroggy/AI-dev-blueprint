"""Antigravity harness adapter."""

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

_EDIT_TOOLS = frozenset({"write_file", "edit_file"})

_HOOKS_PAYLOAD: dict[str, Any] = {
    "ai-guard": {
        "PreToolUse": [
            {
                "matcher": "write_file|edit_file|run_command",
                "hooks": [
                    {
                        "type": "command",
                        "command": "ai-guard hook antigravity pre-tool",
                        "timeout": 10,
                    }
                ],
            }
        ],
        "PostToolUse": [
            {
                "matcher": "write_file|edit_file",
                "hooks": [
                    {
                        "type": "command",
                        "command": "ai-guard hook antigravity post-tool",
                        "timeout": 10,
                    }
                ],
            }
        ],
        "Stop": [
            {
                "command": "ai-guard hook antigravity stop",
                "timeout": 30,
            }
        ],
    }
}

_OWNED_PATHS: tuple[str, ...] = (
    ".agents/hooks.json",
    *(f".agents/skills/{name}/SKILL.md" for name, _, _ in SKILL_SPECS),
)


class AntigravityAdapter:
    """Adapter for Antigravity hooks and skills (AGENTS.md is loaded natively)."""

    name = "antigravity"

    def owned_paths(self) -> tuple[str, ...]:
        return _OWNED_PATHS

    def files(self, policy: Policy) -> dict[str, str]:
        del policy
        generated: dict[str, str] = {
            ".agents/hooks.json": json.dumps(_HOOKS_PAYLOAD, indent=2) + "\n",
        }
        generated.update(build_skill_files(".agents/skills"))
        return generated

    def parse(self, event: str, payload: dict[str, Any]) -> Event | None:
        if not isinstance(payload, dict):
            return None
        repo_root = resolve_repo_root(payload, workspace_fallback=True)
        hook_event = str(payload.get("hookEventName") or "").strip()
        event_key = event.strip().lower()

        if event_key in ("stop",) or hook_event == "Stop":
            if payload.get("fullyIdle") is False:
                return None
            termination_reason = payload.get("terminationReason")
            if termination_reason is not None and termination_reason != "NO_TOOL_CALL":
                return None
            return Event(
                kind="Stop",
                repo_root=repo_root,
                loop_guard=bool(payload.get("continuationActive", False)),
            )

        raw_call = payload.get("toolCall")
        if not isinstance(raw_call, dict):
            return None
        tool_name = str(raw_call.get("name") or "").strip()
        raw_args = raw_call.get("args")
        tool_args = raw_args if isinstance(raw_args, dict) else {}

        is_post = event_key in ("post-tool", "posttooluse") or hook_event == "PostToolUse"
        is_pre = event_key in ("pre-tool", "pretooluse") or hook_event == "PreToolUse"

        if is_post:
            if tool_name not in _EDIT_TOOLS:
                return None
            raw_path = tool_args.get("Path")
            if not isinstance(raw_path, str):
                return None
            rel = relativize_repo_path(repo_root, raw_path)
            if rel is None:
                return None
            return Event(kind="PostEdit", repo_root=repo_root, paths=(rel,))

        if is_pre:
            if tool_name in _EDIT_TOOLS:
                raw_path = tool_args.get("Path")
                if not isinstance(raw_path, str):
                    return None
                rel = relativize_repo_path(repo_root, raw_path)
                if rel is None:
                    return None
                return Event(kind="PreEdit", repo_root=repo_root, paths=(rel,))
            if tool_name == "run_command":
                cmd = tool_args.get("CommandLine")
                if not isinstance(cmd, str) or not cmd.strip():
                    return None
                return Event(kind="PreShell", repo_root=repo_root, command=cmd)
            return None

        return None

    def render(self, kind: str, decision: Decision) -> str:
        if kind in ("PreEdit", "PreShell", "pre-tool", "PreToolUse"):
            if decision.action == "deny":
                return json.dumps({"decision": "deny", "reason": decision.reason})
            if decision.action == "ask":
                return json.dumps({"decision": "force_ask", "reason": decision.reason})
            return ""
        if kind in ("PostEdit", "post-tool", "PostToolUse"):
            return "{}"
        if kind in ("Stop", "stop"):
            if decision.action == "deny":
                return json.dumps({"decision": "continue", "reason": decision.reason})
            return "{}"
        return ""
