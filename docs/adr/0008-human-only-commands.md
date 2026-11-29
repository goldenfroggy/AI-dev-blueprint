# ADR 0008: Human-only commands through harness approval prompts

- Status: Accepted
- Date: 2026-11-28

## Context

v2 classified Antigravity as permission-only (terminal policy, "Option A"). The current Antigravity docs (`agy-customizations/docs/hooks.md`) show native hooks in `.agents/hooks.json`: `PreToolUse` with `allow | deny | ask | force_ask`, `PostToolUse` (no feedback), and `Stop` with `decision: continue`.

Some commands must only run with the human's consent (`ai-guard unlock`, `ai-guard task start|done`, `git commit`, `git push`). Others are never acceptable from an agent (`--no-verify`, `core.hooksPath` changes, permission or delete commands on protected paths).

## Decision

- Antigravity and Claude Code both use native hooks in the MVP.
- Human-only commands → `ask` (Claude) / `force_ask` (Antigravity): the human approves in place.
- Bypass and tamper commands → `deny`. Projects may add patterns through `deny_extra`, never remove them.
- Everything else → neutral (no auto-approve), so the harness permission settings (L3) still apply.
- The Antigravity terminal policy stays as a documented, user-level extra layer.

## Consequences

- The human does not need a separate terminal for routine human-only steps.
- The shell classifier is a heuristic; obfuscated commands are caught by the floor.
- Open item: confirm that `{}` gives neutral behavior in Antigravity; otherwise fall back to `ask`.
