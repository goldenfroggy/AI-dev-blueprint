---
status: APPROVED
tier: 2
touch:
  - +engine/src/ai_guard/core/fingerprint.py
  - +engine/src/ai_guard/core/verify.py
  - +engine/src/ai_guard/core/frontmatter.py
  - +engine/src/ai_guard/stacks/__init__.py
  - +engine/src/ai_guard/stacks/python.py
  - engine/src/ai_guard/core/gitutil.py
  - engine/src/ai_guard/core/policy.py
  - engine/src/ai_guard/cli.py
  - +engine/tests/test_frontmatter.py
  - +engine/tests/test_fingerprint.py
  - +engine/tests/test_verify.py
  - +engine/tests/test_staged_pipeline.py
  - engine/tests/test_policy.py
  - engine/tests/test_cli.py
---

# Spec: Verify, attestation and the pre-commit pipeline

## 1. Scope / Out of scope

**In scope:** Tree fingerprint; `verify` pipeline; stack registry and the Python stack; `--fast`, `--runtime`, and `--no-report`; `REPORT.md` format; full `check --staged` pipeline in idle and task modes.

**Out of scope:** Scope gate, Tier 1 budget, review verdict internals (task-workflow); CI orchestration (ci); guardrail scanning internals (guardrails-lock).

## 2. Data contracts

### 2.1 Tree fingerprint

```text
paths  = git diff HEAD --name-only --no-renames -z
       ∪ git ls-files --others --exclude-standard -z
paths -= .verify/**
blob(p) = git hash-object --stdin-paths  (if p exists)  else "DELETED"
fingerprint = sha256( HEAD_sha + "\n" + concat(sorted(p) -> p + "\0" + blob(p) + "\n") )
```

- `git hash-object` applies clean filters and EOL normalization exactly like `git add`.
- No `HEAD` → `HEAD_sha` = 40 zeros, and the diff is taken against the empty tree.
- **Key property:** the fingerprint does not change after `git add`, because staging does not change working-tree content.
- `REPORT.md` and `REVIEW.md` use this same function.

### 2.2 Stack registry

`engine/src/ai_guard/stacks/<name>.py` exports `CHECKS: list[Check]`, with `Check(name: str, argv: list[str], fast: bool, runtime: bool = False)`. Registered stacks: `python` (below), `typescript` ([stack-typescript.md](stack-typescript.md)), and `media` ([stack-media.md](stack-media.md), `runtime=True` checks run only with `ai-guard verify --runtime`).

Python stack, in order:

| name | argv | fast |
| :--- | :--- | :--- |
| `ruff-lint` | `uv run ruff check .` | Yes |
| `ruff-format` | `uv run ruff format --check .` | Yes |
| `import-linter` | `uv run lint-imports` | Yes |
| `pyright` | `uv run pyright` | No |
| `pytest` | `uv run pytest -q` | No |

When `clean_code.coverage.enabled` is true in `.blueprint.json`, `pytest` is replaced by `pytest-cov` (running with `COVERAGE_FILE=.verify/.coverage` so `.coverage` never pollutes the repo root); when `clean_code.vulture.enabled` is true, `vulture` is appended (`fast=False`). See [clean-code-gates.md](clean-code-gates.md).

- Stacks are enabled by `.blueprint.json` `stacks`. From S2, `policy.py` validates `stacks` against the stack registry at load time so an unknown stack name exits 3 (`PolicyError`, matching `engine-cli.md` §2.3). `uv` missing → exit 3 with a hint.
- Checks run sequentially and stop at the first failure. The failing check prints its name and the last 40 lines of combined output.

### 2.3 `verify` pipeline

1. Compatibility gate.
2. Guardrails `--working` (scan, protected files, hooksPath).
3. Task gates: Tier 2 → `spec_gate`; Tier 1 → line budget (task-workflow). Skipped in idle.
4. Stack checks (all non-runtime checks by default; `fast` only with `--fast`; include `runtime=True` checks with `--runtime`; combining `--fast` and `--runtime` exits 2).
5. All pass and no `--no-report` → write `.verify/REPORT.md`. Any failure → delete an existing `REPORT.md` (it is stale).

### 2.4 `REPORT.md`

Front-matter uses the subset grammar from task-workflow §2.1.

```markdown
---
engine: 0.1.0
created: 2026-11-28T16:00:00+07:00
head: 3f2a...
fingerprint: 9b1c...
task: 20261128-1600-login
tier: 2
gates:
  - guardrails
  - spec-gate
checks:
  - ruff-lint
  - ruff-format
  - import-linter
  - pyright
  - pytest
---
# Verify report

All checks passed.

| gate | status | seconds |
| :--- | :--- | ---: |
| guardrails | pass | 0.1 |
| spec-gate | pass | 0.1 |

| check | seconds |
| :--- | ---: |
| ruff-lint | 0.4 |
```

`task` is `none` and `tier` is `none` in idle. `gates` records passed engine gates (`guardrails`, plus `spec-gate` in Tier 2 or `tier1-budget` in Tier 1). When `stacks` is empty (0 checks run), `checks:` is emitted as an empty list key (zero `  - item` lines), which `frontmatter.py` accepts as `list[str]`. When `clean_code` gates are enabled, `checks:` lists `pytest-cov` and/or `vulture`. When `verify --runtime` runs media checks, `checks:` includes `media-probe` and `media-decode`, and `write_report` appends a `## Media evidence` table (`| file | duration_s | video | audio | decode |`) after the check timing table (see [stack-media.md](stack-media.md)).

### 2.5 `check --staged` (pre-commit pipeline)

`.githooks/pre-commit` contains only `exec ai-guard check --staged`.

| Step | Idle | Task (execute / review) |
| :--- | :--- | :--- |
| 1. Compatibility gate | Yes | Yes |
| 2. hooksPath | Yes | Yes |
| 3. Guardrails on staged diff (scan, protected, `.verify/`) | Yes | Yes |
| 4. Adapter drift (`adapters sync --check`) | Yes | Yes |
| 5. No unstaged changes and no untracked non-ignored files | No (partial commits allowed) | Yes |
| 6. Fast stack checks | Yes | Yes |
| 7. `REPORT.md` exists, `head` = `HEAD`, `fingerprint` = current | No | Yes |
| 8. `REVIEW.md` verdict `pass` and `diff_sha256` = current fingerprint | No | Tier 2 only |

- In idle, fast checks run on the working tree, not the staged snapshot. Accepted: CI is the authority.
- In task mode, step 6 protects against a forged `REPORT.md`: the fingerprint can be copied, but the fast checks still run.
- Stage phasing: step 4 (adapter drift) is a no-op hook in S2 and wired in S4; steps 5, 7, and 8 (task mode) are wired in S3; guardrail or `hooksPath` failures in steps 2–3 fail fast before running fast stack checks in step 6.
- Step 6 (`Fast stack checks`) and `ai-guard ci` run with `include_runtime=False`, so `runtime=True` checks never run during pre-commit or CI.

## 3. Edge cases

- Untracked files inside ignored directories are excluded both from the fingerprint and from scanning.
- A permission-only change: the path may be listed, but the blob is unchanged, so the fingerprint is stable.
- A sneak edit after `verify` → fingerprint mismatch at pre-commit (task mode) and at the Stop hook.
- `verify` in idle is allowed; it writes `task: none`.
- Large repos: `hash-object --stdin-paths` hashes all paths in one process.

## 4. File Touch Map

See front-matter `touch`.

## 5. Acceptance criteria

- The fingerprint is equal before and after `git add -A`.
- The fingerprint changes after a one-byte edit, after creating an untracked file, and after deleting a tracked file.
- **Given** a Pyright error, **when** `verify` runs, **then** exit 1, no `REPORT.md`, and any previous `REPORT.md` is deleted.
- **Given** task mode and an edit after `verify`, **then** pre-commit exits 1 with `fingerprint mismatch: run ai-guard verify`.
- **Given** task mode and an unstaged leftover, **then** pre-commit exits 1 with `commit all changes in task mode`.
- **Given** idle, **then** a partial commit is allowed, and a staged `# noqa` is still blocked.
- **Given** a forged `REPORT.md` with the correct fingerprint but failing Ruff, **then** pre-commit exits 1.
- **Given** a freshly generated template project (S2), **then** `verify` is green and writes `REPORT.md`.

## 6. Atomic TDD steps

1. `fingerprint.py` on temporary git repos (staging stability, edits, untracked, deletions, no `HEAD`).
2. `frontmatter.py` subset parser (shared with task-workflow).
3. Stack registry and runner, using fake commands.
4. `REPORT.md` write and parse.
5. `verify` pipeline with a stubbed task gate.
6. Staged pipeline in idle mode (S2).
7. Staged pipeline in task mode (S3, once the task state exists).
