---
status: APPROVED
tier: 2
touch:
  - +.github/workflows/engine-ci.yml
  - +engine/pyproject.toml
  - +engine/src/ai_guard/__init__.py
  - +engine/src/ai_guard/__main__.py
  - +engine/src/ai_guard/cli.py
  - +engine/src/ai_guard/core/__init__.py
  - +engine/src/ai_guard/core/policy.py
  - +engine/src/ai_guard/core/version.py
  - +engine/src/ai_guard/core/gitutil.py
  - +engine/tests/__init__.py
  - +engine/tests/test_policy.py
  - +engine/tests/test_version.py
  - +engine/tests/test_cli.py
---

# Spec: Engine CLI, configuration and versioning

## 1. Scope / Out of scope

**In scope:** CLI entrypoint and command surface; `.blueprint.json` schema v1 loading and validation; engine version-range compatibility gate; repo-root discovery; exit codes; distribution and release tags; the `unit` job of `.github/workflows/engine-ci.yml` (the `smoke` job belongs to the ci spec).

**Out of scope:** Internals of each command (see the other specs); PyPI publishing; macOS.

## 2. Data contracts

### 2.1 Command surface

| Command | Caller | Purpose | Spec |
| :--- | :--- | :--- | :--- |
| `ai-guard --version` | Any | Print the engine version | this |
| `ai-guard doctor [--ci]` | Any | Environment and layer report | adapters |
| `ai-guard check --working \| --staged \| --range A...B \| --pre-push` | Any | Guardrails (`--staged` = pre-commit pipeline; `--pre-push` = opt-in pre-push gate) | guardrails-lock, verify-attestation, autonomy |
| `ai-guard lock` | Any | Apply read-only to protected files | guardrails-lock |
| `ai-guard unlock` | Human only | Remove read-only | guardrails-lock |
| `ai-guard status` | Any | Lock state and task state | guardrails-lock |
| `ai-guard verify [--fast] [--runtime] [--no-report]` | Any | Run checks, write `REPORT.md` (`--runtime` runs runtime media checks; mutually exclusive with `--fast`) | verify-attestation, stack-media |
| `ai-guard ci --base REF [--head-ref BRANCH]` | CI | Full floor run (plus autonomous PR checks on `<branch_prefix>*`) | ci, autonomy-ci |
| `ai-guard task start SPEC \| --micro [--executor VENDOR/MODEL] [--worktree]` | Human only | Enter the execute phase (optionally in an isolated sibling worktree) | task-workflow, task-worktree |
| `ai-guard task review` | Any | Write the review bundle, enter the review phase | task-workflow |
| `ai-guard task resume` | Any | Review → execute | task-workflow |
| `ai-guard task done [--abort] [--worktree TARGET]` | Human only | Return to idle, clean `.verify/` (and safely remove managed worktree) | task-workflow, task-worktree |
| `ai-guard task status` | Any | Print task state | task-workflow |
| `ai-guard auto start [--executor VENDOR/MODEL]` | Human only | Start an opt-in autonomous session | autonomy |
| `ai-guard auto resume [--spec PATH]` | Human only | Clear `AUTO_STOP` and resume (optionally reset a `stuck`/`needs_human` spec) | autonomy |
| `ai-guard auto next` | Agent / Human | Pick next ready backlog item into a `<branch_prefix><task_id>` worktree | autonomy |
| `ai-guard auto review` | Agent / Human | Run headless cross-vendor reviewer CLI and write `.verify/REVIEW.md` | autonomy |
| `ai-guard auto ship` | Agent / Human | Verify, rebase, commit with trailers, push `<branch_prefix><task_id>`, open PR | autonomy, autonomy-ci |
| `ai-guard auto status` | Any | Print autonomous run and queue status | autonomy |
| `ai-guard auto stop [--reason TEXT]` | Any | Activate `AUTO_STOP` kill switch without deleting worktrees | autonomy |
| `ai-guard auto ci-review --base REF --head-ref BRANCH [--pr N] [--comment]` | CI | Run headless HTTP cross-vendor CI reviewer on `<branch_prefix>*` PRs | autonomy-ci |
| `ai-guard hook HARNESS EVENT` | Harness | Hook entry point | adapters |
| `ai-guard adapters sync [--check]` | Human | Generate or check adapter files | adapters |

The v2 `clean-plan` command is folded into `task done`.

### 2.2 Exit codes

| Code | Meaning |
| :--- | :--- |
| 0 | Pass |
| 1 | Check failed |
| 2 | Usage error |
| 3 | Incompatible or invalid configuration / engine / environment |
| 4 | Internal error |

`ai-guard hook` always exits 0 and communicates through stdout JSON (see adapters spec).

### 2.3 `.blueprint.json` (schema_version 1)

```json
{
  "schema_version": 1,
  "engine": ">=0.1,<0.2",
  "engine_source": "git+https://github.com/OWNER/ai-dev-blueprint",
  "stacks": ["python"],
  "harnesses": ["antigravity", "claude"],
  "source_dirs": ["src/**", "tests/**"],
  "protected_files": [
    ".githooks/*", ".blueprint.json", ".gitattributes", ".gitignore",
    "AGENTS.md", "docs/prompts/*", ".github/workflows/*",
    "pyproject.toml", ".importlinter"
  ],
  "guardrail_allow": [],
  "deny_extra": [],
  "tier1_max_lines": 30
}
```

| Key | Required | Type | Notes |
| :--- | :--- | :--- | :--- |
| `schema_version` | Yes | int | Engine declares supported schemas; MVP supports `{1}` |
| `engine` | Yes | str | Version range (§2.4) |
| `engine_source` | Yes | str | Used in install hints |
| `stacks` | Yes | list[str] | Must be registered in `engine/src/ai_guard/stacks/` |
| `harnesses` | Yes | list[str] | Known adapters; `generic` is implicit |
| `source_dirs` | No | list[glob] | Default `["src/**", "tests/**"]` |
| `protected_files` | Yes | list[glob] | Generated adapter files and `.blueprint.json` are added implicitly |
| `guardrail_allow` | No | list[object] | See guardrails-lock §2.4 |
| `deny_extra` | No | list[regex] | Extra `PreShell` deny patterns; projects can add, never remove |
| `tier1_max_lines` | No | int | Default 30 |
| `media` | No | object | Optional media verification config (`paths` default `[".verify/media/**"]`, stream/duration/codec constraints); see [stack-media.md](stack-media.md) |
| `clean_code` | No | object | Optional Python clean-code gates (`coverage` + `vulture`, both disabled by default); see [clean-code-gates.md](clean-code-gates.md) |
| `autonomy` | No | object | Optional autonomous auto-PR mode (`enabled: false` by default, `review_gates`, `budgets`, `reviewers`, `ci_review`); see [autonomy.md](autonomy.md) and [autonomy-ci.md](autonomy-ci.md) |

Unknown keys → exit 3 naming the key (catches typos). Missing required keys → exit 3.

Names in `stacks` and `harnesses` are checked against the stack registry (from S2) and the adapter registry (from S4). Until a registry exists, only types are validated.

### 2.4 Version-range grammar

```text
range   := clause ("," clause)*
clause  := op version
op      := ">=" | ">" | "<=" | "<" | "=="
version := INT "." INT ["." INT]      # missing patch = 0
```

The engine version has one source: `__version__` in `engine/src/ai_guard/__init__.py`. `pyproject.toml` reads it as a dynamic version (Hatchling `[tool.hatch.version] path`; build-time only, runtime stays stdlib-only). This also works when tests run from source without an install. Any suffix after the third numeric component (for example `.dev0`) is ignored.

### 2.5 Compatibility gate

- Every command except `--version`, `doctor` and `hook` runs the gate first. On failure: exit 3.
- `doctor` reports an incompatibility as `[fail]` and exits 1.
- `hook` on failure: `PreEdit` / `PreShell` deny with the reason; `PostEdit` / `Stop` allow with a warning on stderr.
- Failure message:

  ```text
  ai-guard 0.2.0 does not satisfy engine range ">=0.1,<0.2" in .blueprint.json.
  Install: uv tool install --force "git+https://github.com/OWNER/ai-dev-blueprint@engine-v0.1#subdirectory=engine"
  ```

### 2.6 Repo root

`git rev-parse --show-toplevel`, run from the current directory (for `hook`: the `cwd` from the payload). Not a git repo, git missing, or `.blueprint.json` missing at the root → exit 3.

### 2.7 Distribution and release

- Immutable tag `engine-vX.Y.Z`. Floating tag `engine-vX.Y`, moved to the latest patch on every patch release. Template tag `template-vX.Y.Z`.
- Install on dev machines and in CI: `uv tool install "git+<engine_source>@engine-vX.Y#subdirectory=engine"`.
- Blueprint development only: `uv tool install -e ./engine`.
- Pre-1.0 policy: patch = compatible (new guardrail patterns, bug fixes); minor = may break (schema, CLI). Template default range: `>=0.N,<0.N+1`.
- A new guardrail pattern in a patch release can make previously passing code fail. This is intended (zero-friction hardening).

## 3. Edge cases

- Invalid JSON in `.blueprint.json` → exit 3 with line and column.
- Glob paths written with `\` → normalized to `/`.
- Command run from a subdirectory → repo root is still discovered.
- Range string with spaces → trimmed.
- `.blueprint.json` is read-only (locked) → reading still works.

## 4. File Touch Map

See front-matter `touch`.

## 5. Acceptance criteria

- **Given** engine 0.1.3 and range `>=0.1,<0.2`, **when** `ai-guard check --working` runs, **then** the gate passes.
- **Given** engine 0.2.0 and the same range, **when** any gated command runs, **then** exit 3 with the install hint.
- **Given** engine version `0.1.0.dev0`, **then** it is treated as `0.1.0`.
- **Given** `.blueprint.json` with the unknown key `stack`, **then** exit 3 naming `stack`.
- **Given** the current directory is `src/pkg/`, **then** the repo root resolves correctly.
- With `PYTHONPATH=engine/src`, `python -m unittest discover -s engine/tests -t engine` is green on Windows and Linux (engine-ci `unit` job).

## 6. Atomic TDD steps

1. `test_version.py`: parse and match ranges, including the dev suffix → implement `version.py`.
2. `test_policy.py`: valid, invalid JSON, unknown key, missing key, unsupported schema → implement `policy.py`.
3. `test_cli.py`: argparse dispatch, exit codes, compatibility gate → implement the `cli.py` skeleton. Subcommands not yet built return exit 2 `not implemented`.
4. `pyproject.toml` console script and dynamic version; smoke-test `uv tool install -e ./engine` and `ai-guard --version`.
5. `.github/workflows/engine-ci.yml` `unit` job (matrix `windows-latest`, `ubuntu-latest` × Python 3.10, 3.13).
