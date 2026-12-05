---
status: APPROVED
tier: 2
touch:
  - engine/src/ai_guard/core/gitutil.py
  - engine/src/ai_guard/core/state.py
  - engine/src/ai_guard/core/task.py
  - engine/src/ai_guard/cli.py
  - +engine/tests/test_worktree.py
  - engine/tests/test_task.py
  - engine/tests/test_cli.py
  - template/AGENTS.md
  - docs/specs/task-workflow.md
  - docs/specs/engine-cli.md
  - docs/ARCHITECTURE.md
---

# Spec: Isolated Executor worktree (`task start --worktree`)

## 1. Scope / Out of scope

**In scope:**

- `ai-guard task start SPEC | --micro [--executor VENDOR/MODEL] [--worktree]` (`cli.py`, `task.py`).
- `ai-guard task done [--abort] [--worktree TARGET]` (`cli.py`, `task.py`).
- Git worktree subprocess helpers in `engine/src/ai_guard/core/gitutil.py` (`WorktreeInfo`, `get_git_common_dir`, `is_linked_worktree`, `list_worktrees`, `get_main_repo_root`, `branch_exists`, `add_worktree`, `remove_worktree`, `delete_branch`).
- Backward-compatible optional fields on `TaskState` in `engine/src/ai_guard/core/state.py` (`worktree: bool = False`, `worktree_branch: str | None = None`, keeping `STATE_SCHEMA_VERSION = 1`).
- Per-worktree `state.json` isolation and OS read-only lock inside the created worktree without mutating the main checkout's `state.json` or lock state.
- Deterministic sibling worktree path `<parent>/<repo>-worktrees/<task_id>`, branch `task/<task_id>`, and `-2`, `-3`, ... collision suffixing when a branch or worktree directory already exists.
- Safe `task done [--abort]` cleanup: unlock protected files before `git worktree remove` (Windows read-only safety), preserve committed branch on `done`, remove worktree + empty branch on `--abort` only when clean and `HEAD == base` (never force-delete dirty work or commits), graceful fallback warning + actionable `fix:` on OS/CWD directory lock, and never removing manually-created git worktrees (`state.worktree == False`).
- `task status` reporting managed worktree status and branch when active.
- Actionable `fix:` guidance on every blocking error and fallback warning.
- Concise `template/AGENTS.md` update (strictly `< 120` lines), doc sync (`task-workflow.md`, `engine-cli.md`, `ARCHITECTURE.md`), and cross-platform Tier 1 & Tier 2 E2E unit tests (`test_worktree.py`, `test_task.py`, `test_cli.py`).

**Out of scope:**

- Auto-installing dependencies inside worktrees (`uv sync`, `npm install`, copying `.venv/` or `node_modules/`).
- Merging, rebasing, pushing, or creating PRs for `task/<task_id>` branches (remains human-only).
- Nested worktrees (running `task start --worktree` from inside a linked worktree).
- Force-deleting dirty worktrees or unmerged branches (`git worktree remove --force`, `git branch -D`).
- Managing or deleting git worktrees not created by `ai-guard task start --worktree`.
- Changing `.blueprint.json` `schema_version` (remains `1`) or `state.json` `schema` (remains `1`), or modifying `rules.py` (`PreShell` already gates `ai-guard task start` and `ai-guard task done` as human-only `ask`).

## 2. Data contracts

### 2.1 Git worktree helpers (`engine/src/ai_guard/core/gitutil.py`)

- Frozen `WorktreeInfo` dataclass (`slots=True`):
  - `path: Path`
  - `head: str | None`
  - `branch: str | None`
  - `bare: bool = False`
- `get_git_common_dir(repo_root: Path) -> Path`: runs `git rev-parse --git-common-dir`, resolving relative paths against `repo_root`.
- `is_linked_worktree(repo_root: Path) -> bool`: returns `get_git_dir(repo_root) != get_git_common_dir(repo_root)`.
- `list_worktrees(repo_root: Path) -> tuple[WorktreeInfo, ...]`: runs `git worktree list --porcelain` (with `-c core.quotePath=false`), parses `worktree`, `HEAD`, `branch` (stripping `refs/heads/`), `bare`, and `detached`; resolves each `path`. Main worktree is always entry `0` per `git-worktree(1)`.
- `get_main_repo_root(repo_root: Path) -> Path`: returns `list_worktrees(repo_root)[0].path`.
- `branch_exists(repo_root: Path, branch: str) -> bool`: delegates to `ref_exists(repo_root, f"refs/heads/{branch}")`.
- `add_worktree(repo_root: Path, worktree_path: Path, branch: str, base_sha: str) -> Path`: ensures `worktree_path.parent` exists, runs `git worktree add -b <branch> <worktree_path> <base_sha>` with `cwd=repo_root`, and returns `worktree_path.resolve()`.
- `remove_worktree(main_repo_root: Path, worktree_path: Path) -> None`: runs `git worktree remove <worktree_path>` (never `--force`) with `cwd=main_repo_root`.
- `delete_branch(repo_root: Path, branch: str) -> None`: runs `git branch -d <branch>` (safe lowercase `-d`, never `-D`) with `cwd=repo_root`.

### 2.2 Backward-compatible `state.json` fields (`engine/src/ai_guard/core/state.py`)

- `STATE_SCHEMA_VERSION` remains `1`.
- Add optional fields to `TaskState`:
  - `worktree: bool = False` (`True` only when created by `ai-guard task start --worktree`).
  - `worktree_branch: str | None = None` (branch name created by `--worktree`, e.g. `"task/20261205-1500-login"`).
- `_parse_state`:
  - `worktree` defaults to `False` when absent and must be strict `bool` (raises `StateError` otherwise).
  - `worktree_branch` is added to `_OPTIONAL_STR_FIELDS` (`str | None`).
- `reset_state`: resets to `TaskState(unlocked=unlocked)` (`worktree=False`, `worktree_branch=None`).
- Existing `state.json` files without `worktree` or `worktree_branch` parse cleanly with default values.

### 2.3 Worktree layout, branch naming & collision resolution

- Worktree parent container: `<main_repo_root.parent>/<main_repo_root.name>-worktrees/`.
- Base `task_id`: `generate_task_id(slug, now=dt)` (`<YYYYMMDD>-<HHMM>-<slug>`, where `slug` is `Path(spec_rel).stem` for Tier 2 or `"micro"` for Tier 1).
- Collision resolution: start with `candidate_id = base_id`, `branch = f"task/{candidate_id}"`, `wt_path = container / candidate_id`. While `branch_exists(repo_root, branch)` or `wt_path.exists()`, increment counter `n = 2, 3, ...` with `candidate_id = f"{base_id}-{n}"`.
- No `.gitignore` change is required because worktrees live outside the main repository tree.
- Git config (`core.hooksPath = .githooks`) is shared via `<common-dir>/config` and inherited automatically by the linked worktree; `.githooks/pre-commit`, `.blueprint.json`, and generated adapter files are tracked and checked out into the worktree.

### 2.4 `ai-guard task start ... --worktree` (`cli.py`, `task.py`)

- CLI: `ai-guard task start SPEC | --micro [--executor VENDOR/MODEL] [--worktree]` (`--worktree` uses `action="store_true"` so flag ordering never consumes positional `SPEC`).
- Preconditions (failures exit `1`, except invalid spec front-matter -> `SpecError` exit `3`, missing/incompatible `.blueprint.json` -> exit `3`, bad CLI usage -> exit `2`):
  1. Exactly one of `SPEC` or `--micro`.
  2. Valid `HEAD` commit exists (`initial commit required`).
  3. Invoking repo is the main checkout (`not is_linked_worktree(repo_root)`); otherwise fail with actionable `fix:` naming the main checkout root (`get_main_repo_root(repo_root)`).
  4. Main checkout has no uncommitted changes vs `HEAD` ignoring `.verify/**` (`list_dirty_paths_vs_head(repo_root, ignore_verify=True)` empty); otherwise fail with `commit or stash first` + `fix:` so `HEAD` contains the exact committed spec and tree.
  5. Main checkout `phase` is **not** required to be `idle` (multiple worktree tasks may run in parallel; main checkout `state.json` and OS lock remain untouched).
  6. Tier 2: spec front-matter valid (`tier: 2`, non-empty `touch`) and `status: APPROVED` (`DRAFT` fails exit `1` with `fix:`).
- Effects:
  1. Resolve collision-free `task_id`, `branch`, and `wt_path`.
  2. Call `wt_root = add_worktree(repo_root, wt_path, branch, head_sha)`.
  3. Run `lock_repo(wt_root, policy)` inside `wt_root` only.
  4. Save `TaskState(..., phase="execute", base=head_sha, unlocked=lock_res.state.unlocked, worktree=True, worktree_branch=branch)` in `wt_root`'s `<worktree-git-dir>/ai-guard/state.json`.
  5. Rollback guard: if locking or saving state raises after `add_worktree`, perform best-effort unlock, `remove_worktree`, and `delete_branch` before re-raising.
- Output:
  - Print `Started task <task_id> in worktree (tier <tier>, base <sha12>, branch <branch>)`, `worktree: <wt_root>`, `next: cd "<wt_root>"`.
  - If `"typescript"` is in `policy.stacks` and `(wt_root / "node_modules")` is absent, append `note: run 'npm install' inside the worktree before 'ai-guard verify'`.

### 2.5 `ai-guard task done [--abort] [--worktree TARGET]` (`cli.py`, `task.py`)

- CLI: `ai-guard task done [--abort] [--worktree TARGET]`.
- Target resolution when `--worktree TARGET` is supplied:
  - Search linked worktrees from `list_worktrees(repo_root)[1:]` matching by:
    - `(a)` resolved path (`TARGET` relative to `cwd` or absolute),
    - `(b)` `<main_root.parent>/<main_root.name>-worktrees/<TARGET>`,
    - `(c)` `load_state(wt.path).task_id == TARGET` (ignoring corrupt states during scan), or
    - `(d)` `wt.branch in (TARGET, f"task/{TARGET}")`.
  - Not found -> exit `1` naming `TARGET` with `fix: run 'git worktree list' to see active worktrees`.
  - Ambiguous match -> exit `1` listing matching paths with `fix:` to pass an explicit path.
  - Target worktree's readable state has `worktree == False` -> exit `1` refusing to manage a non-managed worktree with `fix: run 'ai-guard task done' inside that worktree instead`.
- Normal completion (`abort=False`) on `target_root`:
  - Validate `state.phase != "idle"`, `HEAD != state.base`, and clean working tree vs `HEAD` ignoring `.verify/**`.
  - Clear `.verify/*` (and remove empty `.verify/` directory when removing a managed worktree).
  - If `not state.worktree` (regular checkout or manually-created worktree): preserve exact S3 behavior (keep lock, save `TaskState(unlocked=state.unlocked)`, never remove worktree).
  - If `state.worktree` and `is_linked_worktree(target_root)`:
    1. Run `unlock_repo(target_root, policy)` so Windows `git worktree remove` does not fail on read-only protected files.
    2. Save `TaskState(unlocked=True)` to `target_root`'s `state.json`.
    3. Call `remove_worktree(main_root, target_root)` (never deletes `state.worktree_branch`; commits stay on `task/<task_id>` for merge/PR). Best-effort `rmdir()` on empty `<repo>-worktrees` parent.
    4. On success: report `Completed task <task_id>; removed worktree <target_root> (branch <branch> kept for merge/PR)`. If `cwd` is inside `target_root` (POSIX), emit warning `warning: current shell directory was removed; fix: run 'cd "<main_root>"'`.
    5. On `GitError` (e.g. Windows shell CWD handle locking the worktree directory): task completion still succeeds (`passed=True`, state is `idle`, protected files already unlocked) and emits warning with exact `fix: run 'cd "<main_root>" && git worktree remove "<target_root>"'` (or close processes using that directory).
- Abort (`abort=True`) on `target_root`:
  - Read `prev_state` tolerating `StateError` (corrupt `state.json` -> `prev_state = None`).
  - Reset `state.json` via `reset_state(target_root, preserve_unlocked=True)`.
  - If `prev_state is None` or `not prev_state.worktree` or `not is_linked_worktree(target_root)`: preserve exact S3 behavior (never remove worktree or branch).
  - If `prev_state.worktree` and `is_linked_worktree(target_root)`:
    - Check `dirty = list_dirty_paths_vs_head(target_root, ignore_verify=True)` and `has_commits = bool(head_sha and prev_state.base and head_sha != prev_state.base)`.
    - If `dirty` or `has_commits`: **keep worktree and branch intact** (never revert or force-delete work); return `passed=True` with warning naming the reason (`uncommitted changes` / `commits since base`) and explicit manual cleanup `fix:` commands (`ai-guard unlock`, `git worktree remove --force`, `git branch -D`).
    - If clean and `HEAD == base`: clear `.verify/`, unlock protected files, save `TaskState(unlocked=True)`, attempt `remove_worktree(main_root, target_root)`; on success also run safe `delete_branch(main_root, prev_state.worktree_branch)` (`git branch -d`, warning with `fix:` if git refuses) and best-effort `rmdir()` empty container; on `GitError` (e.g. Windows CWD lock), return `passed=True` with actionable `fix: run 'cd "<main_root>" && git worktree remove "<target_root>" && git branch -d <branch>'`.

### 2.6 `task status`, `template/AGENTS.md` & doc sync

- `task status`: when `state.phase != "idle"` and `state.worktree`, append `worktree: managed` and `branch: <state.worktree_branch>`.
- `template/AGENTS.md`: update `## Phase commands` table for `ai-guard task start <spec> | --micro [--worktree]` and `ai-guard task done [--abort] [--worktree <id|path>]`, keeping `template/AGENTS.md` strictly `< 120` lines.
- Sync docs in S6.17: `docs/specs/task-workflow.md`, `docs/specs/engine-cli.md`, `docs/ARCHITECTURE.md`.

## 3. Edge cases

- Windows read-only protected files inside worktree before `git worktree remove`: unlocked before calling `remove_worktree` so git does not hit `PermissionError` / unlink failure.
- Windows CWD handle lock when running `task done` from inside the worktree: task still completes (`phase=idle`, unlocked) and emits warning + `fix: run 'cd "<main_root>" && git worktree remove "<target_root>"'`; running `ai-guard task done --worktree <id|path>` from main repo avoids CWD lock completely.
- POSIX shell inside deleted worktree directory: emits `warning: current shell directory was removed; fix: run 'cd "<main_root>"'`.
- Manually-created git worktree running plain `task start` / `task done`: `state.worktree` is `False`, so `task done [--abort]` never deletes the worktree or branch.
- Corrupt `state.json` inside a managed worktree during `task done --abort`: treated as unknown provenance -> resets state only, never removes worktree or branch.
- Running `task start --worktree` from inside a linked worktree: rejected with exit `1` + `fix:` naming the main checkout root.
- Flag ordering (`task start --worktree SPEC` vs `task start SPEC --worktree`): boolean `--worktree` (`store_true`) never consumes positional `SPEC`.
- Parallel tasks across worktrees: main checkout and worktrees A/B each have isolated `<git-dir>/ai-guard/state.json` and independent OS locks; same-minute starts suffix `-2`, `-3`, ...
- Uncommitted approved spec in main checkout: blocked by clean-tree check before worktree creation so `HEAD` always matches the validated spec.
- `task done --abort` with dirty files or commits: worktree and branch preserved with explicit manual `fix:` commands; clean no-commit abort removes both worktree and empty branch.
- Spaces or Unicode in repo or worktree paths: handled via `core.quotePath=false` and quoted paths in `fix:` hints.
- Missing `node_modules/` or `.venv/` in newly created worktree: `task start --worktree` does not invoke package managers; prints a note for TS projects and `verify`/`doctor` report actionable `fix:`.
- `ai-guard hook` inside a linked worktree: `_fast_find_repo_root` recognizes `.git` file and `get_git_dir` resolves per-worktree `state.json` with zero extra subprocesses.

## 4. File Touch Map

See front-matter `touch`.

## 5. Acceptance criteria

- **Given** a clean main repo with an `APPROVED` Tier 2 spec committed at `HEAD`, **when** `ai-guard task start <spec> --worktree` runs, **then** a sibling worktree at `<parent>/<repo>-worktrees/<task_id>` and branch `task/<task_id>` are created, protected files inside the worktree are locked, the worktree's `state.json` has `phase="execute"`, `tier=2`, `worktree=true`, `worktree_branch="task/<task_id>"`, the main checkout remains untouched, and the full `verify` -> `task review` -> `check --staged` -> `git commit` -> `task done` flow passes and removes the worktree while keeping `task/<task_id>`.
- **Given** a clean main repo, **when** `ai-guard task start --micro --worktree` runs, **then** Tier 1 micro flow works inside the worktree (budget enforcement, commit, `task done` cleanup).
- **Given** two parallel `task start --worktree` invocations (including within the same minute or while main checkout has an active task), **then** collision suffixing (`-2`, `-3`, ...) produces distinct worktrees/branches and isolated `state.json` files without interfering with main checkout or each other.
- **Given** a dirty main repo or invoking `task start --worktree` from inside a linked worktree, **then** exit `1` with actionable `fix:` guidance.
- **Given** a managed worktree with clean working tree and `HEAD == base`, **when** `ai-guard task done --abort` runs, **then** the worktree is removed and the empty branch `task/<task_id>` is deleted; **given** dirty files or commits since `base`, **then** `task done --abort` resets state only, preserves both worktree and branch, and prints explicit manual `fix:` commands.
- **Given** a manually created git worktree (`git worktree add`), **when** plain `task start` / `task done [--abort]` runs inside it, **then** the worktree and branch are never removed; **when** `task done --worktree <manual>` targets it, **then** exit `1` refusing with actionable `fix:`.
- **Given** locked read-only protected files on Windows, **when** `task done` runs on a managed worktree, **then** protected files are unlocked before removal; **when** `remove_worktree` raises `GitError` (simulating Windows CWD lock), **then** `task done` still transitions to `idle` (unlocked) and prints `fix: run 'cd "<main>" && git worktree remove "<wt>"'`; **when** `task done --worktree <task_id|path>` runs from main repo, **then** worktree removal succeeds cleanly.
- **Given** `template/AGENTS.md` updated with `--worktree` command hints, **then** line count remains strictly `< 120` lines and full `unittest` passes on Windows and Linux.

## 6. Atomic TDD steps

1. Extend `engine/src/ai_guard/core/gitutil.py` with `WorktreeInfo`, `get_git_common_dir`, `is_linked_worktree`, `list_worktrees`, `get_main_repo_root`, `branch_exists`, `add_worktree`, `remove_worktree`, and `delete_branch`.
2. Extend `engine/src/ai_guard/core/state.py` (`TaskState.worktree`, `TaskState.worktree_branch`, `_parse_state`, `reset_state`) keeping `STATE_SCHEMA_VERSION = 1` backward compatible.
3. Implement `--worktree` creation, collision suffixing, rollback guard, `task status` reporting, and safe `task done [--abort] [--worktree TARGET]` cleanup in `engine/src/ai_guard/core/task.py` and `engine/src/ai_guard/cli.py`.
4. Add unit and Tier 1 / Tier 2 E2E tests in `engine/tests/test_worktree.py`, `engine/tests/test_task.py`, and `engine/tests/test_cli.py` (including parallel worktrees, abort dirty/clean cases, manual worktree protection, and Windows CWD-lock simulation).
5. Update `template/AGENTS.md` (`< 120` lines) and sync `docs/specs/task-workflow.md`, `docs/specs/engine-cli.md`, and `docs/ARCHITECTURE.md`.
6. Run `$env:PYTHONPATH="engine/src"; python -m unittest discover -s engine/tests -t engine` and confirm all tests pass.
