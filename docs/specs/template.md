---
status: APPROVED
tier: 2
touch:
  - +copier.yml
  - +template/**
---

# Spec: Copier template and Python / TypeScript / C# / Media presets

## 1. Scope / Out of scope

**In scope:** `copier.yml` questions and tasks; the rendered file set; outlines for `AGENTS.md`, prompts and the spec template; the Python preset, TypeScript/Playwright integration (detailed in [stack-typescript.md](stack-typescript.md)), the C# (.NET 10) preset (detailed in [stack-csharp.md](stack-csharp.md)), and the Media preset (detailed in [stack-media.md](stack-media.md)); smoke files so that `verify` is green right after generation.

**Out of scope:** Adapter-generated files (produced by `ai-guard adapters sync`, see adapters spec); the CI workflow content (ci spec).

## 2. Data contracts

### 2.1 `copier.yml`

```yaml
_min_copier_version: "9.5"
_subdirectory: template
_tasks:
  - command: "git init"
    when: "{{ _copier_operation == 'copy' }}"
  - command: "git config core.hooksPath .githooks"
    when: "{{ _copier_operation == 'copy' }}"
  - command: "uv sync"
    when: "{{ _copier_operation == 'copy' and 'python' in stacks }}"
  - command: "npm install"
    when: "{{ _copier_operation == 'copy' and 'typescript' in stacks }}"
  - command: "dotnet restore"
    when: "{{ _copier_operation == 'copy' and 'csharp' in stacks }}"
  - command: "ai-guard adapters sync"
    when: "{{ _copier_operation == 'copy' }}"
  - command: "ai-guard lock"
    when: "{{ _copier_operation == 'copy' }}"

project_name:
  type: str
stacks:
  type: str
  multiselect: true
  choices: [python, typescript, csharp, media]
  default: [python]
package_name:
  type: str
  when: "{{ 'python' in stacks }}"
  default: "{{ project_name | lower | replace('-', '_') | replace(' ', '_') }}"
  validator: "{% if not package_name.isidentifier() %}package_name must be a valid Python identifier{% elif 'typescript' in stacks and package_name in ['core', 'infra', 'ui'] %}package_name cannot be 'core', 'infra', or 'ui' when typescript stack is enabled{% endif %}"
enable_clean_code_gates:
  type: bool
  default: false
  when: "{{ 'python' in stacks }}"
enable_playwright:
  type: bool
  default: false
  when: "{{ 'typescript' in stacks }}"
csharp_project_name:
  type: str
  when: "{{ 'csharp' in stacks }}"
  default: "{%- set parts = project_name.replace('-', ' ').replace('_', ' ').split() -%}{%- for p in parts -%}{{ p[0] | upper }}{{ p[1:] }}{%- endfor -%}"
  validator: "{% if not (csharp_project_name.isidentifier() and csharp_project_name.isascii()) %}csharp_project_name must be a valid ASCII C# identifier{% endif %}"
harnesses:
  type: str
  multiselect: true
  choices: [antigravity, claude, gemini_cli, codex, cursor, opencode]
  default: [antigravity, claude]
engine_series:
  type: str
  default: "0.1"
  help: Engine minor series. Renders the range in .blueprint.json and the tag in the CI workflow.
engine_source:
  type: str
  default: "git+https://github.com/goldenfroggy/AI-guard"
enable_ci:
  type: bool
  default: true
enable_autonomy:
  type: bool
  default: false
  help: "Opt-in autonomous auto-PR mode (off by default; requires human 'ai-guard auto start' per session)."
```

- `_tasks` need `copier copy --trust`.
- Copier 9 replays `_tasks` inside non-git temporary directories (`old_copy` / `new_copy`) during `copier update`, so all `_tasks` are gated to `_copier_operation == 'copy'`. Update sequence: `ai-guard unlock` → `copier update --trust --vcs-ref <tag>` → `ai-guard adapters sync` (if needed) → `ai-guard verify` → commit → `ai-guard lock` (projects updating from `<= template-v0.1.2` pass `--skip-tasks` once).
- The first commit after `copy` passes the protected check because the repo has no `HEAD` yet.
- The rendered engine range is `>=<series>,<<series with minor + 1>`, for example `>=0.1,<0.2` (or `>=0.1.6,<0.2` when `enable_autonomy` and `engine_series == '0.1'`, taking precedence over `>=0.1.5,<0.2` for `'csharp' in stacks`).

### 2.2 Rendered file set

```text
template/
├── {{ _copier_conf.answers_file }}.jinja  # Copier answers file (.copier-answers.yml) for `copier update`
├── .blueprint.json.jinja
├── .gitattributes                  # "* text=auto eol=lf"
├── .gitignore.jinja                # .verify/ + per-stack ignores
├── README.md.jinja                 # Setup, workflow overview, GitHub branch protection (ci.md §2.3)
├── AGENTS.md
├── .githooks/
│   ├── pre-commit                    # "#!/bin/sh" + "exec ai-guard check --staged"
│   └── {% if enable_autonomy %}pre-push{% endif %}  # "#!/bin/sh" + "exec ai-guard check --pre-push \"$@\""
├── {% if enable_ci %}.github{% endif %}/workflows/
│   ├── ai-guard.yml.jinja
│   ├── {% if enable_autonomy is defined and enable_autonomy %}ai-review.yml{% endif %}.jinja
│   └── {% if enable_autonomy is defined and enable_autonomy %}ai-red-main.yml{% endif %}.jinja
├── docs/
│   ├── ARCHITECTURE.md             # Module map and forbidden cross-imports (filled at kickoff)
│   ├── FEATURE_MAP.md
│   ├── {% if enable_autonomy %}BACKLOG.md{% endif %}  # Starter autonomous queue (not in protected_files)
│   ├── specs/_TEMPLATE.md
│   └── prompts/
│       ├── 00-kickoff.md
│       ├── 01-interview.md
│       ├── 02-review.md
│       └── {% if enable_autonomy %}03-autonomous.md{% endif %}
├── {% if 'python' in stacks %}pyproject.toml{% endif %}.jinja
├── {% if 'python' in stacks %}.importlinter{% endif %}.jinja
├── {% if 'python' in stacks %}src{% endif %}/{{ package_name }}/
│   ├── __init__.py
│   ├── core/__init__.py
│   ├── infra/__init__.py
│   └── ui/__init__.py
├── {% if 'python' in stacks %}tests{% endif %}/test_smoke.py.jinja
├── {% if 'typescript' in stacks %}package.json{% endif %}.jinja
├── {% if 'typescript' in stacks %}tsconfig.json{% endif %}
├── {% if 'typescript' in stacks %}biome.json{% endif %}
├── {% if 'typescript' in stacks %}.dependency-cruiser.cjs{% endif %}
├── {% if 'typescript' in stacks %}vitest.config.ts{% endif %}
├── {% if 'typescript' in stacks and enable_playwright %}playwright.config.ts{% endif %}
├── {% if 'typescript' in stacks %}src{% endif %}/
│   ├── index.ts
│   ├── core/index.ts
│   ├── infra/index.ts
│   └── ui/index.ts
├── {% if 'typescript' in stacks %}tests{% endif %}/
│   ├── smoke.test.ts
│   └── {% if enable_playwright %}e2e{% endif %}/smoke.spec.ts
├── {% if 'csharp' in stacks %}global.json{% endif %}
├── {% if 'csharp' in stacks %}Directory.Build.props{% endif %}
├── {% if 'csharp' in stacks %}Directory.Packages.props{% endif %}
├── {% if 'csharp' in stacks %}.editorconfig{% endif %}
├── {% if 'csharp' in stacks %}{{ csharp_project_name }}.slnx{% endif %}.jinja
├── {% if 'csharp' in stacks %}src{% endif %}/
│   ├── {{ csharp_project_name }}.Core/
│   │   ├── {{ csharp_project_name }}.Core.csproj.jinja
│   │   └── Greeter.cs.jinja
│   ├── {{ csharp_project_name }}.Infra/
│   │   ├── {{ csharp_project_name }}.Infra.csproj.jinja
│   │   └── InfraMarker.cs.jinja
│   └── {{ csharp_project_name }}.Ui/
│       ├── {{ csharp_project_name }}.Ui.csproj.jinja
│       └── UiMarker.cs.jinja
└── {% if 'csharp' in stacks %}tests{% endif %}/{{ csharp_project_name }}.Tests/
    ├── {{ csharp_project_name }}.Tests.csproj.jinja
    └── SmokeTests.cs.jinja
```

Windows: Git for Windows runs `.githooks/pre-commit` through its bundled `sh`. `ai-guard` must be on PATH (the uv tool bin directory).

- When `'csharp' in stacks`, `.blueprint.json` emits `"engine": ">=0.1.5,<0.2"` (for `engine_series == '0.1'`) and appends `global.json`, `Directory.Build.props`, `Directory.Packages.props`, `.editorconfig`, `{{ csharp_project_name }}.slnx`, `src/**/*.csproj`, and `tests/**/*.csproj` to `protected_files`; `.gitignore` ignores `bin/`, `obj/`, `TestResults/`, `*.user`, `*.suo`, and `.vs/` (keeping `packages.lock.json` tracked); and `biome.json` (when `'typescript' in stacks`) excludes `!**/bin`, `!**/obj`, and `!**/packages.lock.json`.

- When `'media' in stacks`, `.blueprint.json` emits `"media": {"paths": [".verify/media/**"]}` and `README.md` documents FFmpeg and `ai-guard verify --runtime`, with no additional stack source files rendered.
- When `'python' in stacks and enable_clean_code_gates`, `.blueprint.json` emits `"clean_code"` enabling `coverage` (`min_percent: 80`) and `vulture` (`min_confidence: 80`), `pyproject.toml` appends `"pytest-cov"` and `"vulture"` to `[dependency-groups] dev`, `.gitignore` includes `.coverage` / `.coverage.*`, and `README.md` documents the clean-code gates.
- When `enable_autonomy` is `true`, `.blueprint.json` raises `engine` to `>=0.1.6,<0.2` (for `engine_series == '0.1'`) and emits `"autonomy"` (`enabled: true`, `merge: "manual"`, `review_gates: ["local"]`, `executor: null`, `reviewers: {}`), while rendering `.githooks/pre-push`, `docs/BACKLOG.md` (not in `protected_files`; locked by `PreEdit` during active runs), `docs/prompts/03-autonomous.md`, `ai-review.yml` / `ai-red-main.yml` (when `enable_ci`), and the autonomous setup guide in `README.md`. When `false` (default), none of these are emitted.

### 2.3 `AGENTS.md` outline (< 120 lines, English)

1. Roles: `[Planner]`, `[Executor]`, `[Reviewer]` and their inputs and outputs.
2. Tiers: Tier 1 (micro, ≤ `tier1_max_lines`) versus Tier 2 (Spec). When code may be written: only in the execute phase.
3. Phase commands and who runs them (human-only: `task start`, `task done`, `unlock`, `git commit`, `git push`).
4. Executor loop: TDD → `ai-guard verify` → at most 3 self-fix attempts → otherwise stop and report.
5. Safety valves: Stop-on-Ambiguity; Config Immutability (protected files, permissions, tests, commits).
6. Reviewer protocol: fresh context, read only `.verify/REVIEW_BUNDLE.md`, write `.verify/REVIEW.md`.
7. Autonomous mode (opt-in): concise pointer to `auto start`/`resume`, `auto next` → `verify` → `auto review` → `auto ship`, `auto stop`/`status`.
8. Pointers: `docs/ARCHITECTURE.md`, `docs/specs/`, `docs/prompts/`, `docs/BACKLOG.md` (when enabled).

The guardrail pattern list is **not** repeated in `AGENTS.md`; the engine enforces it.

### 2.4 Prompts outline

| File | Role | Output |
| :--- | :--- | :--- |
| `00-kickoff.md` | `[Planner]` | Fill `docs/ARCHITECTURE.md`; propose `.importlinter` / `.dependency-cruiser.cjs` / `*.csproj` `<ProjectReference>` boundaries (the human unlocks to apply) |
| `01-interview.md` | `[Planner]` | Reverse interview, then `docs/specs/<feature>.md` with `status: DRAFT` and a complete `touch` list |
| `02-review.md` | `[Reviewer]` | Checklist (spec conformance, test quality, scope, edge cases, evidence) and the `REVIEW.md` format |
| `03-autonomous.md` | `[Executor]` | Opt-in autonomous loop runbook for hookless harnesses and unattended sessions (`auto next` → `verify` → `auto review` → `auto ship`) |

### 2.5 `docs/specs/_TEMPLATE.md`

Front-matter `status: DRAFT`, `tier: 2`, `touch:` (task-workflow §2.2), followed by the 6 mandatory sections.

### 2.6 Python preset

`pyproject.toml.jinja`:

- `requires-python = ">=3.10"` and `hatchling` build backend (`[tool.hatch.build.targets.wheel] packages = ["src/{{ package_name }}"]`) so `uv sync` installs the package for `pytest`, `pyright`, and `import-linter`.
- Dev dependency group: `ruff`, `pyright`, `pytest`, `import-linter` (plus `"pytest-cov"` and `"vulture"` when `enable_clean_code_gates` is true; optional: `hypothesis`).
- Ruff: `select = ["E", "F", "W", "I", "B", "UP", "BLE", "SIM", "C90", "N", "ARG", "PLR"]` (`E722` + `BLE001` ban bare and blind `except`; `C90`/`N`/`ARG`/`PLR` enforce complexity/naming/size limits with `max-complexity = 10`, `max-args = 6`, `max-branches = 12`, `max-statements = 50`; `tests/**` ignores `PLR2004`, `ARG`).
- Pyright: `typeCheckingMode = "strict"`, `include = ["src", "tests"]`.
- Pytest: `testpaths = ["tests"]`, `addopts = "-q --strict-markers"`.

`.importlinter.jinja`: a `forbidden` contract. Source `{{ package_name }}.core`; forbidden modules `{{ package_name }}.infra` and `{{ package_name }}.ui`.

`tests/test_smoke.py`: imports the package and asserts a trivial property, so `pytest` and `pyright` pass on a fresh project.

## 3. Edge cases

- `harnesses` empty → only the floor applies (`generic`).
- `enable_ci: false` → no workflow file; `.github/workflows/*` stays in `protected_files` (harmless).
- `package_name` is not a valid Python identifier (or `csharp_project_name` is not a valid ASCII C# identifier) → Copier validator error.
- Generation on Windows: `.gitattributes` keeps hooks with LF endings.
- Windows authoring: `template/.githooks/pre-commit` (and `template/.githooks/{% if enable_autonomy %}pre-push{% endif %}`) must be tracked in git with mode `100755` (`git update-index --chmod=+x ...`) so POSIX/Linux git executes the hooks instead of ignoring them.

## 4. File Touch Map

See front-matter `touch`.

## 5. Acceptance criteria

- **Given** `copier copy --trust --defaults --data project_name=demo <blueprint> demo`, **then** in `demo`: `git config core.hooksPath` = `.githooks`; `.copier-answers.yml` is rendered and included among the read-only protected files; `ai-guard verify` is green and writes `REPORT.md`.
- `AGENTS.md` has fewer than 120 lines.
- Asking a harness *"What is the workflow for a Tier 2 feature and when are you allowed to write code?"* returns an answer consistent with `AGENTS.md`.
- **Given** `stacks` without `python`, **then** no Python files are rendered.

## 6. Atomic TDD steps

1. `copier.yml` + minimal template; the smoke job renders it in `engine-ci`.
2. `.blueprint.json.jinja` validated by `ai-guard` policy loading.
3. Python preset + smoke files; `verify` green in the smoke job.
4. `AGENTS.md`, prompts and the spec template (manual review against §2.3–§2.5).
5. `_tasks` including `lock`; assert read-only in the smoke job.
