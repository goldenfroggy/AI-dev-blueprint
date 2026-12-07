---
status: APPROVED
tier: 2
touch:
  - +engine/src/ai_guard/stacks/csharp.py
  - engine/src/ai_guard/stacks/__init__.py
  - engine/src/ai_guard/__init__.py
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
  - template/{% if 'typescript' in stacks %}biome.json{% endif %}
  - +template/{% if 'csharp' in stacks %}global.json{% endif %}
  - +template/{% if 'csharp' in stacks %}Directory.Build.props{% endif %}
  - +template/{% if 'csharp' in stacks %}Directory.Packages.props{% endif %}
  - +template/{% if 'csharp' in stacks %}.editorconfig{% endif %}
  - +template/{% if 'csharp' in stacks %}{{ csharp_project_name }}.slnx{% endif %}.jinja
  - +template/{% if 'csharp' in stacks %}src{% endif %}/{{ csharp_project_name }}.Core/{{ csharp_project_name }}.Core.csproj.jinja
  - +template/{% if 'csharp' in stacks %}src{% endif %}/{{ csharp_project_name }}.Core/Greeter.cs.jinja
  - +template/{% if 'csharp' in stacks %}src{% endif %}/{{ csharp_project_name }}.Infra/{{ csharp_project_name }}.Infra.csproj.jinja
  - +template/{% if 'csharp' in stacks %}src{% endif %}/{{ csharp_project_name }}.Infra/InfraMarker.cs.jinja
  - +template/{% if 'csharp' in stacks %}src{% endif %}/{{ csharp_project_name }}.Ui/{{ csharp_project_name }}.Ui.csproj.jinja
  - +template/{% if 'csharp' in stacks %}src{% endif %}/{{ csharp_project_name }}.Ui/UiMarker.cs.jinja
  - +template/{% if 'csharp' in stacks %}tests{% endif %}/{{ csharp_project_name }}.Tests/{{ csharp_project_name }}.Tests.csproj.jinja
  - +template/{% if 'csharp' in stacks %}tests{% endif %}/{{ csharp_project_name }}.Tests/SmokeTests.cs.jinja
  - .github/workflows/engine-ci.yml
  - docs/specs/template.md
  - docs/specs/guardrails-lock.md
  - docs/ARCHITECTURE.md
---

# Spec: C# (.NET 10) stack preset and multi-stack support

## 1. Scope / Out of scope

**In scope:** C# stack (`engine/src/ai_guard/stacks/csharp.py`) registered as `"csharp"` in `STACK_REGISTRY`; `dotnet` `ToolMissingError` and `_STACK_FIX_HINTS` in `verify.py`; 7 C# guardrail rules in `guardrails.py`; `doctor.py` checks (`dotnet`, `dotnet-sdk`, local-only `dotnet-restore`) plus injectable `DoctorProbes.run_command`; engine-range floor `>=0.1.5,<0.2` for C# templates (`__version__` bumped to `"0.1.5.dev0"` in S7.2, tagged `0.1.5` in S7.6); Copier C# preset (`global.json`, `Directory.Build.props`, `Directory.Packages.props`, `.editorconfig`, `<Name>.slnx`, `src/<Name>.{Core,Infra,Ui}`, `tests/<Name>.Tests`, copy-only `dotnet restore`, `csharp_project_name` validation); shared-root coexistence with `python` and `typescript` (including `biome.json` exclusions for `bin`, `obj`, `packages.lock.json`); `ai-guard.yml.jinja` (`actions/setup-dotnet@v4`) and `engine-ci.yml` smoke matrix (`csharp` and `multi-csharp`); docs sync (`template.md`, `guardrails-lock.md`, `ARCHITECTURE.md`).

**Out of scope:** .NET 8/9 presets; legacy `.sln` generation; NUnit/MSTest presets; `NetArchTest.Rules`/`ArchUnitNET` dependencies; ASP.NET/MAUI/Blazor/WPF scaffolding; C# code coverage or third-party Roslyn analyzer packs; changing `.blueprint.json` `schema_version` (remains `1`).

## 2. Data contracts

### 2.1 Stack checks (`stacks/csharp.py`) & runner plumbing (`verify.py`)

- Register `"csharp": CSHARP_CHECKS` in `STACK_REGISTRY` (`engine/src/ai_guard/stacks/__init__.py`).
- Ordered `CHECKS: list[Check]` in `engine/src/ai_guard/stacks/csharp.py`:

| name | argv | fast |
| :--- | :--- | :--- |
| `dotnet-format` | `["dotnet", "format", "--verify-no-changes", "--no-restore"]` | `True` |
| `dotnet-build` | `["dotnet", "build", "--no-restore", "-warnaserror"]` | `False` |
| `dotnet-test` | `["dotnet", "test", "--no-build"]` | `False` |

- `_STACK_FIX_HINTS` in `engine/src/ai_guard/core/verify.py`:
  - `"dotnet-format"`: `"Fix formatting or analyzer style violations (or run 'dotnet format'); if restore assets are missing, run 'dotnet restore'."`
  - `"dotnet-build"`: `"Fix the C# compiler or analyzer errors reported above (or run 'dotnet build --no-restore -warnaserror'); if restore assets are missing, run 'dotnet restore'."`
  - `"dotnet-test"`: `"Fix the failing implementation or test assertions so 'dotnet test --no-build' passes."`
- `_tool_missing_error("dotnet")` in `engine/src/ai_guard/core/verify.py`: returns `ToolMissingError("dotnet not found on PATH; install .NET 10 SDK (https://dotnet.microsoft.com/download/dotnet/10.0) to run C# stack checks")` (exit 3 per `engine-cli.md`). `_run_subprocess` already resolves `cmd[0]` via `shutil.which` without `shell=True`.

### 2.2 Guardrails & protected files

- Extend `PATTERNS` in `engine/src/ai_guard/core/guardrails.py` with 7 engine-owned C# rules (allow-listable via `guardrail_allow`):

| id | Regex (Python `re`) | Category |
| :--- | :--- | :--- |
| `csharp-pragma-disable` | `#\s*pragma\s+warning\s+disable\b` | lint-bypass |
| `csharp-suppress-message` | `\[\s*(?:assembly\s*:\s*)?(?:[\w.]+\.)?SuppressMessage(?:Attribute)?\s*\(` | lint-bypass |
| `csharp-nullable-disable` | `#\s*nullable\s+disable\b` | lint-bypass |
| `csharp-resharper-disable` | `//\s*ReSharper\s+disable\b` | lint-bypass |
| `csharp-nowarn` | `<NoWarn\b` | lint-bypass |
| `csharp-test-skip` | `\[\s*(?:[\w.]+\.)?(?:Fact\|Theory\|SkippableFact\|SkippableTheory\|Test\|TestCase\|TestMethod\|DataTestMethod)\s*\([^]]*\bSkip\s*=\|^\s*Skip\s*=\s*"` | test-weakening |
| `csharp-test-ignore` | `\[\s*(?:[^]\n]*,\s*)?(?:[\w.]+\.)?Ignore(?:Attribute)?\s*(?:\(\|\]\|,)` | test-weakening |

- `csharp-test-ignore` explicitly avoids matching `[JsonIgnore]`, `[XmlIgnore]`, or `[IgnoreDataMember]`.
- Protected files appended in `template/.blueprint.json.jinja` when `'csharp' in stacks`:
  `["global.json", "Directory.Build.props", "Directory.Packages.props", ".editorconfig", csharp_project_name ~ ".slnx", "src/**/*.csproj", "tests/**/*.csproj"]`.
- `packages.lock.json` is not in `protected_files` (consistent with `uv.lock` and `package-lock.json`), while `.csproj` and `Directory.Packages.props` stay protected so agents cannot alter dependencies, `<ProjectReference>` boundaries, or MSBuild compiler flags without `ai-guard unlock`.
- `.blueprint.json` keeps `schema_version: 1` and `source_dirs: ["src/**", "tests/**"]`.

### 2.3 Engine-range floor & versioning

- In `template/.blueprint.json.jinja`, compute `min_engine = '0.1.5' if ('csharp' in stacks and engine_series == '0.1') else engine_series` and emit `"engine": ">={{ min_engine }},<{{ next_minor }}"`.
- `_install_tag_for_policy` in `engine/src/ai_guard/cli.py` continues extracting `engine-v0.1` from `>=0.1.5,<0.2`, so upgrades point to the floating `engine-v0.1` tag.
- Older engines (`<=0.1.4`) fail with exit 3 when encountering `"csharp"` (via `parse_policy` unknown-stack validation) or range mismatch.
- In S7.2, bump `engine/src/ai_guard/__init__.py` `__version__` to `"0.1.5.dev0"` (`parse_version("0.1.5.dev0") == (0, 1, 5)` satisfies `>=0.1.5,<0.2`), then finalize to `"0.1.5"` and cut `engine-v0.1.5` / move `engine-v0.1` in S7.6.

### 2.4 Single-stack vs multi-stack layout

- Shared root layout coexisting cleanly with `python` and `typescript`:
  - Root configs: `global.json`, `Directory.Build.props`, `Directory.Packages.props`, `.editorconfig`, `<Name>.slnx`.
  - Projects: `src/<Name>.Core/`, `src/<Name>.Infra/`, `src/<Name>.Ui/`, `tests/<Name>.Tests/`.
- Layer boundary graph (compiler-enforced via protected `.csproj` `<ProjectReference>`):
  - `src/<Name>.Core`: zero `<ProjectReference>` (cannot reference `Infra` or `Ui`).
  - `src/<Name>.Infra`: `<ProjectReference Include="..\<Name>.Core\<Name>.Core.csproj" />`.
  - `src/<Name>.Ui`: `<ProjectReference Include="..\<Name>.Core\<Name>.Core.csproj" />`.
  - `tests/<Name>.Tests`: `<ProjectReference>` to `<Name>.Core`, `<Name>.Infra`, and `<Name>.Ui`.
- Zero path collision with Python (`src/<package_name>/`, `tests/test_smoke.py`) or TypeScript (`src/{core,infra,ui}/`, `src/index.ts`, `tests/smoke.test.ts`).
- Tool isolation: update `template/{% if 'typescript' in stacks %}biome.json{% endif %}` `files.includes` to add `"!**/bin"`, `"!**/obj"`, and `"!**/packages.lock.json"` so Biome ignores MSBuild/NuGet JSON outputs inside `src/**` and `tests/**` in `typescript + csharp` repos.

### 2.5 C# preset configs & smoke files

- `global.json`:
  - `{"sdk": {"version": "10.0.100", "rollForward": "latestFeature", "allowPrerelease": false}}`.
- `Directory.Build.props`:
  - Sets `<TargetFramework>net10.0</TargetFramework>`, `<ImplicitUsings>enable</ImplicitUsings>`, `<Nullable>enable</Nullable>`, `<AnalysisLevel>latest-recommended</AnalysisLevel>`, `<EnforceCodeStyleInBuild>true</EnforceCodeStyleInBuild>`, `<TreatWarningsAsErrors>true</TreatWarningsAsErrors>`, `<Deterministic>true</Deterministic>`.
- `Directory.Packages.props`:
  - Sets `<ManagePackageVersionsCentrally>true</ManagePackageVersionsCentrally>` and `<RestorePackagesWithLockFile>true</RestorePackagesWithLockFile>`.
  - Pins `<PackageVersion>` entries for `Microsoft.NET.Test.Sdk`, `xunit`, and `xunit.runner.visualstudio`.
- `.editorconfig`:
  - `root = true`, UTF-8, LF line endings, 4-space indentation for `*.cs`, 2-space indentation for `*.{csproj,props,slnx,xml}`, file-scoped namespaces (`csharp_style_namespace_declarations = file_scoped:warning`), `csharp_prefer_braces = true:warning`, and analyzer/style severities for `IDE0005` / `IDE0051` / `IDE0059` (`warning`).
- `{{ csharp_project_name }}.slnx.jinja`:
  - Minimal `.slnx` `<Solution>` listing `src/{{ csharp_project_name }}.Core/{{ csharp_project_name }}.Core.csproj`, `src/{{ csharp_project_name }}.Infra/{{ csharp_project_name }}.Infra.csproj`, `src/{{ csharp_project_name }}.Ui/{{ csharp_project_name }}.Ui.csproj`, and `tests/{{ csharp_project_name }}.Tests/{{ csharp_project_name }}.Tests.csproj`.
- Project & smoke `.cs` files:
  - `src/<Name>.Core/Greeter.cs.jinja`: public static `Greeter.Greet(string name)` helper.
  - `src/<Name>.Infra/InfraMarker.cs.jinja`: marker referencing `<Name>.Core` boundary cleanly (`InfraReady`).
  - `src/<Name>.Ui/UiMarker.cs.jinja`: marker referencing `<Name>.Core` (`UiReady`).
  - `tests/<Name>.Tests/<Name>.Tests.csproj.jinja`: `<IsPackable>false</IsPackable>`, references `Microsoft.NET.Test.Sdk`, `xunit`, `xunit.runner.visualstudio`, and `Core`/`Infra`/`Ui` project references.
  - `tests/<Name>.Tests/SmokeTests.cs.jinja`: `[Fact]` test asserting `Greeter.Greet(...)`, `InfraMarker.IsReady`, and `UiMarker.IsReady` so `dotnet-format`, `dotnet-build`, and `dotnet-test` all pass out of the box.

### 2.6 Copier questions, `_tasks`, `.gitignore`, README & prompts

- `copier.yml`:
  - `stacks.choices: [python, typescript, csharp, media]`, `default: [python]`.
  - Add `csharp_project_name`:
    - `type: str`
    - `when: "{{ 'csharp' in stacks }}"`
    - `default`: PascalCase derived from `project_name` (splitting on `-`/`_`/spaces while preserving existing camel/Pascal single-token names).
    - `validator`: pure-Python check `"{% if not (csharp_project_name.isidentifier() and csharp_project_name.isascii()) %}csharp_project_name must be a valid ASCII C# identifier{% endif %}"`.
  - Add copy-only `_task` before `ai-guard adapters sync` and `ai-guard lock`:
    - `command: "dotnet restore"`, `when: "{{ _copier_operation == 'copy' and 'csharp' in stacks }}"`.
- `template/.gitignore.jinja`: when `'csharp' in stacks`, append `bin/`, `obj/`, `TestResults/`, `*.user`, `*.suo`, `.vs/` (do not ignore `packages.lock.json`).
- `template/README.md.jinja`: add `dotnet restore` in Setup step 2 (plus .NET 10 SDK prerequisite note) when `'csharp' in stacks`.
- `template/docs/prompts/00-kickoff.md`: mention `.csproj` `<ProjectReference>` boundaries alongside `.importlinter` and `.dependency-cruiser.cjs`.

### 2.7 Doctor diagnostics (`doctor.py`)

- Add `run_command: Callable[[Sequence[str], Path], tuple[int, str]] | None = None` to `DoctorProbes`.
- When `policy is not None and "csharp" in policy.stacks`, add stack checks:

| Check | Mode | Pass (`ok`) | Failure (`fail`) & `fix:` |
| :--- | :--- | :--- | :--- |
| `dotnet` | Local & `--ci` | Path returned by `which("dotnet")` | `dotnet not found on PATH` — `fix: Install .NET 10 SDK (https://dotnet.microsoft.com/download/dotnet/10.0) and ensure 'dotnet' is on PATH.` |
| `dotnet-sdk` | Local & `--ci` | Valid `global.json` `sdk.version` and `dotnet --version` exits 0 in `repo_root` | Missing/invalid `global.json` or `dotnet --version` fails — `fix: Install .NET 10 SDK matching global.json (https://dotnet.microsoft.com/download/dotnet/10.0) or run 'ai-guard unlock' to update global.json.` |
| `dotnet-restore` | Local only | Root `*.slnx`/`*.sln` exists and every `.csproj` under `src/` and `tests/` has `obj/project.assets.json` | Missing solution or `obj/project.assets.json` — `fix: Run 'dotnet restore' from the repository root to restore NuGet packages.` |

- In `--ci` mode, `dotnet` and `dotnet-sdk` run while `dotnet-restore` is skipped because CI executes `dotnet restore` immediately before `ai-guard ci`.

### 2.8 CI workflows

- `template/{% if enable_ci %}.github{% endif %}/workflows/ai-guard.yml.jinja`:
  - When `'csharp' in stacks`, add `actions/setup-dotnet@v4` with `global-json-file: global.json` and restore step (run `dotnet restore --locked-mode` if any `packages.lock.json` exists under `src` or `tests`, else `dotnet restore`) before `ai-guard ci`.
- `.github/workflows/engine-ci.yml`:
  - Add conditional `actions/setup-dotnet@v4` (`dotnet-version: "10.0.x"`, when `matrix.preset == 'csharp' || matrix.preset == 'multi-csharp'`) to the `smoke` job.
  - Expand `preset` matrix to `[python, typescript, multi, csharp, multi-csharp]` where `multi-csharp` selects `["python", "typescript", "csharp"]` (12 checks: 5 Python + 4 TypeScript + 3 C#), verifying `doctor`, `doctor --ci`, `verify`, read-only protected files, pre-commit and `ai-guard ci` catching C# suppressions (`#pragma warning disable`, `[SuppressMessage(`, `Skip =`) plus `fix:` hints.

## 3. Edge cases

- **.NET 10 runtime without SDK:** `dotnet` binary exists on PATH, so `dotnet` check passes while `dotnet --version` fails in `dotnet-sdk` check with an actionable .NET 10 SDK install `fix:`.
- **Cross-OS `packages.lock.json` drift (`NU1004`):** pure `net10.0` cross-platform packages avoid RID-specific drift; if a project adds RID-specific dependencies across Windows/Linux, regenerate lock files via `dotnet restore --force-evaluate`.
- **Multiple root solution files:** the preset assumes one root `.slnx`/`.sln` so `dotnet format`, `dotnet build`, and `dotnet test` auto-discover cleanly without extra arguments.
- **Biome vs MSBuild/NuGet outputs (`typescript + csharp`):** `biome.json` explicitly excludes `!**/bin`, `!**/obj`, and `!**/packages.lock.json` so Biome never fails on generated JSON under `src/**` or `tests/**`.
- **Non-C# false positives:** `csharp-test-ignore` does not match `[JsonIgnore]`, `[XmlIgnore]`, or `[IgnoreDataMember]`; `csharp-pragma-disable` does not match `#pragma warning restore`; `csharp-nullable-disable` does not match `#nullable enable`; `csharp-resharper-disable` does not match `// ReSharper restore`; `csharp-test-skip` does not match LINQ `.Skip(n)`.
- **Protected file expansion:** using exact `<Name>.slnx` instead of `*.slnx` avoids walking `repo_root` (`node_modules/`, `.venv/`) in `expand_protected_files`, while `src/**/*.csproj` and `tests/**/*.csproj` restrict traversal to `src/` and `tests/`.
- **Copier 9 `_tasks` replay:** keeping `dotnet restore` gated on `_copier_operation == 'copy'` avoids running `dotnet restore` inside temporary `old_copy`/`new_copy` dirs during `copier update`.
- **C#-only projects (`'python' not in stacks`):** skip `package_name` and `enable_clean_code_gates`, and render zero Python or TypeScript files.
- **Older engines (`<=0.1.4`):** exit 3 on unknown stack `"csharp"` or engine range `>=0.1.5,<0.2`.

## 4. File Touch Map

See front-matter `touch`.

## 5. Acceptance criteria

- **Given** `STACK_REGISTRY` and `policy.py`, **when** `.blueprint.json` has `stacks: ["csharp"]` or `stacks: ["python", "typescript", "csharp"]`, **then** `policy.py` accepts it and `get_stack_checks` returns the 3 C# checks in order (`dotnet-format` fast; `dotnet-build`, `dotnet-test` full).
- **Given** `verify.py` `_default_runner`, **when** `dotnet` is missing on `PATH`, **then** `run_verify` raises `ToolMissingError` (exit 3) with a .NET 10 SDK install hint; **when** any of `dotnet-format`, `dotnet-build`, or `dotnet-test` fails, **then** `format_stack_failure` emits a non-empty `fix:` hint.
- **Given** `guardrails.py`, **when** added lines in `src/**` or `tests/**` contain `#pragma warning disable`, `[SuppressMessage(`, `#nullable disable`, `// ReSharper disable`, `<NoWarn`, `[Fact(Skip = "...")]`, or `[Ignore]`, **then** `scan_file_diffs` flags them with actionable `fix:` hints; **when** lines contain `[JsonIgnore]`, `#pragma warning restore`, `#nullable enable`, `// ReSharper restore`, or `.Skip(1)`, **then** `scan_file_diffs` produces zero findings.
- **Given** `doctor.py` with `"csharp"` in `policy.stacks`, **when** `dotnet`, `global.json`/SDK, or `obj/project.assets.json` is missing, **then** `doctor` emits `[fail]` with concrete `fix:`; when valid, `doctor` emits `[ok]`; in `--ci` mode `dotnet-restore` is skipped; when `"csharp"` is not enabled, those checks are omitted.
- **Given** a template rendered with `stacks: ["csharp"]` and `engine_series: "0.1"`, **then** `.blueprint.json` declares `"engine": ">=0.1.5,<0.2"` (while non-csharp presets keep `>=0.1,<0.2`), engine `0.1.4` fails with exit 3, and engine `0.1.5.dev0` passes.
- **Given** `copier copy --trust --defaults --data project_name=cs-demo --data stacks='["csharp"]'`, **then** zero Python/TS files are rendered, `dotnet restore` and `ai-guard lock` succeed, `ai-guard verify` passes (writing `.verify/REPORT.md`), C# config/project files are read-only, and pre-commit + `ai-guard ci` reject C# suppressions and test skips.
- **Given** `copier copy --trust --defaults --data project_name=all-demo --data stacks='["python", "typescript", "csharp"]'`, **then** `ai-guard doctor`, `ai-guard verify` (all 12 checks: 5 Python + 4 TypeScript + 3 C#), pre-commit, and `ai-guard ci` pass on Windows and Ubuntu in `engine-ci.yml`.

## 6. Atomic TDD steps

1. **S7.2 (Engine):** Add `engine/src/ai_guard/stacks/csharp.py`, register `"csharp"` in `STACK_REGISTRY`, bump `__version__` to `"0.1.5.dev0"`, update `verify.py` (`dotnet` `ToolMissingError`, `_STACK_FIX_HINTS`), add 7 C# rules to `guardrails.py`, add `DoctorProbes.run_command` and `dotnet`/`dotnet-sdk`/`dotnet-restore` checks to `doctor.py`, and add unit tests in `test_verify.py`, `test_doctor.py`, `test_policy.py`, and `test_guardrails.py`.
2. **S7.3 (Template & docs sync):** Update `copier.yml` (`stacks.choices`, `csharp_project_name`, copy-only `dotnet restore`), add C# preset configs/projects/smoke files, update `biome.json` exclusions, `.blueprint.json.jinja` (protected files + `>=0.1.5,<0.2` floor for `csharp`), `.gitignore.jinja`, `README.md.jinja`, `00-kickoff.md`, `ai-guard.yml.jinja`, `docs/specs/template.md`, `docs/specs/guardrails-lock.md`, and `docs/ARCHITECTURE.md`.
3. **S7.4 (C# & multi-stack E2E + CI):** Run live Copier smoke verification for `csharp` and `python + typescript + csharp` (`multi-csharp`), verify pre-commit/CI blocks with `fix:` hints, and expand `.github/workflows/engine-ci.yml` smoke matrix.
