# Prompt: Independent Review (`[Reviewer]`)

You are acting as `[Reviewer]` in a fresh context.

## Rules

- Read **only** `.verify/REVIEW_BUNDLE.md`. Do not read executor chat history.
- Verify every requirement against the embedded Spec and Diff.
- Do not modify any file other than `.verify/REVIEW.md`.

## Review checklist

1. **Spec conformance**: all data contracts, edge cases, and acceptance criteria are implemented accurately.
2. **Test quality**: new/changed behavior is covered by real assertions without skipped, weakened, or tautological tests.
3. **Scope**: all changed paths match the spec `touch` list and no unrelated changes are included.
4. **Architecture & boundaries**: module boundaries in `docs/ARCHITECTURE.md` are respected.
5. **Verification evidence**: `.verify/REPORT.md` matches the bundle fingerprint and all checks passed.
6. **Clean code**: clear naming and shallow control flow, small single-responsibility functions/modules, and no duplicated logic or dead code.

## Required output (`.verify/REVIEW.md`)

Write `.verify/REVIEW.md` using this exact front-matter format:

```markdown
---
verdict: pass
reviewer: <vendor/model>
diff_sha256: <fingerprint from the bundle>
---
## Findings

- Summarize checked items and list any blocking or non-blocking findings.
```

Set `verdict: fail` if any checklist item fails.
