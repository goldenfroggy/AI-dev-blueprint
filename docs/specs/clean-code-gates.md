---
status: APPROVED
tier: 2
touch:
  - engine/src/ai_guard/core/policy.py
  - engine/src/ai_guard/core/guardrails.py
  - engine/src/ai_guard/stacks/__init__.py
  - engine/src/ai_guard/stacks/python.py
  - engine/src/ai_guard/core/verify.py
  - engine/src/ai_guard/core/ci.py
  - +engine/tests/test_clean_code.py
  - engine/tests/test_policy.py
  - engine/tests/test_guardrails.py
  - engine/tests/test_verify.py
  - engine/tests/test_ci.py
  - copier.yml
  - template/.blueprint.json.jinja
  - template/.gitignore.jinja
  - template/README.md.jinja
  - template/{% if 'python' in stacks %}pyproject.toml{% endif %}.jinja
  - docs/specs/engine-cli.md
  - docs/specs/guardrails-lock.md
  - docs/specs/verify-attestation.md
  - docs/specs/template.md
  - docs/ARCHITECTURE.md
---

# Spec: Optional clean-code gates (pytest --cov and vulture)

## 1. Scope / Out of scope

**In scope:**

- Optional backward-compatible `"clean_code"` configuration block in `.blueprint.json` (`engine/src/ai_guard/core/policy.py`, `schema_version` remains `1`) with nested `coverage` (`pytest --cov`) and `vulture` dead-code settings, both disabled (`enabled: false`) by default.
- Frozen dataclasses `CoverageGateConfig`, `VultureGateConfig`, and `CleanCodeConfig` attached to `Policy` (`clean_code: CleanCodeConfig = CleanCodeConfig()`).
- Implicit protection of configured `clean_code.vulture.whitelist` path in the protected-files set (`policy.py` and `guardrails.py:get_protected_patterns`) so agents cannot edit the whitelist without `ai-guard unlock`.
- New guardrail pattern `pragma-no-cover` (`#\s*pragma:\s*no\s+cover\b`, category `"coverage-bypass"`) in `engine/src/ai_guard/core/guardrails.py` with actionable `fix:` guidance, overridable via `guardrail_allow` or locked `pyproject.toml` `[tool.coverage.report] exclude_lines`.
- Dynamic Python check construction `build_python_checks(clean_code)` in `engine/src/ai_guard/stacks/python.py` and `get_stack_checks(..., clean_code=...)` in `engine/src/ai_guard/stacks/__init__.py`: replaces `pytest` with `pytest-cov` (`fast=False`, single pytest run) when coverage is enabled, and appends `vulture` (`fast=False`) when vulture is enabled.
- Isolated coverage data file `COVERAGE_FILE=<repo_root>/.verify/.coverage` inside `verify.py`'s default subprocess runner so `.coverage` never pollutes the repo root, tree fingerprint, `spec_gate`, or `task-staged`.
- Wiring `clean_code_config=policy.clean_code` in both `verify.py:run_verify` and `ci.py:run_ci` (floor parity).
- Actionable `fix:` hints for `pytest-cov` and `vulture` failures (including targeted install hints when `pytest-cov` or `vulture` is missing from `.venv`).
- Opt-in Copier template question `enable_clean_code_gates` (`type: bool`, `default: false`, `when: "{{ 'python' in stacks }}"`) in `copier.yml`, conditional `"pytest-cov"` / `"vulture"` dev dependencies in `template/{% if 'python' in stacks %}pyproject.toml{% endif %}.jinja`, conditional `"clean_code"` block in `template/.blueprint.json.jinja`, `.coverage` / `.coverage.*` entries in `template/.gitignore.jinja`, and README documentation in `template/README.md.jinja`.
- Unit tests (off by default, pass/fail when enabled, validation errors, `pragma-no-cover`, whitelist protection, `COVERAGE_FILE` isolation, `ci.py` wiring) and doc sync (`engine-cli.md`, `guardrails-lock.md`, `verify-attestation.md`, `template.md`, `ARCHITECTURE.md`).

**Out of scope:**

- Changing `.blueprint.json` `schema_version` (remains `1`).
- Enabling coverage or vulture by default on existing or default-generated projects.
- TypeScript/JS coverage (`vitest --coverage`) or dead-code (`knip`) gates.
- Adding `.venv` subprocess probes to `ai-guard doctor` (Python stack continues checking `uv` on `PATH` only).
- Running `pytest-cov` or `vulture` during `ai-guard verify --fast` or `ai-guard check --staged` fast step.
- HTML/XML/LCOV coverage report generation, external coverage uploaders, or auto-generating vulture whitelists.

## 2. Data contracts

### 2.1 Optional `.blueprint.json` `"clean_code"` config (`policy.py`)

- Add `"clean_code"` to `_OPTIONAL_KEYS` in `engine/src/ai_guard/core/policy.py` (keeps `schema_version: 1`; `.blueprint.json` remains in `protected_files`).
- Schema example (all nested keys optional; shown with defaults):

```json
"clean_code": {
  "coverage": {
    "enabled": false,
    "min_percent": 80,
    "source": ["src"]
  },
  "vulture": {
    "enabled": false,
    "paths": ["src"],
    "min_confidence": 80,
    "whitelist": null
  }
}
```

- Default constants:
  - `DEFAULT_COVERAGE_MIN_PERCENT: float = 80.0`
  - `DEFAULT_COVERAGE_SOURCE: tuple[str, ...] = ("src",)`
  - `DEFAULT_VULTURE_PATHS: tuple[str, ...] = ("src",)`
  - `DEFAULT_VULTURE_MIN_CONFIDENCE: int = 80`
- Frozen dataclasses (`slots=True`):
  - `CoverageGateConfig(enabled: bool = False, min_percent: float = 80.0, source: tuple[str, ...] = ("src",))`
  - `VultureGateConfig(enabled: bool = False, paths: tuple[str, ...] = ("src",), min_confidence: int = 80, whitelist: str | None = None)`
  - `CleanCodeConfig(coverage: CoverageGateConfig = CoverageGateConfig(), vulture: VultureGateConfig = VultureGateConfig())`
  - Attach `clean_code: CleanCodeConfig = CleanCodeConfig()` on `Policy`.
- Validation rules (unknown sub-keys or invalid types/ranges raise `PolicyError`, exit `3`, naming the offending field):

| Field | Type | Default | Constraints |
| :--- | :--- | :--- | :--- |
| `clean_code` | `object` | `{}` | Only sub-keys `{"coverage", "vulture"}` allowed |
| `clean_code.coverage` | `object` | `{}` | Only sub-keys `{"enabled", "min_percent", "source"}` allowed |
| `clean_code.coverage.enabled` | `bool` | `false` | Strict `bool` |
| `clean_code.coverage.min_percent` | `number` | `80.0` | Finite `int \| float` (not `bool`), strictly `0 < min_percent <= 100` |
| `clean_code.coverage.source` | `list[str]` | `["src"]` | Non-empty list of non-empty repo-relative paths or module names (`\` normalized to `/`; reject absolute paths, drive letters, or `..` segments) |
| `clean_code.vulture` | `object` | `{}` | Only sub-keys `{"enabled", "paths", "min_confidence", "whitelist"}` allowed |
| `clean_code.vulture.enabled` | `bool` | `false` | Strict `bool` |
| `clean_code.vulture.paths` | `list[str]` | `["src"]` | Non-empty list of non-empty repo-relative paths (`\` normalized to `/`; reject absolute paths, drive letters, or `..` segments) |
| `clean_code.vulture.min_confidence` | `int` | `80` | Strict `int` (not `bool`), `0 <= min_confidence <= 100` |
| `clean_code.vulture.whitelist` | `str \| null` | `null` | When non-null: non-empty repo-relative path (`\` normalized to `/`; reject absolute paths, drive letters, or `..` segments) |

- Implicit protection: when `clean_code.vulture.whitelist` is non-null, `parse_policy` appends the normalized path to `Policy.protected_files` if not already present (matching `POLICY_FILENAME` handling), so `lock`, `doctor`, `guardrails`, and `PreEdit` protect the whitelist file automatically.

### 2.2 Guardrails (`guardrails.py`)

- Add `PatternRule("pragma-no-cover", re.compile(r"#\s*pragma:\s*no\s+cover\b"), "coverage-bypass")` to `PATTERNS` (`PATTERN_IDS` automatically includes `"pragma-no-cover"`).
- Add `_CATEGORY_HINTS["coverage-bypass"]`:
  - `"Remove '# pragma: no cover' and cover the branch with tests (or ask a human to add a guardrail_allow entry in .blueprint.json or [tool.coverage.report] exclude_lines in pyproject.toml)."`
- `get_protected_patterns(policy, ...)` also defensively includes `policy.clean_code.vulture.whitelist` when non-null (matching `POLICY_FILENAME` handling).

### 2.3 Python stack check generation (`stacks/python.py`, `stacks/__init__.py`)

- `CHECKS: list[Check]` in `engine/src/ai_guard/stacks/python.py` stays unchanged (`ruff-lint`, `ruff-format`, `import-linter`, `pyright`, `pytest`).
- Add `build_python_checks(clean_code: CleanCodeConfig | None = None) -> list[Check]` in `engine/src/ai_guard/stacks/python.py`:
  - When `clean_code is None` or both `clean_code.coverage.enabled` and `clean_code.vulture.enabled` are `False`: returns `list(CHECKS)`.
  - When `clean_code.coverage.enabled` is `True`: replaces the `"pytest"` entry with:
    `Check("pytest-cov", ["uv", "run", "pytest", "-q", *[f"--cov={src}" for src in clean_code.coverage.source], "--cov-report=term-missing", f"--cov-fail-under={clean_code.coverage.min_percent:g}"], fast=False)`.
  - When `clean_code.vulture.enabled` is `True`: appends:
    `Check("vulture", ["uv", "run", "vulture", *clean_code.vulture.paths, *([clean_code.vulture.whitelist] if clean_code.vulture.whitelist else []), "--min-confidence", str(clean_code.vulture.min_confidence)], fast=False)`.
- Extend `get_stack_checks(stacks: Sequence[str], *, fast_only: bool = False, include_runtime: bool = False, clean_code: CleanCodeConfig | None = None) -> tuple[Check, ...]` in `engine/src/ai_guard/stacks/__init__.py`:
  - For `stack == "python"`, iterate `build_python_checks(clean_code)` instead of static `STACK_REGISTRY["python"]`.
  - When `"python"` is not in `stacks`, `clean_code` gates do not run.

### 2.4 Verify, `COVERAGE_FILE` isolation, CI & `fix:` hints (`verify.py`, `ci.py`)

- Extend `run_stack_checks(..., clean_code_config: CleanCodeConfig | None = None)` in `engine/src/ai_guard/core/verify.py`, passing `clean_code=clean_code_config` to `get_stack_checks`.
- Extract internal `_run_subprocess(argv, cwd, *, extra_env=None)` used by `_default_runner`, preserving the public `CommandRunner = Callable[[Sequence[str], Path], tuple[int, str]]` signature.
- When `check.name == "pytest-cov"` and `runner is None`: ensure `(repo_root / ".verify").mkdir(parents=True, exist_ok=True)` and run with `extra_env={"COVERAGE_FILE": str((repo_root / ".verify" / ".coverage").resolve())}` so `.coverage` never appears in `repo_root`.
- Update `run_verify` (`verify.py`) and `run_ci` (`ci.py`) to pass `clean_code_config=policy.clean_code` to `run_stack_checks`.
- `run_staged_pipeline` continues running `fast_only=True` (`pytest-cov` and `vulture` are `fast=False`, enforced in task mode via `REPORT.md` attestation and in CI via `ai-guard ci`).
- `REPORT.md`: `checks:` lists `"pytest-cov"` (when coverage enabled) and `"vulture"` (when vulture enabled); `frontmatter.py` schema stays unchanged; any failure deletes stale `.verify/REPORT.md`.
- `_STACK_FIX_HINTS` & output-aware `format_stack_failure` in `engine/src/ai_guard/core/verify.py`:
  - `"pytest-cov"` default: `"Fix failing tests or add tests for uncovered lines to meet clean_code.coverage.min_percent (if '--cov' is unrecognized, add 'pytest-cov' to [dependency-groups] dev and run 'uv sync')."`
  - `"pytest-cov"` when output contains `"unrecognized arguments: --cov"`: `"Install pytest-cov: run 'ai-guard unlock', add 'pytest-cov' to [dependency-groups] dev in pyproject.toml, run 'uv sync', commit, and run 'ai-guard lock'."`
  - `"vulture"` default: `"Remove the dead code reported above, or ask a human to unlock and add legitimate dynamic entrypoints to clean_code.vulture.whitelist (if 'vulture' is missing, add 'vulture' to [dependency-groups] dev and run 'uv sync')."`
  - `"vulture"` when output contains `"failed to spawn"` or `"no such file"` (case-insensitive): `"Install vulture: run 'ai-guard unlock', add 'vulture' to [dependency-groups] dev in pyproject.toml, run 'uv sync', commit, and run 'ai-guard lock'."`

### 2.5 Copier template opt-in preset (`copier.yml`, `template/`)

- `copier.yml`: add `enable_clean_code_gates`:
  - `type: bool`
  - `default: false`
  - `when: "{{ 'python' in stacks }}"`
- `template/{% if 'python' in stacks %}pyproject.toml{% endif %}.jinja`:
  - Conditionally append `"pytest-cov"` and `"vulture"` to `[dependency-groups] dev` when `enable_clean_code_gates` is true (omitted when false).
- `template/.blueprint.json.jinja`:
  - When `'python' in stacks and enable_clean_code_gates`, emit `"clean_code"` block:
    ```json
    "clean_code": {
      "coverage": {
        "enabled": true,
        "min_percent": 80,
        "source": ["src"]
      },
      "vulture": {
        "enabled": true,
        "paths": ["src"],
        "min_confidence": 80,
        "whitelist": null
      }
    }
    ```
  - Ensure valid JSON formatting both with and without `'media' in stacks`.
- `template/.gitignore.jinja`:
  - Add `.coverage` and `.coverage.*` under `{% if 'python' in stacks %}`.
- `template/README.md.jinja`:
  - When `'python' in stacks and enable_clean_code_gates`, document the enabled `pytest --cov` and `vulture` gates and how a human unlocks `.blueprint.json` to adjust thresholds or configure `clean_code.vulture.whitelist`.

## 3. Edge cases

- Missing `"clean_code"` key or `"clean_code": {}`: both gates are off, emitting the exact existing `PYTHON_CHECKS` (`pytest`, no `vulture`).
- Invalid `"clean_code"` config (unknown sub-keys, `bool` for `min_percent`/`min_confidence`, `min_percent <= 0` or `> 100` or `NaN`/`inf`, `min_confidence < 0` or `> 100`, empty `source`/`paths`, absolute or `..` paths in `source`/`paths`/`whitelist`): raises `PolicyError` (exit `3`) naming the offending field.
- `"clean_code"` enabled in a non-Python repo (`stacks: ["typescript"]` or `["media"]`): config schema is still validated on load, while Python gates do not run.
- Coverage artifact isolation: `COVERAGE_FILE=.verify/.coverage` prevents `.coverage` in `repo_root` from changing tree fingerprints, breaking Tier 2 `spec_gate`, or triggering `task-staged` leftover-file failures, even in pre-existing repos whose `.gitignore` lacks `.coverage`.
- Missing `pytest-cov` or `vulture` in `.venv`: fails the check with explicit install `fix:` instructions and deletes stale `.verify/REPORT.md`.
- Missing `vulture.whitelist` file on disk: `vulture` exits non-zero with output and actionable `fix:` hint; `expand_protected_files` skips unmatched non-existent files without crashing while `PreEdit` and `check_protected_files` still protect the configured path.
- Agent editing `vulture.whitelist` while locked: blocked by `PreEdit`, `check_protected_files`, and the OS read-only lock.
- `# pragma: no cover` added in `source_dirs`: blocked by `[pragma-no-cover]` with actionable `fix:`, ignored outside `source_dirs` (for example `docs/`), and suppressible via `guardrail_allow` (`"pattern": "pragma-no-cover"`).
- `ai-guard verify --fast` and `ai-guard check --staged`: skip `pytest-cov` and `vulture` (`fast=False`); task mode still requires a valid `REPORT.md` from full `ai-guard verify`, and `ai-guard ci` re-runs both.
- Copier smoke combinations: `stacks=["python"]` with `enable_clean_code_gates=false` (default unchanged), `stacks=["python"]` with `enable_clean_code_gates=true` (smoke package `100% >= 80%`, `0` vulture findings, `ai-guard verify` green), and `stacks=["python", "media"]` with `enable_clean_code_gates=true` (valid JSON with both `media` and `clean_code`).
- `min_percent` float formatting: `80` / `80.0` renders `--cov-fail-under=80`, while `85.5` renders `--cov-fail-under=85.5`.

## 4. File Touch Map

See front-matter `touch`.

## 5. Acceptance criteria

- **Given** `policy.py`, **when** `.blueprint.json` omits `"clean_code"` or sets `"clean_code": {}`, **then** `schema_version: 1` loads with both gates disabled; **when** `"clean_code"` specifies valid `coverage`/`vulture` settings (including `whitelist`), **then** `Policy.clean_code` parses them and appends non-null `whitelist` to `protected_files`; **when** `"clean_code"` has unknown sub-keys or invalid types/ranges/paths, **then** `PolicyError` (exit `3`) is raised naming the field.
- **Given** `guardrails.py`, **when** `# pragma: no cover` is added in `source_dirs`, **then** it is blocked as `[pragma-no-cover]` with actionable `fix:` (and suppressible via `guardrail_allow` `"pattern": "pragma-no-cover"`), while non-source paths are ignored; **when** `clean_code.vulture.whitelist` is modified while locked, **then** `PreEdit` and `check_protected_files` block it.
- **Given** `build_python_checks` and `get_stack_checks`, **when** gates are off, **then** `PYTHON_CHECKS` (`pytest`) is returned unchanged; **when** coverage is enabled, **then** `pytest-cov` replaces `pytest` in a single run; **when** vulture is enabled, **then** `vulture` is appended with configured `paths`, optional `whitelist`, and `--min-confidence`; **when** `fast_only=True` or `"python"` is absent from `stacks`, **then** neither gate is included.
- **Given** `verify.py` and `ci.py`, **when** enabled gates pass, **then** `REPORT.md` lists `pytest-cov` and/or `vulture`, `COVERAGE_FILE=.verify/.coverage` leaves `repo_root` clean of `.coverage`, and `ai-guard ci` enforces the enabled gates; **when** coverage is below threshold, vulture finds dead code, or `pytest-cov`/`vulture` is missing from `.venv`, **then** the check fails, stale `REPORT.md` is deleted, and output prints an actionable `fix:` hint.
- **Given** Copier template generation, **when** `enable_clean_code_gates=false` (default), **then** rendered `pyproject.toml` and `.blueprint.json` match baseline without `pytest-cov`, `vulture`, or `clean_code`; **when** `enable_clean_code_gates=true`, **then** `pyproject.toml` includes `pytest-cov` and `vulture`, `.blueprint.json` enables `clean_code`, `.gitignore` ignores `.coverage`/`.coverage.*`, `README.md` documents the gates, and `ai-guard verify` passes on the generated project.

## 6. Atomic TDD steps

1. Extend `engine/src/ai_guard/core/policy.py` (`CoverageGateConfig`, `VultureGateConfig`, `CleanCodeConfig`, validation, implicit `vulture.whitelist` protection) + `engine/tests/test_policy.py` / `engine/tests/test_clean_code.py`.
2. Add `pragma-no-cover` pattern and defensive whitelist protection in `engine/src/ai_guard/core/guardrails.py` + `engine/tests/test_guardrails.py`.
3. Add `build_python_checks` in `engine/src/ai_guard/stacks/python.py` and `clean_code` parameter in `engine/src/ai_guard/stacks/__init__.py`.
4. Wire `clean_code_config`, `COVERAGE_FILE=.verify/.coverage`, and actionable `fix:` hints in `engine/src/ai_guard/core/verify.py` and `engine/src/ai_guard/core/ci.py` + `engine/tests/test_verify.py`, `engine/tests/test_ci.py`, `engine/tests/test_clean_code.py`.
5. Update `copier.yml` and `template/` (`pyproject.toml.jinja`, `.blueprint.json.jinja`, `.gitignore.jinja`, `README.md.jinja`) and run Copier smoke checks (`enable_clean_code_gates=false`, `enable_clean_code_gates=true`, and `["python", "media"] + enable_clean_code_gates=true`).
6. Sync docs (`docs/specs/engine-cli.md`, `docs/specs/guardrails-lock.md`, `docs/specs/verify-attestation.md`, `docs/specs/template.md`, `docs/ARCHITECTURE.md`) and verify full `unittest` suite passes.
