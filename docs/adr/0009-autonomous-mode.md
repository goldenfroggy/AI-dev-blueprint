# ADR 0009: Optional autonomous mode (auto-PR)

- Status: Accepted
- Date: 2026-12-08
- Amends: [ARCHITECTURE.md](../ARCHITECTURE.md) Invariant 5, [ADR 0005](0005-task-state-review-gate.md), [ADR 0008](0008-human-only-commands.md)

## Context

Manual `ai-guard` workflows require a human to approve every `task start`, `git commit`, `git push`, and `task done` step. When a repository has a pre-approved backlog of Tier 2 specs, teams may want an AI harness session to execute, cross-vendor review, and open pull requests autonomously on isolated feature branches while keeping human control over specs, protected files, merges to `base`, and releases.

At the same time, autonomous mode must never become mandatory or leak into normal manual sessions: existing projects, non-autonomous workflows, and human-driven Tier 1/Tier 2 tasks must remain untouched unless the user opts in at project, queue, and session boundaries.

## Decision

### 1. Strict three-level optionality

Autonomous mode is strictly opt-in at three independent levels:

1. **Project level:** `.blueprint.json` keeps `schema_version: 1` and adds an optional `"autonomy"` configuration block (`autonomy.enabled: false` by default). Copier's `enable_autonomy` question defaults to `false`. Templates raise the `"engine"` floor to `>=0.1.6,<0.2` only when `enable_autonomy` is `true` (preserving compatibility for all non-autonomous `0.1.x` projects).
2. **Queue/spec level:** Autonomous execution reads an explicit task queue (`docs/BACKLOG.md` by default). Approving a spec (`status: APPROVED`) never auto-enqueues it; only specs explicitly listed in `docs/BACKLOG.md` are eligible for autonomous execution, allowing manual Tier 2 specs and autonomous backlog specs to coexist cleanly. Specs remain immutable.
3. **Session level:** Even when `autonomy.enabled` is `true`, a human must explicitly start each autonomous session via `ai-guard auto start` (or resume a stopped run via `ai-guard auto resume`). Without an active, non-stopped autonomous session, `auto next`, `auto review`, `auto ship`, and `Stop`-loop automation do not activate, and all standard workflows (`idle`, `--micro`, manual `task start` / `task done`, manual review, manual commit/push) behave identically to non-autonomous mode.

### 2. Amendment to Invariant 5 (Human in the loop)

Invariant 5 ("The human approves Specs, starts and finishes tasks, unlocks config, commits and pushes") is amended **only during an active autonomous session** started by a human:

- **Delegated within active session:** Cycling queued tasks (`ai-guard auto next`), invoking the headless cross-vendor reviewer (`ai-guard auto review`), and committing/pushing `<branch_prefix>*` (`ai/*`) branches + opening PRs (`ai-guard auto ship`).
- **Permanent human gates (unchanged):** Approving specs (`status: APPROVED`), `ai-guard unlock` and every protected-file change (any queued spec whose `touch` scope overlaps protected files is refused with `needs-human`), creating release tags, editing `.blueprint.json` `"autonomy"` configuration, and starting or resuming an autonomous session (`ai-guard auto start` / `auto resume`).

### 3. Amendment to ADR 0005 (Task phase state and review verdict gate)

- Autonomous tasks always run in isolated sibling worktrees (`<parent>/<repo>-worktrees/<task_id>`, branch `<branch_prefix><task_id>`, one active autonomous task at a time in v1) with a backward-compatible optional `auto: bool = False` flag in `<git-dir>/ai-guard/state.json` (`schema` stays `1`).
- Cross-worktree session state, queue status, budgets, and the kill switch persist in `<git-common-dir>/ai-guard/auto-state.json` (`schema: 1`) paired with the `<git-common-dir>/ai-guard/AUTO_STOP` sentinel file.
- `autonomy.review_gates` configures a non-empty subset of `["local", "ci"]`:
  - When `"local"` is enabled, `ai-guard auto review` executes a configured headless reviewer CLI whose vendor strictly differs from `executor` (a hard gate rather than a warning) and the engine writes `.verify/REVIEW.md`. While `state.auto` is `true` in `review` phase, `PreEdit` denies agent edits to `.verify/REVIEW.md`.
  - When `"ci"` is enabled, server-side `ai-guard/review` (specified separately in `docs/specs/autonomy-ci.md`) enforces the review gate on pull requests.

### 4. Amendment to ADR 0008 (Human-only commands and adapter rules)

- **Human-only (`ask`) commands preserved:** `ai-guard unlock`, `ai-guard task start`, `ai-guard task done`, raw `git commit`, and raw `git push` remain `ask` in `PreShell`. Agents never run raw `git commit` or `git push` in autonomous mode.
- **New human-only (`ask`) commands:** `ai-guard auto start` and `ai-guard auto resume`.
- **Engine-gated (`neutral` in `PreShell`):** `ai-guard auto next`, `ai-guard auto review`, `ai-guard auto ship`, `ai-guard auto status`, and `ai-guard auto stop` (kill switch). Mutating subcommands fail closed inside the engine unless `autonomy.enabled` is `true` and an active non-stopped session exists.
- **Hard push blocks:** When `autonomy.enabled` is `true`, `PreShell` denies `git push` flags/targets using `--force`, `-f`, `--force-with-lease`, `--force-if-includes`, `+refspec`, `base` branch pushes, `--tags`/`refs/tags/`, `--delete`/`-d`/`:<ref>`, or `--no-verify`/`-n`. Locally, `.githooks/pre-push` (`ai-guard check --pre-push`, a no-op when `autonomy.enabled` is `false` and overridable for human releases via `ai-guard unlock`) enforces the same constraints, backed server-side by GitHub rulesets (`docs/specs/autonomy-ci.md`).
- **Adapter L3 permissions unchanged:** Generated adapter files do **not** emit harness `permissions.allow` rules for `ai-guard auto *` (preserving [ADR 0004](0004-generated-adapter-files.md) and [ARCHITECTURE.md](../ARCHITECTURE.md) §7). User-level L3 allowlists remain user-managed and documented in `README.md`.

### 5. Controlled shipping, budgets, and audit

- `ai-guard auto ship` is the single shipping path: verify fresh `REPORT.md` -> check local cross-vendor `REVIEW.md` (if `"local"` gate active) -> run `check --staged` pipeline -> `git fetch origin <base>` and rebase on `origin/<base>` if `base` moved (re-verifying and re-reviewing after a clean rebase) -> commit with 5 audit trailers (`AI-Task`, `AI-Spec`, `AI-Executor`, `AI-Reviewer`, `AI-Fingerprint`) -> push `<branch_prefix><task_id>` -> create PR via `gh` (and request auto-merge only when `merge: "auto"`) -> clean up managed worktree.
- Task and run budgets (iterations, wall-clock minutes, consecutive failures) and rebase conflicts park the affected task as `stuck` without deleting commits or branches, and append to a local JSONL session log under `.verify/auto/`.
- Because autonomous sessions hold push-capable credentials (`gh`/Git), repository owners opting into `merge: "auto"` should pair local autonomy with narrow GitHub credentials and server-side branch protection (`docs/specs/autonomy-ci.md`) as the L6 floor.

## Consequences

- Existing projects and manual workflows experience zero breaking changes and zero extra prompts.
- Autonomous sessions are strictly bounded by approved queue entries, spec `touch` scopes, cross-vendor review, budgets, kill switch, and non-privileged `<branch_prefix>*` pushes.
- Harnesses with user-level L3 command confirmation prompts require the user to configure an allowlist for `ai-guard auto *` if unattended looping is desired.
