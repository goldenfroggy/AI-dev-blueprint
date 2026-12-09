---
status: APPROVED
tier: 2
touch:
  - +engine/src/ai_guard/core/ci.py
  - engine/src/ai_guard/cli.py
  - +engine/tests/test_ci.py
  - +template/{% if enable_ci %}.github{% endif %}/workflows/ai-guard.yml.jinja
  - +.github/workflows/engine-ci.yml
---

# Spec: CI floor

## 1. Scope / Out of scope

**In scope:** The `ai-guard ci` command; the project workflow template (GitHub Actions); the blueprint's own `engine-ci` workflow; branch protection guidance.

**Out of scope:** GitLab and other CI providers; private-repo authentication (blueprint repo is public as of S5.0).

## 2. Data contracts

### 2.1 `ai-guard ci --base REF [--head-ref BRANCH]`

1. Compatibility gate.
2. `doctor --ci` checks (version, schema, adapter drift). In S2, version and schema are already checked by step 1 and adapter drift is a no-op until S4 wires `doctor --ci` / `adapters sync --check`.
3. `check --range`:
   - When `REF` equals the empty-tree SHA `4b825dc642cb6eb9a060e54bf8d69288fbee4904`, pass two-dot `REF..HEAD` (three-dot `...` fails with exit 128 on tree objects); for normal commit refs use `REF...HEAD`.
   - Guardrail pattern findings → failure.
   - Protected-file changes → notice, not failure. The list is printed and, if `GITHUB_STEP_SUMMARY` is set, appended to it.
   - hooksPath and `.verify/` checks are skipped (not meaningful in CI).
4. Stack checks: `ai-guard ci` runs all stack checks directly without writing `REPORT.md` and without running `--working` guardrails, task gates, or `core.hooksPath` (step 3 already covers guardrails via `--range`, and CI does not set `core.hooksPath`).
5. Autonomous PR gate (when `autonomy.enabled` is `true` and `--head-ref` matches `autonomy.branch_prefix`): runs `verify_autonomous_pr` enforcing the 5 `AI-*` trailers, cross-vendor `AI-Reviewer`, range `AI-Fingerprint`, `APPROVED` Tier 2 `AI-Spec`, `spec.touch` scope, and zero protected-file overlap; see [autonomy-ci.md](autonomy-ci.md).

Exit 1 if any step fails.

### 2.2 Project workflow (`template/.github/workflows/ai-guard.yml.jinja`)

```yaml
name: ai-guard
on:
  pull_request:
  push:
    branches: [main]
jobs:
  ai-guard:
    runs-on: ubuntu-latest
    permissions:
      contents: read
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - uses: astral-sh/setup-uv@v6
      - run: uv tool install "{{ engine_source }}@engine-v{{ engine_series }}#subdirectory=engine"
{%- if 'python' in stacks %}
      - run: uv sync
{%- endif %}
{%- if 'typescript' in stacks %}
      - uses: actions/setup-node@v4
        with:
          node-version: "22"
      - name: Install TypeScript dependencies
        shell: bash
        run: |
          if [ -f package-lock.json ]; then
            npm ci
          else
            npm install
          fi
{%- endif %}
{%- if 'csharp' in stacks %}
      - uses: actions/setup-dotnet@v4
        with:
          global-json-file: global.json
      - name: Restore C# dependencies
        shell: bash
        run: |
          if find src tests -name packages.lock.json -print -quit 2>/dev/null | grep -q .; then
            dotnet restore --locked-mode
          else
            dotnet restore
          fi
{%- endif %}
      - name: Resolve base
        id: base
        shell: bash
        run: |
          if [ "${{ '{{' }} github.event_name {{ '}}' }}" = "pull_request" ]; then
            echo "ref=origin/${{ '{{' }} github.base_ref {{ '}}' }}" >> "$GITHUB_OUTPUT"
          elif [ "${{ '{{' }} github.event.before {{ '}}' }}" != "0000000000000000000000000000000000000000" ]; then
            echo "ref=${{ '{{' }} github.event.before {{ '}}' }}" >> "$GITHUB_OUTPUT"
          else
            echo "ref=4b825dc642cb6eb9a060e54bf8d69288fbee4904" >> "$GITHUB_OUTPUT"
          fi
      - run: ai-guard ci --base "${{ '{{' }} steps.base.outputs.ref {{ '}}' }}" --head-ref "${{ '{{' }} github.head_ref {{ '}}' }}"
```

- GitHub expressions are escaped from Jinja as shown.
- The engine series appears both here and in `.blueprint.json`. If they diverge, the compatibility gate fails loudly.
- When `enable_autonomy` is `true`, `ai-review.yml.jinja` (`ai-guard/review`) and `ai-red-main.yml.jinja` are also rendered; see [autonomy-ci.md](autonomy-ci.md).

### 2.3 Branch protection (documented in the template README)

Mark `ai-guard / ai-guard` as a required status check on `main`. For autonomous mode, configure the three GitHub Rulesets (`base`, `refs/tags/*`, `<branch_prefix>*`) detailed in [autonomy-ci.md](autonomy-ci.md) §2.6. This is a recommendation; the engine verifies protection read-only and does not configure GitHub.

### 2.4 Blueprint workflow (`.github/workflows/engine-ci.yml`)

| Job | Matrix | Steps |
| :--- | :--- | :--- |
| `unit` | `windows-latest`, `ubuntu-latest` × Python 3.10, 3.13 | `env: PYTHONPATH: engine/src`; `python -m unittest discover -s engine/tests -t engine` (owned by engine-cli spec) |
| `smoke` | `windows-latest`, `ubuntu-latest` × `preset: [python, typescript, multi, csharp, multi-csharp]` | Install uv, Node 22, and conditional .NET 10; `uv tool install -e ./engine`; `uv tool install copier`; for each preset render via `copier copy --trust --defaults --vcs-ref HEAD --data-file <answers> . <tmp>/smoke-<preset>`; verify `core.hooksPath=.githooks`, `ai-guard doctor`, `ai-guard doctor --ci`, `ai-guard verify` (`REPORT.md` + `.copier-answers.yml`), read-only protected files, clean `ai-guard ci`, and negative pre-commit + `--no-verify` CI guardrail checks with `fix:` hints |

`ubuntu-latest` stands in for real Linux machines and WSL. WSL-specific behavior (drvfs `/mnt/*`) is tested manually in S5.

## 3. Edge cases

- Shallow clone → `fetch-depth: 0` is required for `REF...HEAD`.
- First push of a new branch (`before` = zeros) → empty-tree base, so `ai-guard ci` uses two-dot `REF..HEAD` and scans the whole tree.
- A force-push where `before` no longer exists → `check --range` fails with exit 3 `base not found`. Accepted; rerun on a PR.
- The blueprint repo is private → installing the engine fails; resolved in S5.0 by publishing the blueprint repo publicly; private forks remain out of scope.

## 4. File Touch Map

See front-matter `touch`.

## 5. Acceptance criteria

- **Given** a PR that adds `# noqa` in `src/`, **then** the `ai-guard` job fails.
- **Given** a PR that modifies `pyproject.toml` only, **then** the job passes and the summary lists the protected change.
- **Given** a manual edit of a generated adapter file, **then** the job fails with drift.
- **Given** an engine installed outside the range, **then** the job fails with exit 3.
- `engine-ci` is green on both OS for `unit` and `smoke`.

## 6. Atomic TDD steps

1. `ci.py` orchestration with stubbed steps (exit-code aggregation, summary writing).
2. `--range` notice mode for protected files (extends guardrails).
3. Workflow template rendered in the smoke job; YAML parsed and linted (`actionlint` optional, manual).
4. `engine-ci.yml` `unit` job (S1), then the `smoke` job (S2).
