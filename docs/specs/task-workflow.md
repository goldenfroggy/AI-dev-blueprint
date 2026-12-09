---
status: APPROVED
tier: 2
touch:
  - +engine/src/ai_guard/core/task.py
  - engine/src/ai_guard/core/state.py
  - engine/src/ai_guard/core/gitutil.py
  - +engine/src/ai_guard/core/spec_gate.py
  - +engine/src/ai_guard/core/review.py
  - engine/src/ai_guard/core/verify.py
  - engine/src/ai_guard/cli.py
  - +engine/tests/test_task.py
  - +engine/tests/test_spec_gate.py
  - +engine/tests/test_review.py
  - engine/tests/test_cli.py
  - engine/tests/test_staged_pipeline.py
---

# Spec: Task workflow, spec format and review gate

## 1. Scope / Out of scope

**In scope:** Front-matter subset grammar; spec front-matter; `state.json`; `task` commands; `spec_gate` (touch scope, spec immutability); Tier 1 line budget; review bundle; `REVIEW.md` verdict; `PreEdit` rules per phase (consumed by adapters).

**Out of scope:** Hook payload translation (adapters); stack checks (verify-attestation).

## 2. Data contracts

### 2.1 Front-matter subset grammar

The file starts with a `---` line. The front-matter ends at the next `---` line. Allowed lines:

- `key: value`. `key` matches `[a-z_][a-z0-9_]*`. `value` is a trimmed string; surrounding quotes are stripped.
- `key:` followed by zero or more `  - item` lines (a list of strings; matches `frontmatter.py` and `verify-attestation.md` §2.4).
- Blank lines and lines starting with `#`.

Any other line → parse error. Specs: exit 3. `REVIEW.md`: verdict treated as invalid.

### 2.2 Spec front-matter

| Key | Required | Values |
| :--- | :--- | :--- |
| `status` | Yes | `DRAFT` or `APPROVED` |
| `tier` | Yes | `2` (Tier 1 has no spec) |
| `touch` | Yes | Non-empty list of globs. `+glob` = may create, modify or delete matching files. `glob` without `+` = may modify or delete existing tracked files only |

The body keeps 6 sections: Scope / Out of scope, Data contracts, Edge cases, File Touch Map, Acceptance criteria (Given/When/Then + `.verify/` evidence), Atomic TDD steps.

### 2.3 `state.json`

Path: `$(git rev-parse --git-dir)/ai-guard/state.json`. This is per worktree, so it is ready for S6 `--worktree`. A missing file means idle.

```json
{
  "schema": 1,
  "phase": "execute",
  "task_id": "20261128-1600-login",
  "tier": 2,
  "spec": "docs/specs/login.md",
  "spec_sha256": "…",
  "base": "<HEAD sha at task start>",
  "executor": "anthropic/claude-x",
  "unlocked": false,
  "started": "2026-11-28T16:00:00+07:00",
  "worktree": false,
  "worktree_branch": null,
  "auto": false
}
```

`phase` ∈ `idle | execute | review`. `tier`, `spec`, `spec_sha256`, `executor`, `worktree_branch` may be `null`. `worktree` and `auto` default to `false` (optional for backward compatibility; `worktree: true` for `task start --worktree`, see [task-worktree.md](task-worktree.md); `auto: true` for autonomous tasks, see [autonomy.md](autonomy.md)).

### 2.4 Commands

| Command | Preconditions | Effect |
| :--- | :--- | :--- |
| `task start SPEC \| --micro [--executor V/M] [--worktree]` (human only) | Valid `HEAD` commit exists; phase idle (or main checkout when `--worktree`); valid `APPROVED` `tier: 2` spec (when `SPEC`); no changes versus `HEAD` (ignoring `.verify/**`, including untracked non-ignored files) | `lock`; write state (`spec_sha256` = SHA-256 of the spec file bytes, `tier: 1` for `--micro`). With `--worktree`, creates sibling worktree + `task/<task_id>` branch and isolates state/lock inside it (see [task-worktree.md](task-worktree.md)) |
| `task review` | Phase execute or review; Tier 2; `REPORT.md` fingerprint = current | Write `.verify/REVIEW_BUNDLE.md`; delete a stale `REVIEW.md`; phase → review |
| `task resume` | Phase review | Phase → execute |
| `task done [--worktree TARGET]` (human only) | `HEAD` ≠ `base` and no changes versus `HEAD` (ignoring `.verify/**`, including untracked non-ignored files) | Delete `.verify/*`; phase → idle; the lock stays (for managed worktrees, unlocks and removes worktree while keeping `task/<task_id>` branch) |
| `task done --abort [--worktree TARGET]` (human only) | Any phase (including corrupt `state.json`) | Reset `state.json` to idle (preserving lock state if readable, else `unlocked: false`); code is not reverted; managed worktree removed only when clean and `HEAD == base` |
| `task status` | — | Print the state |

### 2.5 `spec_gate` (runs inside `verify` for Tier 2)

1. SHA-256 of the spec file ≠ `spec_sha256` → finding `approved spec modified`.
2. Changed paths = `git diff <base> --name-status --no-renames` ∪ untracked non-ignored files, minus `.verify/**`.
3. For each changed path:
   - Added or untracked → must match a `+glob`.
   - Modified or deleted → must match any `touch` glob.
   - Otherwise → finding `out-of-scope: <path>`.

### 2.6 Tier 1 line budget (runs inside `verify` for Tier 1)

Sum of added + deleted lines from `git diff <base> --numstat`, plus the line counts of untracked non-ignored files, minus `.verify/**`. Binary files (`-\t-` in `--numstat`, NUL bytes in untracked files) count as 0 lines. Above `policy.tier1_max_lines` → finding `exceeds Tier 1 budget (N > M): write a Spec` (where `M = policy.tier1_max_lines`).

### 2.7 Review bundle (`.verify/REVIEW_BUNDLE.md`)

Self-contained. It can be pasted into any model or web chat.

```markdown
# Review bundle
fingerprint: <sha256>   (copy into REVIEW.md as diff_sha256)

## Instructions
<contents of docs/prompts/02-review.md, or a short fallback instruction if absent>

## Spec
<full spec file>

## Architecture
<contents of docs/ARCHITECTURE.md, or a short note if absent>

## Verify report
<contents of .verify/REPORT.md>

## Diff
<git diff <base>, plus untracked files as new-file diffs, in a diff code fence>

## Required output
<REVIEW.md format from §2.8>
```

### 2.8 `REVIEW.md`

```markdown
---
verdict: pass
reviewer: openai/gpt-x
diff_sha256: <fingerprint from the bundle>
---
## Findings
...
```

Pre-commit gate (Tier 2): the file exists, the front-matter parses, `verdict` = `pass`, and `diff_sha256` = current fingerprint.

Cross-vendor check: if both `executor` (state) and `reviewer` are set and the vendor parts before `/` are equal → warning only.

### 2.9 `PreEdit` rules per phase

Signature: `pre_edit_decision(policy, state, spec, path, *, path_exists, extra_protected=())` (uses `policy` + `extra_protected` for protected paths and `path_exists` to distinguish new files needing `+glob` from existing files).

| Phase | Denied paths |
| :--- | :--- |
| idle | Protected files (unless `unlocked`); `.verify/**` |
| execute, Tier 1 | Protected files (unless `unlocked`); `.verify/**` |
| execute, Tier 2 | Protected files (unless `unlocked`); `.verify/**`; the active spec; paths outside the touch scope (§2.5 rules; a new file needs a `+glob`); `autonomy.backlog` during active autonomous runs |
| review | Everything except `.verify/REVIEW.md` (when `state.auto` is `true`, `.verify/REVIEW.md` is also denied; see [autonomy.md](autonomy.md)) |

## 3. Edge cases

- `task start` without a `HEAD` commit → exit 1 `initial commit required`.
- `task start` with a dirty tree (ignoring `.verify/**`, including untracked non-ignored files) → exit 1 `commit or stash first`.
- Spec still `DRAFT` → exit 1.
- Only one active task per worktree.
- The human commits mid-task: `base` is unchanged, and `spec_gate` still covers the committed changes.
- `HEAD` is not a descendant of `base` (branch switch) → `task status` and `verify` warn.
- Corrupt `state.json` → exit 3, suggest `ai-guard task done --abort` (which resets `state.json` without failing on corrupt JSON/schema).
- `task done` without a commit → exit 1 unless `--abort`.
- `REVIEW.md` written on another machine still matches if `HEAD` and the content are identical.

## 4. File Touch Map

See front-matter `touch`.

## 5. Acceptance criteria

- **Given** a `DRAFT` spec, **when** `task start` runs, **then** exit 1.
- **Given** an approved spec with `touch: [src/app/core/auth.py, +tests/test_auth.py]`, **when** the agent creates `src/app/core/new.py`, **then** `verify` reports `out-of-scope`.
- **Given** the same spec, **when** the agent creates `tests/test_auth.py` and modifies `src/app/core/auth.py`, **then** `spec_gate` passes.
- **Given** the active spec is edited during execute, **then** `verify` reports `approved spec modified`.
- **Given** a micro task with 31 changed lines, **then** `verify` fails with the Tier 1 budget message.
- **Given** a `REVIEW.md` whose `diff_sha256` does not match, **then** pre-commit exits 1.
- **Given** a matching `REVIEW.md` with `verdict: pass`, **then** pre-commit passes the review step.
- **Given** a commit after review, **when** `task done` runs, **then** `.verify/` is empty and the phase is idle.

## 6. Atomic TDD steps

1. Front-matter grammar: valid, list, comments, invalid lines (if not done in verify-attestation).
2. `state.json` read, write and corrupt handling.
3. `task start` preconditions and effects.
4. `spec_gate` scope rules and immutability.
5. Tier 1 budget.
6. Review bundle generation.
7. `REVIEW.md` verdict gate wired into `check --staged`.
8. `task review`, `resume`, `done`, `--abort` transitions.
9. `PreEdit` rule function `pre_edit_decision(policy, state, spec, path, *, path_exists, extra_protected=())` (consumed by adapters in S4).
