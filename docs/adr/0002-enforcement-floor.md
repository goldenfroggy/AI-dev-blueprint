# ADR 0002: Harness-independent enforcement floor

- Status: Accepted
- Date: 2026-11-28

## Context

The OS lock, hooks and terminal permissions depend on the harness and on how the human configures it. An agent with shell access runs as the same user and can undo `chmod` / `attrib`. The v2 attestation hash could be forged by writing `REPORT.md` directly.

## Decision

Correctness is decided by a floor that every harness passes through:

1. Pre-commit (`ai-guard check --staged`) re-runs guardrails and the fast stack checks. It never trusts `REPORT.md` alone.
2. CI (`ai-guard ci`, GitHub Actions, recommended as a required check) re-runs everything server-side.

Harness hooks, the OS lock and permission settings are early feedback only. No HMAC signing: any key would be readable by the agent.

## Consequences

- Harnesses without hooks are still covered.
- Slow checks (Pyright, Pytest) are only guaranteed by CI and by the `REPORT.md` fingerprint in task mode.
- Projects need a GitHub remote to get the full floor.
