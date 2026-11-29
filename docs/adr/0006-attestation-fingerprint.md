# ADR 0006: Staging-stable tree fingerprint

- Status: Accepted
- Date: 2026-11-28

## Context

v2 hashed `git status --porcelain` + `git diff`. Both change after `git add`, so a verify hash could never match at pre-commit. The interview chose "hash of `git diff HEAD --binary` + untracked file content, with full staging required in task mode".

## Decision

Fingerprint = SHA-256 over `HEAD` sha plus sorted `(path, blob)` pairs, for every path changed versus `HEAD` or untracked and non-ignored, excluding `.verify/`. `blob` = `git hash-object` of the working-tree file, or `DELETED`.

This keeps the chosen intent (working tree versus `HEAD`, including untracked content) but uses per-file blob ids, so the value is identical before and after `git add`. A raw `git diff HEAD` would differ, because untracked files appear in it only once staged.

In task mode, pre-commit requires no unstaged and no untracked changes, then recomputes the fingerprint.

## Consequences

- `REPORT.md` and `REVIEW.md` bind to the exact content that gets committed.
- Partial commits are impossible in task mode; allowed in idle.
