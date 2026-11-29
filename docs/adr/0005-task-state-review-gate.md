# ADR 0005: Task phase state and review verdict gate

- Status: Accepted
- Date: 2026-11-28

## Context

v2 roles had no enforcement: the lock was not tied to a phase, and the Reviewer's output was free text that the engine could not check. Reviewers may run in any model, including web chat without a harness.

## Decision

- State lives in `<git-dir>/ai-guard/state.json` (outside the working tree, per worktree). Phases: `idle → execute → review → idle`.
- Human-only transitions: `task start <spec>` / `--micro`, `task done [--abort]`. Agent-callable: `task review`, `task resume`.
- Idle is the human mode: agents may edit non-protected files; pre-commit runs guardrails + fast checks; partial commits are allowed.
- `task review` writes a self-contained `.verify/REVIEW_BUNDLE.md`. The Reviewer writes `.verify/REVIEW.md` with `verdict`, `reviewer`, `diff_sha256`. Tier 2 pre-commit requires `verdict: pass` and a matching fingerprint.
- Cross-vendor review is a warning only (compares `executor` and `reviewer` vendor prefixes).
- CI does not check reviews (`.verify/` is never committed).

## Consequences

- Any model or provider can review, with or without a harness.
- A review is bound to an exact tree; any later edit invalidates it.
- The review gate is local only. A human who skips pre-commit also skips it.
