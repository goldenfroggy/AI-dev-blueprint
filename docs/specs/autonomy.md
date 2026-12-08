---
status: APPROVED
tier: 2
touch:
  - engine/src/ai_guard/__init__.py
  - engine/src/ai_guard/cli.py
  - engine/src/ai_guard/core/policy.py
  - engine/src/ai_guard/core/state.py
  - engine/src/ai_guard/core/gitutil.py
  - engine/src/ai_guard/core/rules.py
  - engine/src/ai_guard/core/spec_gate.py
  - engine/src/ai_guard/core/task.py
  - engine/src/ai_guard/core/guardrails.py
  - +engine/src/ai_guard/core/backlog.py
  - +engine/src/ai_guard/core/autonomy.py
  - +engine/tests/test_backlog.py
  - +engine/tests/test_autonomy.py
  - engine/tests/test_policy.py
  - engine/tests/test_rules.py
  - engine/tests/test_cli.py
  - copier.yml
  - template/.blueprint.json.jinja
  - template/AGENTS.md
  - template/README.md.jinja
  - +template/.githooks/{% if enable_autonomy %}pre-push{% endif %}
  - +template/docs/{% if enable_autonomy %}BACKLOG.md{% endif %}
  - +template/docs/prompts/{% if enable_autonomy %}03-autonomous.md{% endif %}
  - docs/ARCHITECTURE.md
  - docs/specs/template.md
  - docs/specs/engine-cli.md
  - docs/specs/task-workflow.md
  - docs/specs/guardrails-lock.md
  - docs/specs/adapters.md
---

# Spec: Optional autonomous mode (local auto-PR loop)

Implements [ADR 0009](../adr/0009-autonomous-mode.md). Autonomous mode is strictly optional at three boundaries: project opt-in (`autonomy.enabled: false` and Copier `enable_autonomy: false` by default), queue opt-in (`docs/BACKLOG.md`), and per-session opt-in (`ai-guard auto start` human-only approval). Normal manual workflows remain unchanged.

## 1. Scope / Out of scope

**In scope:**

- Optional backward-compatible `"autonomy"` block in `.blueprint.json` (`engine/src/ai_guard/core/policy.py`, `schema_version` stays `1`, `enabled: false` by default).
- Engine-range floor `>=0.1.6,<0.2` in `template/.blueprint.json.jinja` only when `enable_autonomy` is `true` and `engine_series == "0.1"` (`__version__` bumped to `"0.1.6.dev0"` in S7.8).
- Stdlib-only `docs/BACKLOG.md` Markdown queue parser (`engine/src/ai_guard/core/backlog.py`) with dependency and cycle validation.
- Cross-worktree session state `<git-common-dir>/ai-guard/auto-state.json`, `<git-common-dir>/ai-guard/AUTO_STOP` kill-switch sentinel, and backward-compatible `TaskState.auto: bool = False` in `state.json` (`STATE_SCHEMA_VERSION = 1`).
- Local JSONL session log under `<main_repo_root>/.verify/auto/run-<run_id>.jsonl`.
- Engine commands (`cli.py`, `core/autonomy.py`): `ai-guard auto start|next|review|ship|status|stop|resume`, plus `ai-guard check --pre-push`.
- Protected-file scope refusal (`needs-human`), isolated sibling worktree execution (`<branch_prefix><task_id>`), headless cross-vendor reviewer runner, controlled `auto ship` (rebase on `origin/<base>`, 5 commit trailers, `gh` PR + auto-merge + notifications, worktree cleanup), budget enforcement and non-destructive `stuck` parking.
- Hard push blocks in `PreShell` (`core/rules.py`), `ai-guard check --pre-push`, and `template/.githooks/{% if enable_autonomy %}pre-push{% endif %}`.
- `PreEdit` protection of `.verify/REVIEW.md` during active autonomous review (`state.auto == true`) and `policy.autonomy.backlog` during active autonomous sessions; `Stop`-rule loop guidance gated strictly on an active non-stopped autonomous session.
- Copier opt-in (`enable_autonomy: false` default), template files (`BACKLOG.md`, `03-autonomous.md`, `pre-push`, `AGENTS.md` < 120 lines, `README.md.jinja`), doc sync, and unit tests.

**Out of scope:**

- Server-side CI review job (`ai-review.yml`), red-`main` auto-revert workflow, CI trailer/fingerprint verification, and remote `doctor` ruleset/auth probes (deferred to S7.12/S7.13 `docs/specs/autonomy-ci.md`).
- Parallel autonomous workers (v1 enforces one active autonomous task at a time).
- Emitting L3 `permissions.allow` rules into generated harness adapter files (`adapters/*.py` remain untouched).
- Changing `.blueprint.json` `schema_version` or `state.json` `schema` from `1`.
- Mutating `docs/BACKLOG.md` or `docs/specs/*.md` from the engine.
- Non-GitHub hosting providers such as GitLab MRs (deferred to S8.6).
- Making autonomous mode mandatory or auto-starting on `task start` / `Stop`.

## 2. Data contracts

### 2.1 `.blueprint.json` `"autonomy"` config (`engine/src/ai_guard/core/policy.py`)

Add `"autonomy"` to `_OPTIONAL_KEYS`. When omitted or `{}`, defaults yield `AutonomyConfig(enabled=False)`.

Schema with defaults:

```json
"autonomy": {
  "enabled": false,
  "base": "main",
  "branch_prefix": "ai/",
  "backlog": "docs/BACKLOG.md",
  "merge": "manual",
  "review_gates": ["local"],
  "executor": null,
  "reviewers": {},
  "budgets": {
    "max_task_iterations": 12,
    "max_task_minutes": 45,
    "max_task_consecutive_failures": 3,
    "max_run_tasks": 10,
    "max_run_minutes": 180,
    "max_run_consecutive_failures": 2,
    "reviewer_timeout_seconds": 300
  },
  "notifications": {
    "pr_comment": true,
    "issue_on_stuck": true
  }
}
```

Frozen dataclasses (`slots=True`):

- `AutonomyBudgetsConfig(max_task_iterations: int = 12, max_task_minutes: int = 45, max_task_consecutive_failures: int = 3, max_run_tasks: int = 10, max_run_minutes: int = 180, max_run_consecutive_failures: int = 2, reviewer_timeout_seconds: int = 300)`
- `AutonomyNotificationsConfig(pr_comment: bool = True, issue_on_stuck: bool = True)`
- `ReviewerCommandConfig(id: str, argv: tuple[str, ...])`
- `AutonomyConfig(enabled: bool = False, base: str = "main", branch_prefix: str = "ai/", backlog: str = "docs/BACKLOG.md", merge: Literal["manual", "auto"] = "manual", review_gates: tuple[str, ...] = ("local",), executor: str | None = None, reviewers: tuple[ReviewerCommandConfig, ...] = (), budgets: AutonomyBudgetsConfig = AutonomyBudgetsConfig(), notifications: AutonomyNotificationsConfig = AutonomyNotificationsConfig())`
- Attach `autonomy: AutonomyConfig = AutonomyConfig()` on `Policy`.

Validation rules (unknown sub-keys or invalid values raise `PolicyError`, exit `3`, naming the offending field):

| Field | Type | Default | Constraints |
| :--- | :--- | :--- | :--- |
| `autonomy` | `object` | `{}` | Only keys in `{enabled, base, branch_prefix, backlog, merge, review_gates, executor, reviewers, budgets, notifications}` |
| `autonomy.enabled` | `bool` | `false` | Strict `bool` |
| `autonomy.base` | `str` | `"main"` | Non-empty branch name without whitespace, `..`, `^`, `~`, `:`, `?`, `*`, `[`, `\`, or leading/trailing `/` |
| `autonomy.branch_prefix` | `str` | `"ai/"` | Non-empty string ending with `/`, valid ref prefix, normalized `/` != `autonomy.base + "/"` |
| `autonomy.backlog` | `str` | `"docs/BACKLOG.md"` | Repo-relative path (`_require_repo_relative_path`; no leading `/`, drive letter, or `..`) |
| `autonomy.merge` | `str` | `"manual"` | `"manual"` or `"auto"` |
| `autonomy.review_gates` | `list[str]` | `["local"]` | Non-empty unique list; each element in `{"local", "ci"}` |
| `autonomy.executor` | `str \| null` | `null` | When non-null: `<vendor>/<model>` (exactly one `/` separating non-empty vendor and model, no whitespace) |
| `autonomy.reviewers` | `object` | `{}` | Keys are `<vendor>/<model>`; values are non-empty `list[str]` argv (non-empty strings). Empty `{}` is schema-valid so fresh Copier projects pass `adapters sync`/`lock`/`verify`; `auto start` / `auto review` fail closed with `fix:` when `"local"` is in `review_gates` and no cross-vendor reviewer exists |
| `autonomy.budgets.*` | `int` | See schema | Strict `int` (not `bool`), `>= 1` for all 7 integer fields |
| `autonomy.notifications.*` | `bool` | `true` | Strict `bool` for `pr_comment` and `issue_on_stuck` |

Engine floor:

- `template/.blueprint.json.jinja` computes `min_engine = '0.1.6'` when `enable_autonomy and engine_series == '0.1'` (taking precedence over `'0.1.5'` for `csharp`), otherwise preserves existing `min_engine` logic.

### 2.2 Backlog queue parser (`engine/src/ai_guard/core/backlog.py`)

- Parses `policy.autonomy.backlog` (e.g. `docs/BACKLOG.md`).
- Supported task lines (leading whitespace allowed):
  - `- [ ] <spec_path>` (or `* [ ] <spec_path>`)
  - `- [x] <spec_path>` / `- [X] <spec_path>` (or `* [x] <spec_path>`)
  - Optional trailing dependency clause: `(depends: path1, path2)` (comma-separated repo-relative paths).
- Blank lines, Markdown headings (`#`), prose lines, and HTML comments (`<!-- ... -->`) are ignored. Malformed checkbox lines (missing path or malformed trailing metadata) raise `BacklogError` (exit `3`) with file, line number, and `fix:`.
- Frozen `BacklogItem(spec: str, checked: bool, depends: tuple[str, ...], line_no: int)` and `BacklogError(ValueError)`.
- Validation:
  1. Normalize paths via `normalize_path`; reject absolute paths, drive letters, and `..` segments.
  2. Reject duplicate `spec` entries across the backlog (naming both line numbers).
  3. Reject `depends` entries referencing specs not present in the backlog (or self-dependencies).
  4. Reject dependency cycles via DFS (printing the cycle path and `fix:`).
- Dependency satisfaction during `auto next`: dependency `dep` is satisfied if `dep_item.checked` is `True` OR `auto_state.tasks.get(dep)` has `status == "done"`.
- The engine **never** edits `docs/BACKLOG.md` or `docs/specs/*.md`; humans may tick `[x]` at their discretion, and `auto-state.json` tracks runtime `done`/`stuck`/`needs_human` status across runs.

### 2.3 State persistence & session log (`core/state.py`, `core/autonomy.py`)

- `TaskState` (`<git-dir>/ai-guard/state.json`, `STATE_SCHEMA_VERSION = 1`):
  - Add backward-compatible field `auto: bool = False`.
  - `_parse_state` defaults missing `auto` to `False` and requires strict `bool` (raises `StateError` otherwise).
  - `reset_state` resets `auto` to `False`.
- `AutoState` (`<git-common-dir>/ai-guard/auto-state.json`, `AUTO_STATE_SCHEMA_VERSION = 1`, atomic temp-file + `os.replace` writes):
  - `schema: int = 1`
  - `active: bool = False`
  - `stopped: bool = False`
  - `stop_reason: str | None = None`
  - `run_id: str | None = None`
  - `run_started: str | None = None`
  - `executor: str | None = None`
  - `run_tasks_completed: int = 0`
  - `run_consecutive_failures: int = 0`
  - `active_task_id: str | None = None`
  - `active_spec: str | None = None`
  - `active_worktree: str | None = None`
  - `active_branch: str | None = None`
  - `tasks: dict[str, AutoTaskRecord]` (keyed by normalized repo-relative `spec` path)
- `AutoTaskRecord` fields:
  - `status: Literal["pending", "in_progress", "done", "stuck", "needs_human"]`
  - `task_id: str | None = None`
  - `branch: str | None = None`
  - `worktree: str | None = None`
  - `started: str | None = None`
  - `updated: str | None = None`
  - `iterations: int = 0`
  - `consecutive_failures: int = 0`
  - `tokens_reported: int | None = None` (optional best-effort capture if a CLI reports token usage)
  - `pr_url: str | None = None`
  - `issue_url: str | None = None`
  - `reason: str | None = None`
- Kill switch sentinel: `<git-common-dir>/ai-guard/AUTO_STOP` (plain UTF-8 text file containing stop reason/timestamp). Presence of `AUTO_STOP` OR `auto_state.stopped == True` immediately halts mutating `auto` steps and suppresses `Stop`-rule continuation.
- Session log: `<main_repo_root>/.verify/auto/run-<run_id>.jsonl`, append-only JSON lines (`ts`, `event`, `spec`, `task_id`, `detail`, optional `tokens`).

### 2.4 CLI command surface (`cli.py`, `core/autonomy.py`)

All `auto` commands enforce optionality first: if `not policy.autonomy.enabled`, mutating subcommands (`start`, `next`, `review`, `ship`, `resume`) exit `1` with:
`autonomy is disabled in .blueprint.json; fix: continue with manual 'ai-guard task start' or ask a human to unlock .blueprint.json and set autonomy.enabled=true.`

| Command | Caller | Preconditions & Behavior | Exit |
| :--- | :--- | :--- | :--- |
| `ai-guard auto start [--executor VENDOR/MODEL]` | Human only (`ask`) | Requires `autonomy.enabled == true`, invoking from main checkout (`not is_linked_worktree`), clean tree vs `HEAD` (ignoring `.verify/**`), valid backlog file, non-null effective `executor` (`--executor` or `policy.autonomy.executor`), and at least one cross-vendor reviewer in `policy.autonomy.reviewers` when `"local" in policy.autonomy.review_gates`. Clears `AUTO_STOP`, initializes fresh `run_id`, sets `active=True, stopped=False`, resets run counters, preserves prior `tasks` history (`done`/`stuck`/`needs_human`). | `0` / `1` / `3` |
| `ai-guard auto stop [--reason TEXT]` | Any (kill switch) | Writes `<git-common-dir>/ai-guard/AUTO_STOP`, sets `stopped=True, active=False, stop_reason=...` in `auto-state.json` (creates file if absent), logs `auto_stop`. Never deletes worktrees or branches. | `0` |
| `ai-guard auto resume [--spec PATH]` | Human only (`ask`) | Requires `autonomy.enabled == true` and existing `auto-state.json`. Clears `AUTO_STOP`, sets `stopped=False, active=True, stop_reason=None, run_consecutive_failures=0`. If `--spec` is given (and exists in `tasks` as `stuck` or `needs_human`), resets that task record to `pending` (with `iterations=0, consecutive_failures=0`) so `auto next` can retry it. | `0` / `1` / `3` |
| `ai-guard auto status` | Any | Prints `enabled`, `active`, `stopped`, `kill_switch_file`, `run_id`, `executor`, `active_spec`/`active_worktree`, `run_tasks_completed`/`max_run_tasks`, and per-task summary from `backlog` + `auto-state.json`. Works cleanly even when `autonomy.enabled == false`. | `0` |
| `ai-guard auto next` | Agent / Human (`neutral`) | Requires `autonomy.enabled == true`, `active == true`, not stopped (`AUTO_STOP` absent and `stopped == False`), no active task already in progress, and run budgets within limits. Scans `backlog` top-to-bottom for unchecked item whose record is `None` or `"pending"` with all `depends` satisfied: (a) if spec missing or `status != "APPROVED"`, marks `needs_human` and continues scanning or stops with exit `1` + `fix:`; (b) checks conservative protected-file overlap between `spec.touch` and `protected_files + enabled_owned_paths(harnesses)` (exact/glob overlap, including wildcard overlap): if overlap exists, marks `needs_human` with exact path reason, logs event, never creates worktree, and continues to next eligible task (or exits `1` with `needs-human` summary if none ready); (c) allocates `<parent>/<repo>-worktrees/<task_id>` + branch `<branch_prefix><task_id>` (collision suffix `-2`, `-3`, ...), sets worktree `state.json` (`phase="execute"`, `tier=2`, `auto=True`, `worktree=True`, `worktree_branch=branch`), locks worktree, updates `auto-state.json` `in_progress`, prints worktree path and `next: cd "<wt_root>"`. If all backlog items are `done` (or checked), sets `active=False` and exits `0` (`queue complete`). | `0` / `1` / `3` |
| `ai-guard auto review` | Agent / Human (`neutral`) | Runs inside active auto worktree (`state.auto == true`). Checks kill switch and budgets. If `"local"` not in `policy.autonomy.review_gates`, prints notice (`local review gate skipped; CI gate 'ai-guard/review' required`) and exits `0`. Otherwise verifies fresh `.verify/REPORT.md`, runs `task_review(repo_root)` to write `.verify/REVIEW_BUNDLE.md` and enter `review` phase, picks the first configured reviewer in `policy.autonomy.reviewers` whose vendor `!= extract_vendor(state.executor)` (fails closed with exit `1` + `fix:` if none), runs argv (`shutil.which(argv[0])`, `shell=False`, timeout `budgets.reviewer_timeout_seconds`, replacing `{bundle_path}` arg placeholder or piping `REVIEW_BUNDLE.md` to stdin), parses stdout (or `.verify/REVIEW.md` fallback if reviewer wrote it? No — engine writes `.verify/REVIEW.md` directly from validated stdout markdown front-matter + body so agents cannot spoof it), validates `verdict in {"pass", "fail"}` and matching `diff_sha256 == fp.fingerprint`. On `pass`: writes `.verify/REVIEW.md`, resets task `consecutive_failures = 0`, exits `0`. On `fail` or invalid/timed-out reviewer output: increments task `consecutive_failures`; if over `max_task_consecutive_failures`, parks task `stuck` (`task_resume` skipped, branch/worktree preserved, optional issue created) and exits `1`; otherwise calls `task_resume(repo_root)` (`phase="execute"`) and exits `1` with findings + `fix:`. | `0` / `1` / `3` |
| `ai-guard auto ship` | Agent / Human (`neutral`) | Runs inside active auto worktree (`state.auto == true`). Checks kill switch and budgets; ensures `verify` report (`REPORT.md`) is fresh; if `"local"` in `review_gates`, runs `check_review_gate` requiring `verdict == "pass"` and matching `diff_sha256`. Stages working changes (excluding `.verify/**`) and runs `run_staged_pipeline`. Runs `git fetch origin <base>`; commits with 5 trailers (`AI-Task`, `AI-Spec`, `AI-Executor`, `AI-Reviewer`, `AI-Fingerprint`). If `origin/<base>` is not an ancestor of `HEAD`, runs `git rebase origin/<base>`: on conflict, aborts rebase (`git rebase --abort`), parks task as `stuck` (keeping branch + worktree, creating optional `gh` issue), exits `1` + `fix:`; on clean rebase, re-runs `run_verify` (and `auto review` if `"local"` in `review_gates`) and amends commit with refreshed `AI-Fingerprint` / `AI-Reviewer` (parking `stuck` without pushing if post-rebase checks fail). Pushes `git push origin <branch>` (never `--force`, never `base`, never tags). Runs `gh pr create --base <base> --head <branch>` with `REPORT.md` + `REVIEW.md` summary (plus `gh pr comment` if `notifications.pr_comment`). If `merge == "auto"`, requests `gh pr merge <pr_url> --auto --squash` (on `gh` failure, keeps PR open, warns with `fix:`). Marks task `done` in `auto-state.json`, resets `run_consecutive_failures = 0`, increments `run_tasks_completed`, clears `active_*`, and calls `task_done` to clean up `.verify/` and remove the managed worktree (preserving `<branch>`). | `0` / `1` / `3` |

### 2.5 Hard push blocks (`core/rules.py`, `core/guardrails.py`, `cli.py`, `.githooks/pre-push`)

1. **`PreShell` (`core/rules.py`):**
   - **Priority 1 (`Bypass`, when `policy.autonomy.enabled == True`):** `deny` any `git push` command containing:
     - force flags: `--force`, `-f`, `--force-with-lease`, `--force-if-includes`
     - `+` force refspec prefix (e.g. `+HEAD:main`, `+ai/foo`)
     - explicit target matching `policy.autonomy.base` (e.g. `git push origin main`, `HEAD:main`, `refs/heads/main`)
     - tag pushes: `--tags`, `refs/tags/`
     - remote deletion: `--delete`, `-d`, or `:<ref>` refspec
     - hook bypass: `--no-verify`, `-n`
     Every `deny` emits a concrete `fix:` hint pointing to `ai-guard auto ship` (or human release workflow after `ai-guard unlock`).
   - **Priority 4 (`Human-only`):**
     - Add `ai-guard auto start` and `ai-guard auto resume` as `ask`.
     - Keep `ai-guard unlock`, `ai-guard task start`, `ai-guard task done`, raw `git commit`, and raw `git push` as `ask`.
     - Leave `ai-guard auto next`, `ai-guard auto review`, `ai-guard auto ship`, `ai-guard auto status`, and `ai-guard auto stop` as `neutral` (no `ask` prompt stalls).
2. **`ai-guard check --pre-push [REMOTE_NAME] [REMOTE_URL]` (`cli.py`, `core/guardrails.py`):**
   - Invoked by `template/.githooks/{% if enable_autonomy %}pre-push{% endif %}` (`exec ai-guard check --pre-push "$@"`), reading git pre-push stdin lines (`<local_ref> <local_sha> <remote_ref> <remote_sha>`).
   - If `not policy.autonomy.enabled`: exit `0` immediately (zero impact on non-autonomous repos).
   - If `load_state(repo_root).unlocked`: print notice (`pre-push guardrails bypassed because repository is unlocked for human maintenance/release`) and exit `0`.
   - Otherwise reject (exit `1` with actionable `fix:`):
     - pushes targeting `refs/heads/<policy.autonomy.base>`
     - tag pushes (`refs/tags/*`)
     - remote branch/tag deletions (`local_sha == "0" * 40`)
     - non-fast-forward pushes (`remote_sha != "0" * 40` and `not is_ancestor(repo_root, remote_sha, local_sha)`)
     - when `state.auto` is `True`: pushes to any branch ref not starting with `refs/heads/<policy.autonomy.branch_prefix>`

### 2.6 `PreEdit` and `Stop` rules (`core/spec_gate.py`, `core/rules.py`)

- **`PreEdit` (`core/spec_gate.py`):**
  - During `state.phase == "review"`:
    - When `state.auto == True`: deny **all** edits including `.verify/REVIEW.md` (`autonomous review phase: .verify/REVIEW.md is engine-written; run 'ai-guard auto review' or 'ai-guard task resume'`).
    - When `state.auto == False`: preserve exact existing S3 behavior (`.verify/REVIEW.md` editable for manual `[Reviewer]`).
  - When `policy.autonomy.enabled` and `auto_state.active` and `not state.unlocked`: deny edits to `policy.autonomy.backlog` (`autonomous backlog is locked during an active run; run 'ai-guard auto stop' and 'ai-guard unlock' to edit`).
- **`Stop` (`core/rules.py`):**
  - Check `policy.autonomy.enabled` and `auto-state.json` / `AUTO_STOP`.
  - When `not policy.autonomy.enabled` OR `not auto_state.active` OR `auto_state.stopped` OR `AUTO_STOP` exists: execute **exact existing S4 `Stop` behavior** (zero change for manual sessions).
  - When autonomous session is active and not stopped:
    - Respect `event.loop_guard` (`neutral` with warning so harness never infinite-loops).
    - Check run & task wall-clock/iteration/consecutive-failure budgets; if exhausted, park active task as `stuck`, stop run if run budget hit, and return `neutral` with summary.
    - If inside an active auto task (`state.auto == True`):
      - Increment `iterations` in `auto-state.json` (and re-check `max_task_iterations`).
      - `phase == "execute"` with stale/missing `REPORT.md`: `deny` ("Run `ai-guard verify` until green, then run `ai-guard auto review` (or `ai-guard auto ship` if local review gate is disabled).").
      - `phase == "execute"` with fresh `REPORT.md`: `deny` ("Run `ai-guard auto review` (or `ai-guard auto ship` if local review gate is disabled).").
      - `phase == "review"` with passing `REVIEW.md` (or `"local"` gate disabled): `deny` ("Run `ai-guard auto ship` to commit, push, open PR, and advance to `ai-guard auto next`.").
    - If no active auto task (`state.phase == "idle"` and `auto_state.active`):
      - If unchecked pending items exist in `backlog`: `deny` ("Run `ai-guard auto next` to start the next backlog task, or `ai-guard auto stop` to halt.").
      - If queue is empty/complete: set `auto_state.active = False`, save, and return `neutral`.

### 2.7 Budgets, `stuck` parking, audit trailers & notifications (`core/autonomy.py`)

- Budgets checked before `auto next`, `auto review`, `auto ship`, and on `Stop`:
  - Per-task: `max_task_iterations`, `max_task_minutes`, `max_task_consecutive_failures`.
  - Per-run: `max_run_tasks`, `max_run_minutes`, `max_run_consecutive_failures`.
- Parking a task as `stuck`:
  - Preserves the managed worktree and `<branch_prefix><task_id>` branch (never deletes commits or dirty work).
  - Sets `tasks[spec].status = "stuck"`, records `reason`, increments `run_consecutive_failures`, clears `active_*`, writes `AUTO_STOP` + `stopped = True` if `run_consecutive_failures >= max_run_consecutive_failures` or `max_run_minutes` reached.
  - If `notifications.issue_on_stuck` is `True` and `gh` is available/authenticated, runs `gh issue create` (best-effort; failure to open issue logs a warning with `fix:` and does not discard `stuck` state).
- Commit trailers (appended in exact order on `auto ship`):
  - `AI-Task: <task_id>`
  - `AI-Spec: <spec_rel_path>`
  - `AI-Executor: <executor>`
  - `AI-Reviewer: <reviewer_or_ci-pending>`
  - `AI-Fingerprint: <tree_fingerprint>`

### 2.8 Copier template & docs (`copier.yml`, `template/`, S7.14)

- `copier.yml`: add `enable_autonomy`:
  - `type: bool`
  - `default: false`
  - `help: "Opt-in autonomous auto-PR mode (off by default; requires human 'ai-guard auto start' per session)."`
- `template/.blueprint.json.jinja`:
  - Raise `min_engine` to `'0.1.6'` when `enable_autonomy and engine_series == '0.1'`.
  - Conditionally emit `"autonomy": { "enabled": true, "base": "main", "branch_prefix": "ai/", "backlog": "docs/BACKLOG.md", "merge": "manual", "review_gates": ["local"], "executor": null, "reviewers": {} }` when `enable_autonomy` is `true` (omitted completely when `false`).
- Conditional template files (rendered only when `enable_autonomy` is `true`):
  - `template/.githooks/{% if enable_autonomy %}pre-push{% endif %}` (`exec ai-guard check --pre-push "$@"`, LF, mode `0755`).
  - `template/docs/{% if enable_autonomy %}BACKLOG.md{% endif %}` (starter queue explaining `- [ ] docs/specs/<feature>.md` syntax).
  - `template/docs/prompts/{% if enable_autonomy %}03-autonomous.md{% endif %}` (runbook for hookless harnesses and unattended sessions).
- `template/AGENTS.md`: add a single concise line/pointer to autonomous commands while keeping total line count strictly `< 120` lines.
- `template/README.md.jinja`: conditional autonomous setup section (reviewer CLI config, `docs/BACKLOG.md`, `ai-guard auto start` / `auto stop`, GitHub ruleset/token setup, and optional user-level L3 harness allowlist examples).
- Generated adapter files (`adapters/*.py`): **no changes** (`permissions.allow` is never generated).

## 3. Edge cases

- **Autonomy disabled (`autonomy.enabled: false` or block omitted):** `auto start/next/review/ship/resume` exit `1` with actionable `fix:`; `check --pre-push` exits `0`; `Stop`, `PreEdit`, and `PreShell` behave identically to v0.1.5.
- **Autonomy enabled in config, no active session (`active: false` or `stopped: true`):** manual `task start <spec> [--worktree]`, `task review`, `git commit`, and `git push` (to non-base branches) work normally; `auto next/review/ship` fail closed asking human to run `ai-guard auto start`.
- **Manual Tier 2 spec coexistence:** an `APPROVED` spec in `docs/specs/` that is NOT listed in `docs/BACKLOG.md` is ignored by `auto next` and can still be run manually with `ai-guard task start <spec>`.
- **Unapproved spec in `docs/BACKLOG.md`:** `auto next` marks it `needs_human` with `fix: approve spec (status: APPROVED) and commit` without creating a worktree.
- **Protected-file scope overlap:** `spec.touch` touching `.blueprint.json`, `.github/workflows/*`, `pyproject.toml`, `AGENTS.md`, or any wildcard overlapping protected patterns (e.g. `**` or `.github/**`) is refused by `auto next` as `needs_human` before worktree creation.
- **Backlog syntax errors, duplicate specs, missing deps, or dependency cycles:** `parse_backlog` raises `BacklogError` (exit `3`) naming line numbers and `fix:`.
- **Missing or same-vendor reviewer when `"local" in review_gates`:** `auto start` and `auto review` fail closed with exit `1` + `fix:` (never silently downgrade to self-review or warning).
- **Reviewer CLI missing (`shutil.which` None), timeout, non-zero exit, or malformed `REVIEW.md` stdout:** increments `consecutive_failures`, restores `phase="execute"` via `task_resume` (or parks `stuck` if over budget), exits `1` with exact `fix:`.
- **Agent attempting to write `.verify/REVIEW.md` directly during autonomous review:** blocked by `PreEdit` when `state.auto == true`; manual review (`state.auto == false`) remains allowed.
- **Rebase conflict in `auto ship`:** `git rebase --abort` restores clean worktree, task parked `stuck`, branch preserved, optional issue created, exit `1` with `fix:`.
- **Base branch moved cleanly before `auto ship`:** `git rebase origin/<base>` succeeds -> engine re-runs `verify` (and local `auto review` if enabled) and updates `AI-Fingerprint` trailer before pushing; if post-rebase verification fails, stops without pushing.
- **Kill switch (`auto stop` / `AUTO_STOP`) triggered mid-run:** next `auto` command or `Stop` hook exits cleanly without losing worktree/commits; `auto resume` required from human to continue.
- **Human release / tag push:** human runs `ai-guard unlock` -> `ai-guard check --pre-push` observes `state.unlocked == True` and permits release push with a notice, then human runs `ai-guard lock`.
- **Missing or unauthenticated `gh` CLI:** `auto ship` stops before PR creation (or skips optional notification with warning on `stuck`) and prints exact `fix: run 'gh auth login' ...` while keeping the pushed branch intact.
- **Windows portability & corrupt `auto-state.json`:** uses `shutil.which` without `shell=True`, unlocks protected files before `task_done` worktree removal, handles corrupt `auto-state.json` with `StateError` + `fix: run 'ai-guard auto stop' or remove auto-state.json`.

## 4. File Touch Map

See front-matter `touch`.

## 5. Acceptance criteria

- **Given** a project without `"autonomy"` or with `autonomy.enabled: false` (or `autonomy.enabled: true` without an active `auto start` session), **when** `Stop`, `PreEdit`, `PreShell`, `check --pre-push`, or manual `task start`/`review`/`done` run, **then** behavior matches v0.1.5 identically and `auto next`/`review`/`ship` exit `1` with `fix:`.
- **Given** `policy.py` and `backlog.py`, **when** valid `"autonomy"` config and `docs/BACKLOG.md` (with `depends:` ordering) are loaded, **then** dataclasses parse cleanly and invalid fields, duplicates, unknown deps, or cycles raise `PolicyError`/`BacklogError` (exit `3`) with `fix:`.
- **Given** an active session (`auto start`), **when** `auto next` runs, **then** `APPROVED` non-protected specs start in isolated `<branch_prefix><task_id>` worktrees (`state.auto=True`), protected-scope or `DRAFT` specs become `needs_human`, and completed queues set `active=False`.
- **Given** `auto review` with a mocked cross-vendor reviewer CLI, **when** verdict passes with matching `diff_sha256`, **then** the engine writes `.verify/REVIEW.md`, **when** it fails or matches executor vendor, **then** it blocks (`task_resume` or `stuck` over budget), and `PreEdit` denies agent edits to `.verify/REVIEW.md` while `state.auto=True`.
- **Given** `auto ship` with a mocked `gh`, **when** `verify` and review pass, **then** commits include all 5 `AI-*` trailers, `origin/<base>` moves trigger rebase + re-verify, rebase conflicts park `stuck` cleanly, pushes target `<branch_prefix><task_id>` only, PRs/auto-merge/comments run per config, and worktrees clean up.
- **Given** `autonomy.enabled: true`, **when** an agent runs `--force`, base-branch, tag, delete, or `--no-verify` `git push`, **then** `PreShell` denies and `ai-guard check --pre-push` blocks (unless `state.unlocked == True`), while `ai-guard auto start`/`resume` trigger `ask`.
- **Given** Copier generation with `enable_autonomy=false` (default) vs `true`, **then** default omits all autonomous config/files (`>=0.1,<0.2`), while `true` renders `"autonomy"`, `>=0.1.6,<0.2`, `pre-push`, `BACKLOG.md`, and `03-autonomous.md`, keeping `template/AGENTS.md < 120` lines and generated adapter files unchanged.

## 6. Atomic TDD steps

1. **S7.8:** Extend `policy.py` (`AutonomyConfig` + validation, bump `__version__` to `0.1.6.dev0`), `state.py` (`TaskState.auto` + `AutoState` + `AUTO_STOP`), `core/backlog.py`, and `auto status|stop|resume` + unit tests (`test_policy.py`, `test_backlog.py`, `test_autonomy.py`, `test_cli.py`).
2. **S7.9:** Implement `auto start`, `auto next` (protected-scope overlap -> `needs-human`, sibling worktree `auto=True`), `Stop`-loop guidance, budget/`stuck` parking, `PreEdit` (`REVIEW.md` in auto review + `BACKLOG.md`), and `PreShell` `auto start|resume` (`ask`) + unit tests (`test_rules.py`, `test_autonomy.py`).
3. **S7.10:** Implement `auto review` (cross-vendor enforcement, `shutil.which` subprocess runner, timeout, engine-written `.verify/REVIEW.md`, `consecutive_failures` + `task_resume`/`stuck`) + unit tests with fake reviewer CLI (`test_autonomy.py`).
4. **S7.11:** Implement `auto ship` (trailers, `fetch` + `rebase` + re-verify, `gh` PR/merge/notifications, `task_done` cleanup) and hard push blocks (`PreShell` + `check --pre-push` + `gitutil` helpers) + unit tests with fake `gh` (`test_autonomy.py`, `test_rules.py`, `test_cli.py`).
5. **S7.14 (after S7.12/S7.13):** Update `copier.yml`, `template/` (`enable_autonomy`, `.blueprint.json.jinja`, `pre-push`, `BACKLOG.md`, `03-autonomous.md`, `AGENTS.md`, `README.md.jinja`), and sync `docs/` specs & `ARCHITECTURE.md`.
