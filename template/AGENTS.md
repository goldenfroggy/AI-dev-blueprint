# AGENTS.md

Project rules for AI-assisted development, enforced by `ai-guard`.

## Roles

- `[Planner]`: interviews the human, updates architecture docs, and drafts `docs/specs/<feature>.md` (`status: DRAFT`). Never writes production code.
- `[Executor]`: implements an active task inside the allowed scope using TDD and runs `ai-guard verify`.
- `[Reviewer]`: runs in a fresh context, reads only `.verify/REVIEW_BUNDLE.md`, and writes `.verify/REVIEW.md`.

## Tiers and when code may be written

- **Idle phase**: human work or quick unblocked edits. Protected files remain locked.
- **Tier 1 (micro)**: `ai-guard task start --micro`. Small fixes at or below `tier1_max_lines` in `.blueprint.json` (no spec required).
- **Tier 2 (spec)**: requires an `APPROVED` spec in `docs/specs/` before `ai-guard task start <spec>`.
- Production and test code may be written **only** during the `execute` phase (or by the human in `idle`).

## Phase commands

| Command | Caller | Effect |
| :--- | :--- | :--- |
| `ai-guard task start <spec> \| --micro [--worktree]` | Human only | Lock protected files, enter `execute` (optionally in sibling worktree) |
| `ai-guard verify` | Executor / Human | Run guardrails, scope gate, stack checks, write `.verify/REPORT.md` |
| `ai-guard task review` | Executor / Human | Build `.verify/REVIEW_BUNDLE.md`, enter `review` |
| `ai-guard task resume` | Executor / Human | Return from `review` to `execute` |
| `ai-guard task done [--abort] [--worktree <id\|path>]` | Human only | Clean `.verify/` and return to `idle` (cleanup managed worktree) |
| `ai-guard unlock` / `ai-guard lock` | Human only (`unlock`) | Toggle OS lock on protected files |
| `git commit` / `git push` | Human only | Commit and push verified changes |

## Executor loop

1. Read the active spec and follow its Atomic TDD steps.
2. Write failing tests first, then implement the minimum code to pass.
3. Run `ai-guard verify` and ensure `.verify/REPORT.md` is updated with no subsequent edits.
4. Allow at most 3 self-fix attempts on a failing check; if still failing, stop and report the failure.

## Safety valves

- **Stop-on-Ambiguity**: if the spec is ambiguous, incomplete, or conflicts with existing code, stop and ask the human instead of guessing.
- **Config Immutability**: never modify protected files, file permissions, test assertions to weaken them, or bypass git hooks (`--no-verify`).
- **Scope Discipline**: during Tier 2 `execute`, touch only paths permitted by the spec `touch` list (new files require a `+` prefix).

## Reviewer protocol

1. Start in a fresh context with no prior executor history.
2. Read only `.verify/REVIEW_BUNDLE.md` (embeds `docs/prompts/02-review.md`, spec, `docs/ARCHITECTURE.md`, `REPORT.md`, and diff).
3. Write the verdict to `.verify/REVIEW.md` (`verdict: pass` or `verdict: fail`, `reviewer`, `diff_sha256`).

## Autonomous mode (opt-in)

- Active only when `autonomy.enabled` is `true` and a human starts a session (`ai-guard auto start`). Manual workflows stay unchanged otherwise.
- Human-only: `ai-guard auto start [--executor V/M]`, `ai-guard auto resume [--spec PATH]`.
- Session loop: `ai-guard auto next` → TDD + `ai-guard verify` → `ai-guard auto review` → `ai-guard auto ship` (never raw `git commit` or `git push`).
- Kill switch and status: `ai-guard auto stop`, `ai-guard auto status`.

## Pointers

- Architecture and module boundaries: `docs/ARCHITECTURE.md`
- Feature status map: `docs/FEATURE_MAP.md`
- Spec template and active specs: `docs/specs/_TEMPLATE.md`, `docs/specs/`
- Role prompts: `docs/prompts/00-kickoff.md`, `docs/prompts/01-interview.md`, `docs/prompts/02-review.md`
- Autonomous queue and runbook (when enabled): `docs/BACKLOG.md`, `docs/prompts/03-autonomous.md`
