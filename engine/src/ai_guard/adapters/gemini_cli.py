"""Gemini CLI harness adapter."""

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

_EDIT_TOOLS = frozenset({"write_file", "replace"})

_SETTINGS_PAYLOAD: dict[str, Any] = {
    "hooks": {
        "BeforeTool": [
            {
                "matcher": "write_file|replace",
                "hooks": [
                    {
                        "name": "ai-guard-pre-edit",
                        "type": "command",
                        "command": "ai-guard hook gemini_cli pre-edit",
                        "timeout": 10000,
                    }
                ],
            },
            {
                "matcher": "run_shell_command",
                "hooks": [
                    {
                        "name": "ai-guard-pre-shell",
                        "type": "command",
                        "command": "ai-guard hook gemini_cli pre-shell",
                        "timeout": 10000,
                    }
                ],
            },
        ],
        "AfterTool": [
            {
                "matcher": "write_file|replace",
                "hooks": [
                    {
                        "name": "ai-guard-post-edit",
                        "type": "command",
                        "command": "ai-guard hook gemini_cli post-edit",
                        "timeout": 10000,
                    }
                ],
            }
        ],
        "AfterAgent": [
            {
                "matcher": "*",
                "hooks": [
                    {
                        "name": "ai-guard-stop",
                        "type": "command",
                        "command": "ai-guard hook gemini_cli stop",
                        "timeout": 30000,
                    }
                ],
            }
        ],
    }
}

_OWNED_PATHS: tuple[str, ...] = (
    "GEMINI.md",
    ".gemini/settings.json",
    *(f".gemini/skills/{name}/SKILL.md" for name, _, _ in SKILL_SPECS),
)

_PRE_KINDS = frozenset(
    {
        "preedit",
        "preshell",
        "pre-edit",
        "pre-shell",
        "pre-tool",
        "before-tool",
        "beforetool",
        "before-shell",
    }
)
_POST_OR_STOP_KINDS = frozenset(
    {
        "postedit",
        "post-edit",
        "post-tool",
        "after-tool",
        "aftertool",
        "stop",
        "after-agent",
        "afteragent",
    }
)


class GeminiCliAdapter:
    """Adapter for Gemini CLI hooks, GEMINI.md bridge, and skills."""

    name = "gemini_cli"

    def owned_paths(self) -> tuple[str, ...]:
        return _OWNED_PATHS

    def files(self, policy: Policy) -> dict[str, str]:
        del policy
        generated: dict[str, str] = {
            "GEMINI.md": f"{GENERATED_MARKER}\n\n@AGENTS.md\n",
            ".gemini/settings.json": json.dumps(_SETTINGS_PAYLOAD, indent=2) + "\n",
        }
        generated.update(build_skill_files(".gemini/skills"))
        return generated

    def parse(self, event: str, payload: dict[str, Any]) -> Event | None:
        if not isinstance(payload, dict):
            return None
        repo_root = resolve_repo_root(payload)
        hook_event = str(payload.get("hook_event_name") or "").strip()
        event_key = event.strip().lower()

        if event_key in ("stop", "after-agent", "afteragent") or hook_event == "AfterAgent":
            return Event(
                kind="Stop",
                repo_root=repo_root,
                loop_guard=bool(payload.get("stop_hook_active", False)),
            )

        tool_name = str(payload.get("tool_name") or "").strip()
        raw_input = payload.get("tool_input")
        tool_input = raw_input if isinstance(raw_input, dict) else {}

        is_post = (
            event_key in ("post-edit", "post-tool", "after-tool", "aftertool")
            or hook_event == "AfterTool"
        )
        if not is_post and (
            event_key in ("pre-shell", "before-shell")
            or (
                tool_name == "run_shell_command"
                and (
                    event_key in ("pre-tool", "before-tool", "beforetool", "")
                    or hook_event == "BeforeTool"
                )
            )
        ):
            if tool_name and tool_name != "run_shell_command":
                return None
            cmd = tool_input.get("command")
            if not isinstance(cmd, str) or not cmd.strip():
                return None
            return Event(kind="PreShell", repo_root=repo_root, command=cmd)

        is_pre = (
            event_key in ("pre-edit", "pre-tool", "before-tool", "beforetool")
            or hook_event == "BeforeTool"
        )
        if not (is_pre or is_post):
            return None
        if tool_name and tool_name not in _EDIT_TOOLS:
            return None

        raw_path = None
        for key in ("file_path", "path"):
            val = tool_input.get(key)
            if isinstance(val, str) and val.strip():
                raw_path = val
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
                return json.dumps({"decision": decision.action, "reason": decision.reason})
            return "{}"
        if kind_key in _POST_OR_STOP_KINDS:
            if decision.action == "deny":
                return json.dumps({"decision": "deny", "reason": decision.reason})
            return "{}"
        return "{}"
