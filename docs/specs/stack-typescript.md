---
status: APPROVED
tier: 2
touch:
  - +engine/src/ai_guard/stacks/typescript.py
  - engine/src/ai_guard/stacks/__init__.py
  - engine/src/ai_guard/core/verify.py
  - engine/src/ai_guard/core/guardrails.py
  - engine/src/ai_guard/doctor.py
  - engine/tests/test_verify.py
  - engine/tests/test_doctor.py
  - engine/tests/test_policy.py
  - engine/tests/test_guardrails.py
  - copier.yml
  - template/.blueprint.json.jinja
  - template/.gitignore.jinja
  - template/README.md.jinja
  - template/docs/prompts/00-kickoff.md
  - template/{% if enable_ci %}.github{% endif %}/workflows/ai-guard.yml.jinja
  - +template/{% if 'typescript' in stacks %}package.json{% endif %}.jinja
  - +template/{% if 'typescript' in stacks %}tsconfig.json{% endif %}
  - +template/{% if 'typescript' in stacks %}biome.json{% endif %}
  - +template/{% if 'typescript' in stacks %}.dependency-cruiser.cjs{% endif %}
  - +template/{% if 'typescript' in stacks %}vitest.config.ts{% endif %}
  - +template/{% if 'typescript' in stacks and enable_playwright %}playwright.config.ts{% endif %}
  - +template/{% if 'typescript' in stacks %}src{% endif %}/index.ts
  - +template/{% if 'typescript' in stacks %}src{% endif %}/core/index.ts
  - +template/{% if 'typescript' in stacks %}src{% endif %}/infra/index.ts
  - +template/{% if 'typescript' in stacks %}src{% endif %}/ui/index.ts
  - +template/{% if 'typescript' in stacks %}tests{% endif %}/smoke.test.ts
  - +template/{% if 'typescript' in stacks %}tests{% endif %}/{% if enable_playwright %}e2e{% endif %}/smoke.spec.ts
  - .github/workflows/engine-ci.yml
  - docs/specs/template.md
  - docs/ARCHITECTURE.md
---

# Spec: TypeScript stack preset and multi-stack (`python + typescript`) support

## 1. Scope / Out of scope

**In scope:** TypeScript stack (`engine/src/ai_guard/stacks/typescript.py`) registered in `STACK_REGISTRY`; `npm exec --no --` check execution and Windows `.cmd` executable resolution via `shutil.which` in `verify.py:_default_runner`; actionable `fix:` hints and `ToolMissingError` for `npm`; `@ts-nocheck` coverage in `guardrails.py`; `doctor.py` checks for `node`, `npm`, and `node-modules` when `typescript` is enabled; Copier TypeScript preset (`package.json`, strict `tsconfig.json`, Biome v2 `biome.json`, `.dependency-cruiser.cjs`, `vitest.config.ts`, smoke sources/tests, opt-in Playwright evidence config/script); single-stack (`typescript`) and multi-stack (`python + typescript`) shared-root layout; project CI workflow (`ai-guard.yml.jinja`) and blueprint `engine-ci.yml` smoke matrix expansion; `docs/specs/template.md` and `docs/ARCHITECTURE.md` sync.

**Out of scope:** `pnpm`/`yarn`/`bun` package managers (single fixed `npm` preset); subdirectory monorepo layouts (`web/`/`frontend/`); framework-specific scaffolding (React/Next/Vite); running Playwright inside default `ai-guard verify` or `verify --runtime` (media preset S6.13); changing `.blueprint.json` `schema_version` (remains `1`).

## 2. Data contracts

### 2.1 Stack checks (`stacks/typescript.py`) & runner plumbing (`verify.py`)

- Register `"typescript": TYPESCRIPT_CHECKS` in `STACK_REGISTRY` (`engine/src/ai_guard/stacks/__init__.py`).
- Ordered `CHECKS: list[Check]` in `engine/src/ai_guard/stacks/typescript.py`, using `npm exec --no --` so missing local binaries fail without prompting or downloading:

| name | argv | fast |
| :--- | :--- | :--- |
| `biome-check` | `["npm", "exec", "--no", "--", "biome", "check", "."]` | `True` |
| `depcruise` | `["npm", "exec", "--no", "--", "depcruise", "src", "--config", ".dependency-cruiser.cjs"]` | `True` |
| `tsc` | `["npm", "exec", "--no", "--", "tsc", "--noEmit"]` | `False` |
| `vitest` | `["npm", "exec", "--no", "--", "vitest", "run"]` | `False` |

- `_STACK_FIX_HINTS` in `engine/src/ai_guard/core/verify.py`:
  - `"biome-check"`: `"Fix the lint/formatting violations reported above (or run 'npm exec --no -- biome check --write .'); if dependencies are missing, run 'npm install'."`
  - `"depcruise"`: `"Fix the layer or circular dependency violation so imports respect .dependency-cruiser.cjs."`
  - `"tsc"`: `"Fix the TypeScript compiler errors at the reported file and line numbers (or run 'npm exec --no -- tsc --noEmit')."`
  - `"vitest"`: `"Fix the failing implementation or test assertions so 'npm exec --no -- vitest run' passes."`
- `_default_runner` in `engine/src/ai_guard/core/verify.py`: resolve `cmd[0]` with `shutil.which(cmd[0])` before `subprocess.run` (without `shell=True`) so Windows `.cmd` shims (`npm.cmd`) execute cleanly without triggering PowerShell ExecutionPolicy (`npm.ps1`) errors. If `shutil.which` returns `None` or `FileNotFoundError` occurs for `"npm"`, raise `ToolMissingError("npm not found on PATH; install Node.js 20+ LTS (https://nodejs.org/) to run TypeScript stack checks")` (exit 3 per `engine-cli.md`).

### 2.2 Guardrails & protected files

- Extend `PATTERNS` `ts-ignore` rule in `engine/src/ai_guard/core/guardrails.py` from `@ts-(ignore|expect-error)` to `@ts-(ignore|expect-error|nocheck)`. Keep existing `eslint-disable`, `biome-ignore` (already matches `biome-ignore-all`/`biome-ignore-start`), `todo-hack`, and `js-skip-only` rules unchanged.
- Protected files appended in `template/.blueprint.json.jinja`:
  - When `'typescript' in stacks`: `["package.json", "tsconfig.json", "biome.json", ".dependency-cruiser.cjs", "vitest.config.ts"]`.
  - When `'typescript' in stacks and enable_playwright`: also `"playwright.config.ts"`.
- Lockfile `package-lock.json` is not in `protected_files` (consistent with `uv.lock` in the Python preset), while `package.json` stays protected so agents cannot alter dependencies or scripts without `ai-guard unlock`.
- `.blueprint.json` keeps `schema_version: 1` and `source_dirs: ["src/**", "tests/**"]`.

### 2.3 Single-stack vs multi-stack layout

- Shared root layout for both `["typescript"]` and `["python", "typescript"]`:
  - Root configs: `package.json`, `tsconfig.json`, `biome.json`, `.dependency-cruiser.cjs`, `vitest.config.ts` (and optional `playwright.config.ts`).
  - TypeScript sources and tests: `src/index.ts`, `src/core/index.ts`, `src/infra/index.ts`, `src/ui/index.ts`, `tests/smoke.test.ts` (and optional `tests/e2e/smoke.spec.ts`).
  - Python sources and tests (when `'python' in stacks`): unchanged `src/<package_name>/{__init__.py,core/,infra/,ui/}` and `tests/test_smoke.py`.
- Tool isolation: `tsc`/`biome`/`depcruise`/`vitest` ignore `.py`; `ruff`/`pyright`/`import-linter`/`pytest` ignore `.ts`/`.js`.
- Copier merges conditional `template/{% if 'python' in stacks %}src{% endif %}` and `template/{% if 'typescript' in stacks %}src{% endif %}` into `src/` (and likewise for `tests/`).
- Collision guard in `copier.yml`: when both `'python'` and `'typescript'` are selected, `package_name` validator rejects `"core"`, `"infra"`, and `"ui"` so `src/<package_name>/` never overlaps `src/{core,infra,ui}/`.

### 2.4 TypeScript preset configs

- `package.json.jinja`:
  - `"name"`: kebab-cased from `project_name` (`lower | replace('_', '-') | replace(' ', '-')`).
  - `"private": true`, `"type": "module"`, `"engines": {"node": ">=20"}`.
  - `"scripts"`: `"lint": "biome check ."`, `"format": "biome check --write ."`, `"depcruise": "depcruise src --config .dependency-cruiser.cjs"`, `"typecheck": "tsc --noEmit"`, `"test": "vitest run"`, plus `"test:e2e": "playwright test"` when `enable_playwright` is true.
  - `"devDependencies"`: `@biomejs/biome` (`^2.0.0`), `dependency-cruiser` (`^16.0.0` or current compatible major), `typescript` (`^5.7.0`), `vitest` (`^3.0.0`), `@types/node` (`^22.0.0`), plus `@playwright/test` (`^1.50.0`) when `enable_playwright` is true.
- `tsconfig.json`:
  - Strict compiler options: `"target": "ES2022"`, `"module": "ESNext"`, `"moduleResolution": "Bundler"`, `"strict": true`, `"noUncheckedIndexedAccess": true`, `"exactOptionalPropertyTypes": true`, `"noImplicitOverride": true`, `"noImplicitReturns": true`, `"noFallthroughCasesInSwitch": true`, `"verbatimModuleSyntax": true`, `"isolatedModules": true`, `"skipLibCheck": true`, `"noEmit": true`, `"types": ["node"]`, `"include": ["src", "tests"]`.
- `biome.json` (Biome v2 schema):
  - `"$schema": "https://biomejs.dev/schemas/2.0.0/schema.json"`.
  - `"files": {"includes": ["src/**", "tests/**", "!**/node_modules", "!**/.venv", "!**/.verify", "!**/dist"]}` (scoped to `src/**` and `tests/**` so Biome never fails on `package-lock.json`, `.blueprint.json`, or generated adapter files such as `.opencode/plugins/ai-guard.js`).
  - `"linter": {"enabled": true, "rules": {"recommended": true, "suspicious": {"noExplicitAny": "error"}, "correctness": {"noUnusedVariables": "error", "noUnusedImports": "error"}, "complexity": {"noExcessiveCognitiveComplexity": {"level": "error", "options": {"maxAllowedComplexity": 15}}}}}`.
  - `"formatter": {"enabled": true, "indentStyle": "space", "indentWidth": 2}`.
- `.dependency-cruiser.cjs` (CommonJS so it loads cleanly under `"type": "module"`):
  - `forbidden`:
    - `core-no-infra-or-ui`: `severity: "error"`, `from: { path: "^src/core" }`, `to: { path: "^src/(infra|ui)" }`.
    - `no-circular`: `severity: "error"`, `from: {}`, `to: { circular: true }`.
  - `options`: `doNotFollow: { path: "node_modules" }`, `tsPreCompilationDeps: true`, `tsConfig: { fileName: "./tsconfig.json" }`, `includeOnly: "^src"`.
- `vitest.config.ts`:
  - `defineConfig` with `test.include: ["tests/**/*.test.{ts,tsx}"]` and `test.exclude: [...configDefaults.exclude, "**/e2e/**"]` so Playwright specs never collide with Vitest.
- Smoke files:
  - `src/core/index.ts` exports a typed pure helper (e.g., `export function greeting(name: string): string`).
  - `src/infra/index.ts` and `src/ui/index.ts` export minimal typed markers (`export const INFRA_READY = true;` / `export const UI_READY = true;`) so all layer directories exist in fresh repos without circular or forbidden imports.
  - `src/index.ts` re-exports from `./core/index.js` (or `./core/index`).
  - `tests/smoke.test.ts` imports `greeting` via `vitest` (`describe`/`it`/`expect`) and asserts its output so `biome-check`, `depcruise`, `tsc`, and `vitest` all pass out of the box.

### 2.5 Opt-in Playwright evidence (S6.11 merged into S6.10)

- Copier question `enable_playwright`: `type: bool`, `default: false`, `when: "{{ 'typescript' in stacks }}"`.
- When `enable_playwright` is true:
  - Render protected `playwright.config.ts` with `testDir: "./tests/e2e"`, `outputDir: ".verify/playwright/test-results"`, `reporter: [["list"], ["html", { outputFolder: ".verify/playwright/report", open: "never" }]]`, and `use: { trace: "retain-on-failure", screenshot: "only-on-failure" }`.
  - Render `tests/e2e/smoke.spec.ts` (minimal `@playwright/test` spec verifying Playwright configuration and `.verify/playwright/` artifact path).
  - Add `@playwright/test` to `devDependencies` and `"test:e2e": "playwright test"` to `package.json`.
- Artifacts remain inside `.verify/` (gitignored and blocked from staging by `verify-staged`). Playwright is not executed inside default `ai-guard verify` (avoids requiring browser binaries in offline/headless/unit CI); run on demand via `npm run test:e2e` after `npx playwright install`.

### 2.6 Copier questions, `_tasks`, `.gitignore`, README & prompts

- `copier.yml`:
  - `stacks.choices: [python, typescript]`, `default: [python]`.
  - `package_name`: add `when: "{{ 'python' in stacks }}"` and update validator to reject `core`, `infra`, and `ui` when `'typescript' in stacks`.
  - Add `enable_playwright`: `type: bool`, `default: false`, `when: "{{ 'typescript' in stacks }}"`.
  - Add copy-only `_task` before `ai-guard adapters sync` and `ai-guard lock`:
    - `command: "npm install"`, `when: "{{ _copier_operation == 'copy' and 'typescript' in stacks }}"`.
- `template/.gitignore.jinja`: when `'typescript' in stacks`, append `node_modules/`, `dist/`, `coverage/`, `*.tsbuildinfo`.
- `template/README.md.jinja`: add `npm install` setup step when `'typescript' in stacks`, plus an optional Playwright note (`npx playwright install` + `npm run test:e2e`) when `enable_playwright` is true.
- `template/docs/prompts/00-kickoff.md`: mention `.dependency-cruiser.cjs` alongside `.importlinter` for architecture boundary updates.

### 2.7 Doctor diagnostics (`doctor.py`)

When `policy is not None and "typescript" in policy.stacks`, add stack checks (using `probes.which` for deterministic testing):

| Check | Mode | Pass (`ok`) | Failure (`fail`) & `fix:` |
| :--- | :--- | :--- | :--- |
| `node` | Local & `--ci` | Path returned by `which("node")` | `node not found on PATH` — `fix: Install Node.js 20+ LTS (https://nodejs.org/) and ensure 'node' is on PATH.` |
| `npm` | Local & `--ci` | Path returned by `which("npm")` | `npm not found on PATH` — `fix: Install Node.js 20+ LTS (includes npm) and ensure 'npm' is on PATH.` |
| `node-modules` | Local only | `package.json` and `node_modules/` exist | Missing `package.json` → `fix: Create package.json (or re-generate the typescript stack) and run 'npm install'.`; missing `node_modules/` → `fix: Run 'npm install' from the repository root to install TypeScript dependencies.` |

In `--ci` mode, `node` and `npm` are checked while `node-modules` is skipped because the CI workflow runs `npm ci`/`npm install` immediately before `ai-guard ci` and executes the checks directly.

### 2.8 CI workflows

- `template/{% if enable_ci %}.github{% endif %}/workflows/ai-guard.yml.jinja`:
  - When `'typescript' in stacks`, add `actions/setup-node@v4` with `node-version: "22"` and install dependencies (`if [ -f package-lock.json ]; then npm ci; else npm install; fi`) before `ai-guard ci`.
- `.github/workflows/engine-ci.yml`:
  - Add `actions/setup-node@v4` (`node-version: "22"`) to the `smoke` job.
  - Run smoke checks for `python`, `typescript`, and `python + typescript` (including `ai-guard doctor --ci`, `ai-guard verify`, read-only protected files, pre-commit catching `# noqa` and `@ts-ignore`/`biome-ignore`/`.only(`, and `ai-guard ci` catching bypassed commits).

## 3. Edge cases

- Windows `.cmd` shims (`npm.cmd`) vs PowerShell ExecutionPolicy (`npm.ps1`): resolving `cmd[0]` via `shutil.which` without `shell=True` executes `npm.cmd` directly across PowerShell and Git Bash.
- `npm exec --no --`: prevents interactive prompts or registry downloads when `node_modules` is missing or incomplete.
- Biome v2 scoping (`files.includes: ["src/**", "tests/**"]`): avoids false lint/format failures on `package-lock.json`, `.blueprint.json`, `.opencode/plugins/ai-guard.js`, and adapter JSON files.
- Copier 9 `_tasks` replay: keeping `npm install` gated on `_copier_operation == 'copy'` avoids running `npm install` inside temporary `old_copy`/`new_copy` directories during `copier update`.
- Multi-stack `package_name` collision: Copier validator blocks `core`, `infra`, and `ui` when both `python` and `typescript` are enabled so `src/<package_name>/` never collides with `src/{core,infra,ui}/`.
- TypeScript-only projects (`'python' not in stacks`): skip `package_name` prompt and render zero Python files.
- Vitest vs Playwright isolation: `vitest.config.ts` excludes `**/e2e/**` and restricts `include` to `tests/**/*.test.{ts,tsx}`.
- `.verify/playwright/`: remains gitignored and blocked from staging by `verify-staged`.
- `tsconfig.json` `moduleResolution: "Bundler"` vs Node `NodeNext`: projects emitting compiled JS for Node can unlock and switch to `NodeNext`.
- Missing `node`, `npm`, or `node_modules`: `verify` exits 3 (`ToolMissingError`) on missing `npm` and `doctor` reports `[fail]` with actionable `fix:`.

## 4. File Touch Map

See front-matter `touch`.

## 5. Acceptance criteria

- **Given** `STACK_REGISTRY` and `policy.py`, **when** `.blueprint.json` has `stacks: ["typescript"]` or `stacks: ["python", "typescript"]`, **then** `policy.py` accepts it and `get_stack_checks` returns the 4 TypeScript checks in order (`biome-check`, `depcruise` fast; `tsc`, `vitest` full).
- **Given** `verify.py` `_default_runner`, **when** `npm` is missing on `PATH`, **then** `run_verify` raises `ToolMissingError` (exit 3) with a Node.js LTS install hint; **when** any of `biome-check`, `depcruise`, `tsc`, or `vitest` fails, **then** `format_stack_failure` emits a non-empty `fix:` hint.
- **Given** `guardrails.py`, **when** added lines in `src/**` or `tests/**` contain `@ts-ignore`, `@ts-expect-error`, `@ts-nocheck`, `biome-ignore`, `biome-ignore-all`, or `.only(`/`.skip(`, **then** `scan_file_diffs` flags them with actionable `fix:` hints.
- **Given** `doctor.py` with `"typescript"` in `policy.stacks`, **when** `node`, `npm`, `package.json`, or `node_modules/` is missing, **then** `doctor` emits `[fail]` with concrete `fix:`; when all exist, `doctor` emits `[ok]`; when `"typescript"` is not enabled, those checks are omitted.
- **Given** `copier copy --trust --defaults --data project_name=ts-demo --data stacks='["typescript"]'`, **then** zero Python files are rendered, `npm install` and `ai-guard lock` succeed, `ai-guard verify` passes (writing `.verify/REPORT.md`), TS config files are read-only, and pre-commit + `ai-guard ci` reject `@ts-ignore`, `biome-ignore`, and `.only(`.
- **Given** `copier copy --trust --defaults --data project_name=multi-demo --data stacks='["python", "typescript"]'`, **then** `ai-guard doctor`, `ai-guard verify` (all 9 checks: 5 Python + 4 TypeScript), pre-commit catching both `# noqa` and `@ts-ignore`, and `ai-guard ci` pass on Windows and Ubuntu in `engine-ci.yml`.
- **Given** `enable_playwright=true` with `typescript`, **then** protected `playwright.config.ts` (targeting `.verify/playwright/`), `tests/e2e/smoke.spec.ts`, and `package.json` `test:e2e` script are rendered, and default `ai-guard verify` passes without browser binaries installed.

## 6. Atomic TDD steps

1. **S6.9 (Engine):** Add `engine/src/ai_guard/stacks/typescript.py`, register `"typescript"` in `STACK_REGISTRY`, update `verify.py` (`shutil.which` executable resolution, `npm` `ToolMissingError`, `_STACK_FIX_HINTS`), extend `guardrails.py` (`@ts-nocheck`), add `doctor.py` `node`/`npm`/`node-modules` checks, and add unit tests in `test_verify.py`, `test_doctor.py`, `test_policy.py`, and `test_guardrails.py`.
2. **S6.10 (Template + merged S6.11 Playwright opt-in):** Update `copier.yml` (`stacks.choices`, `package_name` gating/collision guard, `enable_playwright`, copy-only `npm install`), add TypeScript preset configs/smoke files and opt-in Playwright config/spec/script, update `.blueprint.json.jinja`, `.gitignore.jinja`, `README.md.jinja`, `00-kickoff.md`, `ai-guard.yml.jinja`, `docs/specs/template.md`, and `docs/ARCHITECTURE.md`.
3. **S6.12 (Multi-stack E2E & CI):** Run live Copier smoke verification for `typescript` and `python + typescript` (Windows + Linux) and expand `.github/workflows/engine-ci.yml` smoke matrix.
