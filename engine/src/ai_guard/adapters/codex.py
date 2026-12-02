"""Codex CLI harness adapter."""

from __future__ import annotations

import json
import re
from typing import Any

from ai_guard.adapters.base import (
    SKILL_SPECS,
    build_skill_files,
    relativize_repo_path,
    resolve_repo_root,
)
from ai_guard.core.events import Decision, Event
from ai_guard.core.policy import Policy

_PATCH_HEADER_RE = re.compile(
    r"^\*\*\*\s+(?:Update File|Add File|Delete File|Move to):\s*(.+?)\s*$"
)

_HOOKS_PAYLOAD: dict[str, Any] = {
    "hooks": {
        "PreToolUse": [
            {
                "matcher": "apply_patch",
                "hooks": [
                    {
                        "type": "command",
                        "command": "ai-guard hook codex pre-edit",
                        "timeout": 10,
                    }
                ],
            },
            {
                "matcher": "Bash",
                "hooks": [
                    {
                        "type": "command",
                        "command": "ai-guard hook codex pre-shell",
                        "timeout": 10,
                    }
                ],
            },
        ],
        "PostToolUse": [
            {
                "matcher": "apply_patch",
                "hooks": [
                    {
                        "type": "command",
                        "command": "ai-guard hook codex post-edit",
                        "timeout": 10,
                    }
                ],
            }
        ],
        "Stop": [
            {
                "hooks": [
                    {
                        "type": "command",
                        "command": "ai-guard hook codex stop",
                        "timeout": 30,
                    }
                ],
            }
        ],
    }
}

_OWNED_PATHS: tuple[str, ...] = (
    ".codex/hooks.json",
    *(f".agents/skills/{name}/SKILL.md" for name, _, _ in SKILL_SPECS),
)

_PRE_KINDS = frozenset(
    {
        "preedit",
        "preshell",
        "pre-edit",
        "pre-shell",
        "pre-tool",
        "pretooluse",
    }
)
_POST_OR_STOP_KINDS = frozenset(
    {
        "postedit",
        "post-edit",
        "post-tool",
        "posttooluse",
        "stop",
    }
)


def _extract_patch_header_paths(text: str) -> list[str]:
    paths: list[str] = []
    for line in text.splitlines():
        match = _PATCH_HEADER_RE.match(line)
        if match is not None:
            candidate = match.group(1).strip()
            if candidate:
                paths.append(candidate)
    return paths


def _extract_codex_paths(raw_input: object) -> list[str]:
    paths: list[str] = []
    if isinstance(raw_input, dict):
        for key in ("file_path", "path"):
            val = raw_input.get(key)
            if isinstance(val, str) and val.strip():
                paths.append(val)
        for key in ("patch", "input"):
            val = raw_input.get(key)
            if isinstance(val, str):
                paths.extend(_extract_patch_header_paths(val))
    elif isinstance(raw_input, str):
        paths.extend(_extract_patch_header_paths(raw_input))
    return paths


class CodexAdapter:
    """Adapter for Codex CLI hooks and shared .agents/skills/ (AGENTS.md is native)."""

    name = "codex"

    def owned_paths(self) -> tuple[str, ...]:
        return _OWNED_PATHS

    def files(self, policy: Policy) -> dict[str, str]:
        del policy
        generated: dict[str, str] = {
            ".codex/hooks.json": json.dumps(_HOOKS_PAYLOAD, indent=2) + "\n",
        }
        generated.update(build_skill_files(".agents/skills"))
        return generated

    def parse(self, event: str, payload: dict[str, Any]) -> Event | None:
        if not isinstance(payload, dict):
            return None
        repo_root = resolve_repo_root(payload)
        hook_event = str(payload.get("hook_event_name") or "").strip()
        event_key = event.strip().lower()

        if event_key in ("stop",) or hook_event == "Stop":
            return Event(
                kind="Stop",
                repo_root=repo_root,
                loop_guard=bool(payload.get("stop_hook_active", False)),
            )

        tool_name = str(payload.get("tool_name") or "").strip()
        raw_input = payload.get("tool_input")
        tool_input = raw_input if isinstance(raw_input, dict) else {}

        is_post = (
            event_key in ("post-edit", "post-tool", "posttooluse")
            or hook_event == "PostToolUse"
        )
        if not is_post and (
            event_key in ("pre-shell",)
            or (
                tool_name == "Bash"
                and (
                    event_key in ("pre-tool", "pretooluse", "")
                    or hook_event == "PreToolUse"
                )
            )
        ):
            if tool_name and tool_name != "Bash":
                return None
            cmd = tool_input.get("command")
            if not isinstance(cmd, str) or not cmd.strip():
                return None
            return Event(kind="PreShell", repo_root=repo_root, command=cmd)

        is_pre = (
            event_key in ("pre-edit", "pre-tool", "pretooluse")
            or hook_event == "PreToolUse"
        )
        if not (is_pre or is_post):
            return None
        if tool_name and tool_name != "apply_patch":
            return None

        rel_paths: list[str] = []
        seen: set[str] = set()
        for raw_path in _extract_codex_paths(raw_input):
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
        kind_key = kind.strip().lower()
        if kind_key in _PRE_KINDS:
            if decision.action == "deny":
                return json.dumps(
                    {
                        "hookSpecificOutput": {
                            "hookEventName": "PreToolUse",
                            "permissionDecision": "deny",
                            "permissionDecisionReason": decision.reason,
                        }
                    }
                )
            if decision.action == "ask":
                reason = (
                    f"{decision.reason} "
                    "Run this human-only command directly in your own terminal."
                ).strip()
                return json.dumps(
                    {
                        "hookSpecificOutput": {
                            "hookEventName": "PreToolUse",
                            "permissionDecision": "deny",
                            "permissionDecisionReason": reason,
                        }
                    }
                )
            return ""
        if kind_key in _POST_OR_STOP_KINDS:
            if decision.action == "deny":
                return json.dumps({"decision": "block", "reason": decision.reason})
            return ""
        return ""
