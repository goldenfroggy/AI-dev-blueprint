# ai-dev-blueprint — Architecture (v3)

> Supersedes [the v2 plan](archive/ai_dev_blueprint_implementation_plan_v2.md).
> Roadmap: [PLAN.md](PLAN.md). Decisions: [adr/](adr/). Component specs: [specs/](specs/).

## 1. Purpose

`ai-dev-blueprint` equips every new project with deterministic, zero-token quality guardrails that hold regardless of which AI model, which provider, or which agent harness edits the code.

It is a hybrid monorepo:

- `engine/` — the `ai-guard` CLI. Installed globally, outside every target workspace.
- `template/` — a thin Copier template that renders declarative project configuration.

## 2. Invariants

1. **Model, provider and harness agnostic.** Rules target roles (`[Planner]`, `[Executor]`, `[Reviewer]`), never models. Harness-specific code lives only in `engine/src/ai_guard/adapters/`.
2. **Referee outside the workspace.** Enforcement logic lives in the engine and in CI, not in files the agent edits.
3. **Floor over ceiling.** Correctness is decided by the harness-independent floor (pre-commit + CI). Harness hooks only give earlier, cheaper feedback.
4. **Shift-left to local (0 tokens).** Mechanical violations are blocked locally before Reviewer tokens or human attention are spent.
5. **Human in the loop.** The human approves Specs, starts and finishes tasks, unlocks config, commits and pushes. [ADR 0009](adr/0009-autonomous-mode.md) amends this only during an opt-in, human-started autonomous session (`ai-guard auto start`), delegating `auto next`, `auto review`, and `auto ship` on `<branch_prefix>*` PRs while keeping spec approval, protected-file edits, release tags, and `auto start`/`resume` human-gated.
6. **Cross-platform.** Windows (PowerShell, Git Bash), native Linux, and WSL (ext4 and `/mnt/*`). The engine runtime uses Python 3.10+ stdlib only. macOS is not tested.
7. **Versioned, zero-friction upgrades.** Patch releases inside a project's compatible engine range apply without `copier update`. An engine outside the range fails loudly.
8. **Actionable diagnostics.** Every blocking check, hook denial, drift error, and diagnostic failure must explain how to fix the issue (exact command or next step), not merely state that the action is forbidden.

## 3. Threat model

**Defended:** an agent that is cooperative but unreliable. It drifts from instructions in long contexts, takes shortcuts (skipped tests, lint suppressions), edits out of scope, or touches config to make checks pass. The agent runs as the same OS user as the human.

**Not defended:** a deliberately adversarial agent with unrestricted shell access where the human approves every prompt, or a human bypassing their own guardrails.

Consequences:

- The OS read-only lock is a speed bump, not a security boundary. The same user can undo it, and root ignores it.
- Local attestation files are not signed, because any key would be readable by the agent. Pre-commit re-runs the fast checks; CI re-runs everything.

**Autonomous mode (agent with push credentials):** When opt-in autonomous mode is enabled, the agent invokes `ai-guard auto ship` using `gh`/Git credentials on the same host. Local `PreShell` blocks and `.githooks/pre-push` remain speed bumps that a user-space process or `--no-verify` could bypass, so the enforcement boundary moves server-side to GitHub:

- Narrow repository-scoped token (`Contents`, `Pull requests`, `Issues`, `Metadata` only; no `Administration`, `Workflows`, `Secrets`, `Variables`, or `Environments`).
- GitHub Rulesets on `base` (PR required, strict status checks, no force push, no deletion), `refs/tags/*` (admin-only), and `<branch_prefix>*` (no force push).
- Server-side `ai-guard ci --head-ref` verification of all 5 `AI-*` trailers, range `AI-Fingerprint`, `APPROVED` Tier 2 `AI-Spec`, `spec.touch` scope, and zero protected-file overlap on `<branch_prefix>*` PRs, paired with `ai-guard/review` and `ai-red-main.yml` auto-revert + `autonomy-paused` issue.

## 4. System context

```mermaid
flowchart LR
    subgraph Harnesses
        AG["Antigravity / Claude Code"]
        EX["Gemini CLI / Codex / Cursor / OpenCode"]
        OT["Harness without hooks"]
    end
    subgraph Engine["ai-guard (global install)"]
        AD["adapters/"]
        CORE["core/"]
        ST["stacks/"]
    end
    subgraph Project["Target project (Copier-rendered)"]
        CFG[".blueprint.json"]
        GEN["Generated bridges and hook configs"]
        SPEC["docs/specs/*.md"]
        GH[".githooks/pre-commit, pre-push"]
        WF[".github/workflows/ai-guard.yml (+ ai-review, ai-red-main)"]
    end
    AG -- "hook JSON" --> AD
    EX -- "hook JSON / plugin" --> AD
    AD -- "canonical event" --> CORE
    CORE --> ST
    CORE -- reads --> CFG
    CORE -- reads --> SPEC
    AD -- "adapters sync" --> GEN
    GH -- "ai-guard check --staged" --> CORE
    WF -- "ai-guard ci" --> CORE
    OT -. "floor only" .-> GH
```

## 5. Repository layout

```text
ai-dev-blueprint/
├── docs/
│   ├── ARCHITECTURE.md
│   ├── PLAN.md
│   ├── specs/                      # One spec per component (front-matter + 6 sections)
│   ├── adr/                        # Architecture decision records
│   └── archive/                    # Superseded plans (v2)
├── .github/workflows/engine-ci.yml # Blueprint CI: OS x Python matrix + template smoke test
├── engine/
│   ├── pyproject.toml              # Console script `ai-guard`, zero runtime dependencies
│   ├── src/ai_guard/
│   │   ├── cli.py
│   │   ├── doctor.py               # Environment and active-layer report
│   │   ├── core/
│   │   │   ├── policy.py           # .blueprint.json loading, schema and engine-range checks
│   │   │   ├── version.py          # Minimal version-range parser
│   │   │   ├── frontmatter.py      # Minimal front-matter subset parser
│   │   │   ├── gitutil.py          # git subprocess helpers
│   │   │   ├── globs.py            # Glob matching with ** support
│   │   │   ├── events.py           # Canonical Event / Decision types
│   │   │   ├── rules.py            # Event -> Decision (PreEdit, PreShell, PostEdit, Stop)
│   │   │   ├── guardrails.py       # Diff scanner, protected files, hooksPath
│   │   │   ├── lock.py             # OS read-only lock
│   │   │   ├── state.py            # state.json load/save
│   │   │   ├── fingerprint.py      # Tree fingerprint (attestation hash)
│   │   │   ├── verify.py           # Check runner, REPORT.md, staged pipeline
│   │   │   ├── task.py             # Phase state machine
│   │   │   ├── spec_gate.py        # Touch scope, spec immutability, Tier 1 budget
│   │   │   ├── review.py           # Review bundle and verdict
│   │   │   ├── backlog.py          # docs/BACKLOG.md parser and dependency validator
│   │   │   ├── autonomy.py         # Opt-in auto-PR loop, budgets, kill switch, auto ship
│   │   │   ├── ci_review.py        # Autonomous PR verification, CI HTTP reviewer, GitHub probes
│   │   │   └── ci.py               # `ai-guard ci` orchestration
│   │   ├── stacks/
│   │   │   ├── python.py
│   │   │   ├── typescript.py
│   │   │   ├── csharp.py
│   │   │   └── media.py
│   │   └── adapters/
│   │       ├── base.py
│   │       ├── generic.py
│   │       ├── claude.py
│   │       ├── antigravity.py
│   │       ├── gemini_cli.py
│   │       ├── codex.py
│   │       ├── cursor.py
│   │       └── opencode.py
│   └── tests/                      # unittest + fixtures/<harness>/*.json
├── copier.yml
└── template/                       # See specs/template.md
```

## 6. Components

| Component | Responsibility | Spec |
| :--- | :--- | :--- |
| CLI, policy, versioning | Command surface, `.blueprint.json`, compatibility gate, distribution | [engine-cli.md](specs/engine-cli.md) |
| Guardrails and lock | Added-line scanner, protected files, hooksPath, OS lock | [guardrails-lock.md](specs/guardrails-lock.md) |
| Verify and attestation | Fingerprint, stack checks, REPORT.md, pre-commit pipeline | [verify-attestation.md](specs/verify-attestation.md) |
| Task workflow | Phases, spec format, scope gate, review bundle and verdict, isolated `--worktree` execution | [task-workflow.md](specs/task-workflow.md), [task-worktree.md](specs/task-worktree.md) |
| Adapters | Canonical events, rules, hook entry, generated files, drift, doctor | [adapters.md](specs/adapters.md), [adapters-extended.md](specs/adapters-extended.md) |
| Template | Copier questions, rendered files, Python / TypeScript / C# / Media presets | [template.md](specs/template.md) |
| TypeScript stack | `npm` preset, Biome/tsc/dependency-cruiser/Vitest checks, Playwright opt-in, multi-stack layout | [stack-typescript.md](specs/stack-typescript.md) |
| C# stack | `.NET 10` (`net10.0`), `.slnx`, locked `.csproj` `ProjectReference` boundaries, CPM + `packages.lock.json`, `dotnet` checks & guardrails | [stack-csharp.md](specs/stack-csharp.md) |
| Media stack | `verify --runtime` (`ffprobe` metadata/constraints + `ffmpeg` null decode), `## Media evidence` in `REPORT.md`, local `doctor` FFmpeg checks | [stack-media.md](specs/stack-media.md) |
| Clean-code gates | Opt-in Python `pytest --cov` and `vulture` gates, `pragma-no-cover` guardrail, `COVERAGE_FILE` isolation | [clean-code-gates.md](specs/clean-code-gates.md) |
| Autonomous mode | Opt-in local auto-PR loop (`BACKLOG.md`, budgets, kill switch, `auto review`/`ship`), CI cross-vendor review, rulesets, red-`main` revert | [autonomy.md](specs/autonomy.md), [autonomy-ci.md](specs/autonomy-ci.md) |
| CI | `ai-guard ci`, project workflow, blueprint workflow | [ci.md](specs/ci.md) |

## 7. Enforcement layers

| Layer | Mechanism | Harness-dependent | Role |
| :--- | :--- | :--- | :--- |
| L0 | `AGENTS.md` + generated bridges | Yes (loading) | Soft guidance |
| L1 | OS read-only lock | No | Speed bump against direct edits |
| L2 | Harness hooks through adapters | Yes | Real-time block and feedback |
| L3 | Harness permission settings (user-level, for example the Antigravity terminal policy) | Yes | Extra approval prompts; user-managed and documented only (no generated `permissions.allow`) |
| L4 | `ai-guard verify`: checks + scope gate + REPORT (plus opt-in `--runtime` media checks) | No | Agent self-check and attestation |
| L5 | Pre-commit `ai-guard check --staged` and opt-in pre-push `ai-guard check --pre-push` | No | **Floor**: re-runs guardrails/fast checks and blocks unsafe pushes locally |
| L6 | CI `ai-guard ci` (plus opt-in `ai-guard/review`, `ai-red-main`, GitHub Rulesets, narrow credential) | No | **Floor**: full re-run and autonomous PR/branch enforcement, server-side |

Harness tiers:

| Tier | Harnesses | Active layers |
| :--- | :--- | :--- |
| Native hooks | Antigravity, Claude Code, Gemini CLI, Codex CLI, Cursor | L0–L6 |
| Native hooks (local JS plugin) | OpenCode (`.opencode/plugins/ai-guard.js`) | L0–L6 |
| None | Aider, web chat, unknown harnesses (`generic`) | L0 (if `AGENTS.md` is read), L1, L4–L6 |

## 8. Canonical events

Detail: [adapters.md](specs/adapters.md) and [task-workflow.md](specs/task-workflow.md).

| Event | Fires | Decision |
| :--- | :--- | :--- |
| `PreEdit` | Before a file-write tool | Deny protected files, `.verify/**`, the active spec, paths outside the touch scope (Tier 2), and `BACKLOG.md` during active autonomous runs. Review phase: deny all except `.verify/REVIEW.md` (and deny `.verify/REVIEW.md` when `state.auto` is true) |
| `PreShell` | Before a shell tool | Deny dangerous commands (and hard push bypasses when `autonomy.enabled`); ask the human for human-only commands (including `auto start`/`auto resume`); otherwise no opinion |
| `PostEdit` | After a file-write tool | Report guardrail findings to the agent where the harness supports feedback |
| `Stop` | Agent ends its turn | In the execute phase, keep the agent working until REPORT matches the current fingerprint; in an active non-stopped autonomous session, drive the `auto next` → `verify` → `auto review` → `auto ship` loop |

## 9. State and artifacts

| Path | Committed | Protected | Written by |
| :--- | :--- | :--- | :--- |
| `.blueprint.json` | Yes | Always | Copier, human |
| `AGENTS.md`, `docs/prompts/*` | Yes | Yes | Copier, human |
| Generated adapter files | Yes | Yes (implicit) | `ai-guard adapters sync` |
| `docs/specs/<feature>.md` | Yes | Active spec during execute | `[Planner]`; human approves |
| `docs/BACKLOG.md` | Yes | During active auto run (`PreEdit`) | Human (opt-in autonomous queue) |
| `<git-dir>/ai-guard/state.json` | No (inside `.git`) | n/a | `ai-guard task *`, `auto *`, `lock`, `unlock` |
| `<git-common-dir>/ai-guard/auto-state.json`, `AUTO_STOP` | No (inside `.git`) | n/a | `ai-guard auto *` (cross-worktree session state and kill switch) |
| `.verify/REPORT.md`, `REVIEW_BUNDLE.md`, `REVIEW.md` | No (gitignored) | n/a | `verify`, `task review`, `[Reviewer]` / `auto review` |
| `.verify/auto/run-*.jsonl` | No (gitignored) | n/a | `ai-guard auto *` session audit log |
| `.verify/.coverage` | No (gitignored) | n/a | `verify` (`pytest-cov`, via `COVERAGE_FILE`) |
| `.verify/media/**` | No (gitignored) | n/a | Project media render pipeline (verified by `verify --runtime`) |

## 10. Workflow

```mermaid
stateDiagram-v2
    [*] --> idle
    idle --> execute: task start SPEC or --micro (human)
    execute --> review: task review (Tier 2, REPORT matches)
    review --> execute: task resume
    execute --> idle: commit + task done (human, Tier 1)
    review --> idle: commit + task done (human, Tier 2)
    execute --> idle: task done --abort (human)
```

- **Idle** is the human mode. Agents may edit, except protected files. Pre-commit runs guardrails and fast checks only; partial commits are allowed. CI runs everything.
- **Tier 1 (micro)**: `task start --micro [--worktree]`, at most `tier1_max_lines` changed lines, verify green, human reviews the diff, commit.
- **Tier 2 (spec)**: requires an `APPROVED` spec in `docs/specs/` → `task start <spec> [--worktree]` → Executor (TDD + verify) → `task review` → Reviewer in fresh context writes `REVIEW.md` → human commits → `task done [--worktree TARGET]`. Parallel tasks run safely in sibling `<parent>/<repo>-worktrees/<task_id>` worktrees (`task/<task_id>` branch, isolated `state.json` and OS lock).
- **Autonomous mode (opt-in, [ADR 0009](adr/0009-autonomous-mode.md))**: opt-in at project (`autonomy.enabled`), queue (`docs/BACKLOG.md`), and session (`ai-guard auto start`) boundaries. Picks ready `APPROVED` Tier 2 specs without protected-file overlap (`needs-human` otherwise) into `<branch_prefix><task_id>` worktrees, runs `verify`, `auto review` (local cross-vendor CLI) and/or `ai-guard/review` (CI), and `auto ship` (rebase, 5 `AI-*` trailers, PR + optional auto-merge, worktree cleanup); budgets, rebase conflicts, or `ai-guard auto stop` park work safely as `stuck` without deleting commits.

## 11. Versioning and distribution

- Engine tags: immutable `engine-vX.Y.Z` and floating `engine-vX.Y` (moved to the latest patch).
- Template tags: `template-vX.Y.Z`.
- Install (dev machines and CI): `uv tool install "git+<repo-url>@engine-vX.Y#subdirectory=engine"`. Editable install only for blueprint development.
- `.blueprint.json` declares `schema_version` and an `engine` range (for example `>=0.1,<0.2`). Pre-1.0: patch = compatible, minor = may break.

## 12. Harness support roadmap

| Harness | Stage | Mechanism |
| :--- | :--- | :--- |
| generic | S4 | Floor only; no generated files |
| Claude Code | S4 | `.claude/settings.json` hooks, `CLAUDE.md`, `.claude/skills/` |
| Antigravity | S4 | `.agents/hooks.json`, `.agents/skills/`; reads `AGENTS.md` natively |
| Gemini CLI | S6 | `.gemini/settings.json` hooks (`BeforeTool`/`AfterTool`/`AfterAgent`), `GEMINI.md` (`@AGENTS.md`), `.gemini/skills/` |
| Codex CLI | S6 | `.codex/hooks.json` hooks (`PreToolUse`/`PostToolUse`/`Stop`), `.agents/skills/`; reads `AGENTS.md` natively |
| Cursor | S6 | `.cursor/hooks.json` (`version: 1`, `failClosed: true`), `.cursor/skills/`; reads `AGENTS.md` natively |
| OpenCode | S6 | `.opencode/plugins/ai-guard.js` (zero-dependency ESM plugin), `.opencode/skills/`; reads `AGENTS.md` natively |

## 13. Decisions

| ADR | Title |
| :--- | :--- |
| [0001](adr/0001-core-adapters-monorepo.md) | Core + harness adapters inside the hybrid monorepo |
| [0002](adr/0002-enforcement-floor.md) | Harness-independent enforcement floor |
| [0003](adr/0003-engine-distribution-versioning.md) | Engine distribution through git tags and compatible ranges |
| [0004](adr/0004-generated-adapter-files.md) | Engine-generated, committed adapter files |
| [0005](adr/0005-task-state-review-gate.md) | Task phase state and review verdict gate |
| [0006](adr/0006-attestation-fingerprint.md) | Staging-stable tree fingerprint |
| [0007](adr/0007-spec-front-matter.md) | Stdlib-parsable spec front-matter |
| [0008](adr/0008-human-only-commands.md) | Human-only commands through harness approval prompts |
| [0009](adr/0009-autonomous-mode.md) | Optional autonomous mode (auto-PR) |

## 14. Known limitations and open items

Limitations:

- Hook payload formats change between harness versions. Mitigation: real payload fixtures, `ai-guard doctor`, and the floor.
- On Windows, git cannot replace read-only files during checkout, pull, or `copier update`. Run `ai-guard unlock` first.
- Root ignores read-only permissions. On WSL `/mnt/*` (`drvfs`) without the `metadata` mount option, `chmod` only toggles the Windows read-only attribute (so `open` write denial works via `PermissionError` at mode `0555`, while full POSIX mode bits are ignored); `lock`/`status`/`doctor` still warn with an actionable `fix:`.
- Antigravity `PostToolUse` cannot return feedback. PostEdit findings surface at Stop and verify instead.
- The `PreShell` deny-list is a regex heuristic. The floor remains the authority.
- Claude Code on Windows (observed in v2.1.333) exposes a `PowerShell` tool alongside `Bash`, while `.claude/settings.json` currently matches `Bash` only. The floor (pre-commit + CI) remains the authority; extending the Claude adapter matcher is tracked as a follow-up.
- Copier records `git describe --tags` into `.copier-answers.yml` (`_commit`). Sharing a commit between floating `engine-vX.Y` and `template-vX.Y.Z` can record `engine-vX.Y` as `_commit`; keep template releases on a separate commit from floating engine tags so subsequent `copier update` 3-way diffs use a stable base.
- Copier 9 replays `_tasks` inside temporary non-git directories (`old_copy`/`new_copy`) during `copier update`. All `_tasks` in `copier.yml` are gated to `_copier_operation == 'copy'` (starting in `template-v0.1.3`); projects migrating from `<= template-v0.1.2` must pass `--skip-tasks` once on `copier update`, then run `ai-guard adapters sync` and `ai-guard verify`.
- Gemini CLI `timeout` in `.gemini/settings.json` is in milliseconds (`10000`/`30000`); `adapters sync` overwrites project `.gemini/settings.json`, and user-level folder trust or `--yolo` remains L3.
- Codex CLI ignores `.codex/hooks.json` in untrusted projects or after hook hash drift, and `apply_patch` hook dispatch varies across Codex CLI releases (`doctor` warns with `fix:`; the floor still enforces). Because Codex `PreToolUse` `ask` support is unverified across versions, `ask` renders as `"permissionDecision": "deny"` instructing the human to run the command directly in their terminal.
- Cursor `afterFileEdit` cannot return feedback (findings surface at `stop` and `ai-guard verify`); user-level Auto-Run / Allowlist settings remain L3.
- OpenCode `tool.execute.before` has no interactive confirmation API, so `ask` renders as `{"action": "deny"}` instructing the human to run the command directly in their terminal; user `opencode.json` `permission` rules remain user-managed (never modified by `adapters sync`).
- On Windows hosts where PowerShell `ExecutionPolicy` blocks `npm.ps1`, `verify.py` resolves `cmd[0]` via `shutil.which` without `shell=True` (executing `npm.cmd`) and `copier.yml` keeps `npm install` as a string `_task` (`shell=True` via `cmd.exe`, also resolving `npm.cmd`).
- GitHub Actions `actions/checkout@v4` on `pull_request` events checks out the 2-parent synthetic merge commit `refs/pull/<n>/merge`; `verify_autonomous_pr` and `auto_ci_review` automatically resolve `HEAD^2` as the PR head commit when `GITHUB_REF` matches `^refs/pull/\d+/merge$`.
- `ai-red-main.yml` using the default `GITHUB_TOKEN` requires enabling **Allow GitHub Actions to create and approve pull requests** (`can_approve_pull_request_reviews=true`) in repository Settings -> Actions -> General, and `GITHUB_TOKEN`-created revert PRs do not trigger `pull_request` workflows under strict rulesets until a human closes and reopens the revert PR.

Resolved in S4.0:

1. Antigravity "no opinion" `PreToolUse` output must be empty stdout `""` (exit 0) to keep the default permission flow; returning `{}` causes Antigravity to fail-closed (`tool call denied by pre-tool hook:`). `PostToolUse` and `Stop` accept `{}`.
2. Antigravity tool names and argument keys confirmed from live captures: `write_file` (`args.Path`), `edit_file` (`args.Path`), `run_command` (`args.CommandLine`). `Stop` also fires with `fullyIdle: false` when a tool backgrounds, so non-idle or non-`NO_TOOL_CALL` stops return neutral.
3. Claude Code `PreToolUse` (`Write`, `Edit`, `Bash`), `PostToolUse`, and `Stop` (`stop_hook_active`, `background_tasks`) payloads confirmed from live CLI captures; output contracts (`hookSpecificOutput.permissionDecision`, `{"decision": "block", "reason": ...}`) confirmed against official docs (live block verification in S4.8).

Resolved in S5.0:

4. Blueprint repository (`goldenfroggy/AI-guard`) switched to public so generated project CI workflows install `ai-guard` from git tags without authentication tokens.

Resolved in S6:

5. Verified official hook, plugin, and permission docs (2026-12-02) and implemented `gemini_cli`, `codex`, `cursor`, and `opencode` adapters (`docs/specs/adapters-extended.md`) with doc-verified synthetic payload fixtures (`engine/tests/fixtures/{gemini_cli,codex,cursor,opencode}/`). Live payload capture via `AI_GUARD_HOOK_RECORD` remains a non-blocking hardening follow-up as each CLI is tested live.
