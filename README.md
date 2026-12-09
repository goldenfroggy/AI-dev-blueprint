<div align="center">

# ai-dev-blueprint

**Deterministic, zero-token quality guardrails for AI-assisted development.**  
*Model-, provider-, and harness-agnostic enforcement built around `ai-guard` + Copier.*

[![Engine CI](https://github.com/goldenfroggy/AI-guard/actions/workflows/engine-ci.yml/badge.svg)](https://github.com/goldenfroggy/AI-guard/actions/workflows/engine-ci.yml)
![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B%20(stdlib%20only)-3776AB?logo=python&logoColor=white)
![Copier 9.5+](https://img.shields.io/badge/Copier-9.5%2B-0F766E)
![Stacks](https://img.shields.io/badge/Stacks-Python%20%C2%B7%20TypeScript%20%C2%B7%20C%23%20%C2%B7%20Media-6366F1)
![Harnesses](https://img.shields.io/badge/Harnesses-6%20Native%20%2B%20Generic-0284C7)

[Why?](#why-ai-dev-blueprint) · [Architecture](#how-engine-and-template-fit-together) · [Quick Start](#quick-start) · [Stacks](#supported-stacks) · [Harnesses](#supported-harnesses) · [Workflow](#workflow) · [CLI](#cli-reference) · [Docs](#documentation) · [Development](#development)

</div>

---

## Why `Ai-dev-blueprint`?

AI coding agents drift in long contexts, take shortcuts (skipped tests, lint suppressions, disabled type checks), edit outside task scope, or weaken config files to force checks green. `ai-dev-blueprint` prevents that mechanically:

- **Model-, provider-, and harness-agnostic:** Rules target workflow roles (`Planner`, `Executor`, `Reviewer`), never a specific model or vendor.
- **Referee outside the workspace:** Enforcement logic lives in the globally installed `ai-guard` CLI and server-side CI — not in scripts the agent can edit inside your repo.
- **Floor over ceiling (`L5` + `L6`):** Local pre-commit hooks and CI are the non-negotiable source of truth. Harness hooks give earlier, cheaper feedback without becoming a single point of failure.
- **Zero-token shift-left:** Mechanical violations (`# noqa`, `@ts-ignore`, `#pragma warning disable`, skipped tests, out-of-scope edits, protected-file writes) are blocked locally before Reviewer tokens or human attention are spent.
- **Actionable diagnostics:** Every blocking error, hook denial, drift failure, and `doctor` check outputs a concrete `fix:` command or next step.

> [!NOTE]
> **Threat model & human-in-the-loop:** Designed for cooperative-but-unreliable agents running as your OS user. The human retains authority over spec approval, task boundaries (`task start` / `task done`), protected-file unlocks (`ai-guard unlock`), git commits, and pushes. Opt-in autonomous mode ([ADR 0009](docs/adr/0009-autonomous-mode.md), off by default) requires human `ai-guard auto start` per session and moves the enforcement boundary server-side via GitHub Rulesets, a narrow repository credential, `ai-guard/review`, and `ai-red-main`.

---

## How Engine and Template Fit Together

`ai-dev-blueprint` is a hybrid monorepo split into two parts:

| Component | Lives in | Installed / Rendered | Upgrade Path |
| :--- | :--- | :--- | :--- |
| **`ai-guard` Engine** | `engine/` | Installed globally outside target repos (`Python 3.10+` stdlib only, zero runtime deps) | `uv tool install --force` inside the project's compatible `engine` range — **no `copier update` needed** |
| **Copier Template** | `template/` + `copier.yml` | Rendered into each target project (`.blueprint.json`, `.githooks/`, CI workflow, `AGENTS.md`, prompts, stack presets) | `ai-guard unlock` → `copier update --trust` → `ai-guard verify` → commit → `ai-guard lock` |

```mermaid
flowchart LR
    H["AI Harness / Developer"] -->|"hook JSON / CLI"| ENG
    subgraph ENG["ai-guard (Global Engine)"]
        AD["adapters/"]
        CORE["core/"]
        ST["stacks/"]
        AD --> CORE --> ST
    end
    subgraph PROJ["Target Project (Copier-rendered)"]
        CFG[".blueprint.json"]
        GEN["Generated Hooks & Bridges"]
        HOOK[".githooks/pre-commit"]
        CI[".github/workflows/ai-guard.yml"]
    end
    AD -. "adapters sync" .-> GEN
    CORE -- "reads" --> CFG
    HOOK -- "ai-guard check --staged" --> CORE
    CI -- "ai-guard ci" --> CORE
```

### Defense-in-Depth Layers

| Layer | Mechanism | Harness-dependent | Role |
| :---: | :--- | :---: | :--- |
| **L0** | `AGENTS.md` + generated bridges | Yes | Soft role and workflow guidance |
| **L1** | OS read-only lock (`ai-guard lock`) | No | Speed bump against accidental config edits |
| **L2** | Harness hooks / plugin via adapters | Yes | Real-time `PreEdit`, `PreShell`, `PostEdit`, and `Stop` enforcement |
| **L3** | Harness permission settings (user-level) | Yes | Extra confirmation prompts for mutating commands |
| **L4** | `ai-guard verify` | No | Local stack checks, scope gate, and `.verify/REPORT.md` attestation |
| **L5** | Pre-commit `ai-guard check --staged` (plus opt-in pre-push `check --pre-push`) | No | **Floor:** re-runs guardrails, fast checks, attestation gates, and local push blocks |
| **L6** | CI `ai-guard ci` (plus opt-in `ai-guard/review`, `ai-red-main`, GitHub Rulesets) | No | **Floor:** full server-side verification and autonomous PR/branch enforcement |

---

## Quick Start

**Prerequisites:** Python `3.10+`, Git, [`uv`](https://docs.astral.sh/uv/), and [`copier`](https://copier.readthedocs.io/) `>= 9.5` (`uv tool install copier`). Install target stack toolchains as needed (Node.js/`npm` for TypeScript, [.NET 10 SDK](https://dotnet.microsoft.com/download/dotnet/10.0) for C#, [FFmpeg](https://ffmpeg.org/download.html) for Media).

1. **Install the `ai-guard` engine globally:**

   ```sh
   uv tool install "git+https://github.com/goldenfroggy/AI-guard@engine-v0.1#subdirectory=engine"
   ```

2. **Scaffold a new project with Copier:**

   ```sh
   copier copy --trust https://github.com/goldenfroggy/AI-guard my-project
   cd my-project
   ```

   Copier automatically initializes Git, sets `core.hooksPath` to `.githooks`, installs selected stack dependencies, generates harness files (`ai-guard adapters sync`), and locks protected files (`ai-guard lock`).

3. **Verify the environment and run checks:**

   ```sh
   ai-guard doctor
   ai-guard verify
   ```

<details>
<summary>Pinning template tags &amp; upgrading later</summary>

- **Pin a specific template release:**
  ```sh
  copier copy --trust --vcs-ref template-v0.1.7 https://github.com/goldenfroggy/AI-guard my-project
  ```
- **Upgrade `ai-guard` patch releases (zero friction, no `copier update`):**
  ```sh
  uv tool install --force "git+https://github.com/goldenfroggy/AI-guard@engine-v0.1#subdirectory=engine"
  ```
- **Pull template updates into an existing project:**
  ```sh
  ai-guard unlock
  copier update --trust
  ai-guard verify
  git commit -am "chore: update blueprint template"
  ai-guard lock
  ```

</details>

---

## Supported Stacks

Select one or combine multiple stacks in Copier (for example `python + typescript`, `python + media`, or `python + typescript + csharp`):

| Stack | Toolchain & Checks | Architecture & Guardrails | Opt-in Extras |
| :--- | :--- | :--- | :--- |
| **Python** | `uv`, Ruff (lint, format, complexity), Pyright, `pytest` | `import-linter` (`core` / `infra` / `ui`), blocks `# noqa`, `# type: ignore`, `pytest.mark.skip` | `enable_clean_code_gates`: `pytest --cov` + `vulture` + `pragma-no-cover` block |
| **TypeScript** | `npm`, Biome v2, strict `tsc --noEmit`, Vitest | `dependency-cruiser` (`core` / `infra` / `ui`), blocks `@ts-ignore`, `@ts-nocheck`, `biome-ignore`, `.only(` | `enable_playwright`: protected `playwright.config.ts` + `.verify/playwright/` E2E |
| **C# (.NET 10)** | `dotnet` (`net10.0`, `global.json`), `.slnx`, `dotnet format`, `dotnet build -warnaserror`, xUnit, CPM + `packages.lock.json` | Compiler-enforced `ProjectReference` boundaries via locked `*.csproj`, blocks `#pragma warning disable`, `[SuppressMessage(`, `Skip =`, `<NoWarn>` | — |
| **Media** | `ai-guard verify --runtime` via `ffprobe` & `ffmpeg` | Stream/duration/codec/resolution metadata checks + full null decode + `## Media evidence` in `REPORT.md` | Custom rules in `.blueprint.json` `media` block |

---

## Supported Harnesses

| Harness | Tier | Generated / Managed Files | Notes |
| :--- | :--- | :--- | :--- |
| **Antigravity** | Native hooks (`L0–L6`) | `.agents/hooks.json`, `.agents/skills/` | Reads `AGENTS.md` natively |
| **Claude Code** | Native hooks (`L0–L6`) | `.claude/settings.json`, `CLAUDE.md`, `.claude/skills/` | `CLAUDE.md` bridges to `AGENTS.md` |
| **Gemini CLI** | Native hooks (`L0–L6`) | `.gemini/settings.json`, `GEMINI.md`, `.gemini/skills/` | `GEMINI.md` imports `@AGENTS.md` |
| **Codex CLI** | Native hooks (`L0–L6`) | `.codex/hooks.json`, `.agents/skills/` | Reads `AGENTS.md` natively; human-only commands instruct direct terminal run |
| **Cursor** | Native hooks (`L0–L6`) | `.cursor/hooks.json`, `.cursor/skills/` | Reads `AGENTS.md` natively |
| **OpenCode** | Native JS plugin (`L0–L6`) | `.opencode/plugins/ai-guard.js`, `.opencode/skills/` | Zero-dependency ESM plugin; reads `AGENTS.md` natively |
| **Generic** (Aider, web chat, etc.) | Floor (`L0`, `L1`, `L4–L6`) | — | Implicit fallback enforced by OS lock, `verify`, pre-commit, and CI |

---

## Workflow

- **Idle (human mode):** Edit non-protected files and commit normally. Pre-commit runs `ai-guard check --staged` (guardrails + fast checks).
- **Tier 1 (micro task):** `ai-guard task start --micro [--worktree]` → implement with TDD + `ai-guard verify` → human reviews diff & commits → `ai-guard task done`.
- **Tier 2 (spec task):** Draft and approve `docs/specs/<feature>.md` (`status: APPROVED`) → `ai-guard task start docs/specs/<feature>.md [--worktree]` → implement within declared `touch:` scope + `ai-guard verify` → `ai-guard task review` → fresh cross-vendor Reviewer writes `.verify/REVIEW.md` → human commits → `ai-guard task done [--worktree TARGET]`.
- **Parallel isolated tasks:** Pass `--worktree` to `task start` to isolate each task in a sibling `<parent>/<repo>-worktrees/<task_id>` worktree on branch `task/<task_id>` with its own `state.json` and OS lock.
- **Autonomous mode (opt-in):** Enable `enable_autonomy` in Copier (`autonomy.enabled: true`), list `APPROVED` Tier 2 specs in `docs/BACKLOG.md`, start with human-only `ai-guard auto start` (`auto resume` after stops), loop `auto next` -> TDD + `verify` -> `auto review` -> `auto ship` (rebase, 5 `AI-*` trailers, `ai/*` PR + optional auto-merge), and halt anytime with `ai-guard auto stop`.

---

## CLI Reference

<details>
<summary>Full <code>ai-guard</code> command reference</summary>

| Command | Caller | Purpose |
| :--- | :--- | :--- |
| `ai-guard --version` | Any | Print the installed engine version |
| `ai-guard doctor [--ci]` | Any | Report environment health, toolchains, harness hook wiring, and active layers |
| `ai-guard check --working \| --staged \| --range A...B \| --pre-push` | Any | Run diff guardrails (`--staged` runs the pre-commit pipeline; `--pre-push` runs opt-in autonomous push checks) |
| `ai-guard lock` | Any | Apply OS read-only lock to protected files |
| `ai-guard unlock` | Human | Remove OS read-only lock before editing protected config or running `copier update` |
| `ai-guard status` | Any | Print lock status and active task state |
| `ai-guard verify [--fast] [--runtime] [--no-report]` | Any | Run stack checks, scope gates, and write `.verify/REPORT.md` |
| `ai-guard ci --base REF [--head-ref BRANCH]` | CI | Full server-side enforcement pipeline (includes autonomous PR checks on `branch_prefix` PRs) |
| `ai-guard task start <SPEC \| --micro> [--executor VENDOR/MODEL] [--worktree]` | Human | Enter execute phase (optionally in an isolated sibling worktree) |
| `ai-guard task review` | Any | Generate `.verify/REVIEW_BUNDLE.md` and enter review phase |
| `ai-guard task resume` | Any | Return from `review` to `execute` phase |
| `ai-guard task done [--abort] [--worktree TARGET]` | Human | Clean `.verify/`, remove managed worktree (if used), and return to `idle` |
| `ai-guard task status` | Any | Print current task phase, spec, and worktree info |
| `ai-guard auto start [--executor VENDOR/MODEL] \| resume [--spec PATH]` | Human | Start or resume an opt-in autonomous auto-PR session |
| `ai-guard auto next \| review \| ship \| status \| stop` | Any | Cycle queued specs, run headless cross-vendor review, ship `ai/*` PRs, inspect state, or trigger kill switch |
| `ai-guard auto ci-review --base REF --head-ref BRANCH [--pr N] [--comment]` | CI | Run headless cross-vendor CI review and post `ai-guard/review` status |
| `ai-guard adapters sync [--check]` | Human / CI | Generate or drift-check harness adapter files |
| `ai-guard hook <HARNESS> <EVENT>` | Harness | Internal hook entrypoint reading stdin JSON and returning stdout JSON |

</details>

---

## Documentation

Start with **[ARCHITECTURE.md](docs/ARCHITECTURE.md)** for system context, invariants, threat model, enforcement layers, and known limitations.

### Component Specifications

| Area | Specifications |
| :--- | :--- |
| **Core & Guardrails** | [Engine CLI & Policy](docs/specs/engine-cli.md) · [Guardrails & Lock](docs/specs/guardrails-lock.md) · [Verify & Attestation](docs/specs/verify-attestation.md) · [CI](docs/specs/ci.md) |
| **Task Workflow** | [Task Workflow](docs/specs/task-workflow.md) · [Isolated Worktrees](docs/specs/task-worktree.md) |
| **Autonomous Mode** | [Autonomous Mode (Local)](docs/specs/autonomy.md) · [Autonomous Mode (CI & Server Gates)](docs/specs/autonomy-ci.md) |
| **Adapters & Template** | [Adapters (Core)](docs/specs/adapters.md) · [Adapters (Extended)](docs/specs/adapters-extended.md) · [Template](docs/specs/template.md) |
| **Stacks & Quality Gates** | [TypeScript Stack](docs/specs/stack-typescript.md) · [C# Stack](docs/specs/stack-csharp.md) · [Media Stack](docs/specs/stack-media.md) · [Clean-Code Gates](docs/specs/clean-code-gates.md) |

<details>
<summary>Architecture Decision Records (ADR 0001–0009)</summary>

- [ADR 0001 — Core + harness adapters inside the hybrid monorepo](docs/adr/0001-core-adapters-monorepo.md)
- [ADR 0002 — Harness-independent enforcement floor](docs/adr/0002-enforcement-floor.md)
- [ADR 0003 — Engine distribution through git tags and compatible ranges](docs/adr/0003-engine-distribution-versioning.md)
- [ADR 0004 — Engine-generated, committed adapter files](docs/adr/0004-generated-adapter-files.md)
- [ADR 0005 — Task phase state and review verdict gate](docs/adr/0005-task-state-review-gate.md)
- [ADR 0006 — Staging-stable tree fingerprint](docs/adr/0006-attestation-fingerprint.md)
- [ADR 0007 — Stdlib-parsable spec front-matter](docs/adr/0007-spec-front-matter.md)
- [ADR 0008 — Human-only commands through harness approval prompts](docs/adr/0008-human-only-commands.md)
- [ADR 0009 — Optional autonomous mode (auto-PR)](docs/adr/0009-autonomous-mode.md)

</details>

---

## Development

Tested on Windows (PowerShell / Git Bash), native Linux, and WSL. The engine runtime uses Python `3.10+` stdlib only (`unittest` test suite).

```sh
# Editable install for blueprint development
uv tool install -e ./engine
```

Run the engine unit test suite from the repository root:

```powershell
# PowerShell
$env:PYTHONPATH="engine/src"; python -m unittest discover -s engine/tests -t engine
```

```sh
# Bash / Linux / WSL
PYTHONPATH=engine/src python -m unittest discover -s engine/tests -t engine
```
