"""Claude Code harness adapter."""

from __future__ import annotations

import json
from typing import Any

from ai_guard.adapters.base import (
    GENERATED_MARKER,
    SKILL_SPECS,
    build_skill_files,
    relativize_repo_path,
    resolve_repo_root,
)
from ai_guard.core.events import Decision, Event
from ai_guard.core.policy import Policy

_EDIT_TOOLS = frozenset({"Edit", "MultiEdit", "Write", "NotebookEdit"})

_SETTINGS_PAYLOAD: dict[str, Any] = {
    "hooks": {
        "PreToolUse": [
            {
                "matcher": "Edit|MultiEdit|Write|NotebookEdit",
                "hooks": [{"type": "command", "command": "ai-guard hook claude pre-edit"}],
            },
            {
                "matcher": "Bash",
                "hooks": [{"type": "command", "command": "ai-guard hook claude pre-shell"}],
            },
        ],
        "PostToolUse": [
            {
                "matcher": "Edit|MultiEdit|Write|NotebookEdit",
                "hooks": [{"type": "command", "command": "ai-guard hook claude post-edit"}],
            }
        ],
        "Stop": [
            {
                "hooks": [{"type": "command", "command": "ai-guard hook claude stop"}],
            }
        ],
    }
}

_OWNED_PATHS: tuple[str, ...] = (
    "CLAUDE.md",
    ".claude/settings.json",
    *(f".claude/skills/{name}/SKILL.md" for name, _, _ in SKILL_SPECS),
)


def _extract_claude_paths(tool_input: dict[str, Any]) -> list[str]:
    paths: list[str] = []
    for key in ("file_path", "notebook_path"):
        val = tool_input.get(key)
        if isinstance(val, str) and val.strip():
            paths.append(val)
    edits = tool_input.get("edits")
    if isinstance(edits, list):
        for item in edits:
            if isinstance(item, dict):
                for key in ("file_path", "path"):
                    val = item.get(key)
                    if isinstance(val, str) and val.strip():
                        paths.append(val)
                        break
    return paths


class ClaudeAdapter:
    """Adapter for Claude Code hooks, CLAUDE.md bridge, and skills."""

    name = "claude"

    def owned_paths(self) -> tuple[str, ...]:
        return _OWNED_PATHS

    def files(self, policy: Policy) -> dict[str, str]:
        del policy
        generated: dict[str, str] = {
            "CLAUDE.md": f"{GENERATED_MARKER}\n\n@AGENTS.md\n",
            ".claude/settings.json": json.dumps(_SETTINGS_PAYLOAD, indent=2) + "\n",
        }
        generated.update(build_skill_files(".claude/skills"))
        return generated

    def parse(self, event: str, payload: dict[str, Any]) -> Event | None:
        if not isinstance(payload, dict):
            return None
        repo_root = resolve_repo_root(payload)
        hook_event = str(payload.get("hook_event_name") or "").strip()
        event_key = event.strip().lower()

        if event_key in ("stop",) or hook_event == "Stop":
            bg_tasks = payload.get("background_tasks")
            if isinstance(bg_tasks, list) and len(bg_tasks) > 0:
                return None
            return Event(
                kind="Stop",
                repo_root=repo_root,
                loop_guard=bool(payload.get("stop_hook_active", False)),
            )

        tool_name = str(payload.get("tool_name") or "").strip()
        raw_input = payload.get("tool_input")
        tool_input = raw_input if isinstance(raw_input, dict) else {}

        if event_key in ("pre-shell",) or (
            tool_name == "Bash" and (event_key in ("pretooluse", "") or hook_event == "PreToolUse")
        ):
            if tool_name and tool_name != "Bash":
                return None
            cmd = tool_input.get("command")
            if not isinstance(cmd, str) or not cmd.strip():
                return None
            return Event(kind="PreShell", repo_root=repo_root, command=cmd)

        is_post = event_key in ("post-edit", "posttooluse") or hook_event == "PostToolUse"
        is_pre = event_key in ("pre-edit", "pretooluse") or hook_event == "PreToolUse"
        if not (is_pre or is_post):
            return None
        if tool_name and tool_name not in _EDIT_TOOLS:
            return None

        rel_paths: list[str] = []
        seen: set[str] = set()
        for raw_path in _extract_claude_paths(tool_input):
            rel = relativize_repo_path(repo_root, raw_path)
            if rel is not None and rel not in seen:
                rel_paths.append(rel)
                seen.add(rel)

        if not rel_paths:
            return None

        canonical_kind = "PostEdit" if is_post else "PreEdit"
        return Event(kind=canonical_kind, repo_root=repo_root, paths=tuple(rel_paths))

    def render(self, kind: str, decision: Decision) -> str:
        if decision.action in ("neutral", "allow"):
            return ""
        if kind in ("PreEdit", "PreShell", "pre-edit", "pre-shell", "PreToolUse"):
            if decision.action in ("deny", "ask"):
                return json.dumps(
                    {
                        "hookSpecificOutput": {
                            "hookEventName": "PreToolUse",
                            "permissionDecision": decision.action,
                            "permissionDecisionReason": decision.reason,
                        }
                    }
                )
            return ""
        if kind in ("PostEdit", "Stop", "post-edit", "stop", "PostToolUse"):
            if decision.action == "deny":
                return json.dumps({"decision": "block", "reason": decision.reason})
            return ""
        return ""
