---
status: APPROVED
tier: 2
touch:
  - +engine/src/ai_guard/core/events.py
  - +engine/src/ai_guard/core/rules.py
  - +engine/src/ai_guard/adapters/__init__.py
  - +engine/src/ai_guard/adapters/base.py
  - +engine/src/ai_guard/adapters/generic.py
  - +engine/src/ai_guard/adapters/claude.py
  - +engine/src/ai_guard/adapters/antigravity.py
  - +engine/src/ai_guard/doctor.py
  - engine/src/ai_guard/cli.py
  - engine/src/ai_guard/core/policy.py
  - engine/src/ai_guard/core/guardrails.py
  - engine/src/ai_guard/core/lock.py
  - engine/src/ai_guard/core/verify.py
  - engine/src/ai_guard/core/ci.py
  - copier.yml
  - +engine/tests/test_rules.py
  - +engine/tests/test_adapters.py
  - +engine/tests/test_doctor.py
  - +engine/tests/fixtures/claude/*.json
  - +engine/tests/fixtures/antigravity/*.json
---

# Spec: Harness adapters, hook entry, generated files, doctor

## 1. Scope / Out of scope

**In scope:** Canonical event model; rules (`PreEdit`, `PreShell`, `PostEdit`, `Stop`); `ai-guard hook`; the adapter contract; adapters `generic`, `claude`, `antigravity`; `adapters sync [--check]` and drift detection; `doctor`; payload recording for fixtures.

**Out of scope:** `gemini_cli`, `codex`, `cursor` adapters (S6, separate specs); user-level harness permission settings (L3, documented only).

> [!NOTE]
> Claude Code and Antigravity payload fixtures were captured live in S4.0, and open items 1–3 in [ARCHITECTURE.md §14](../ARCHITECTURE.md#14-known-limitations-and-open-items) are resolved. Output blocking behavior is verified live in S4.8.

## 2. Data contracts

### 2.1 Canonical types (`core/events.py`)

```python
@dataclass(frozen=True)
class Event:
    kind: Literal["PreEdit", "PostEdit", "PreShell", "Stop"]
    repo_root: str
    paths: tuple[str, ...] = ()   # PreEdit / PostEdit: repo-relative, "/"-separated
    command: str | None = None    # PreShell
    loop_guard: bool = False      # Stop: the harness already continued once this turn

@dataclass(frozen=True)
class Decision:
    action: Literal["neutral", "allow", "deny", "ask"]
    reason: str = ""
```

- `neutral` = no opinion; the harness default permission flow applies. Rules never return `allow`, so hooks never auto-approve.
- For `Stop`: `deny` = keep the agent working.
- For `PostEdit`: `deny` = report the findings to the agent.

### 2.2 Rules (`core/rules.py`)

**PreEdit:** task-workflow §2.9.

**PreShell:** the command is whitespace-normalized; Windows command names are matched case-insensitively. The first matching class wins.

| Class | Patterns (heuristic) | Decision |
| :--- | :--- | :--- |
| Bypass | `git ... commit ... --no-verify` or ` -n` flag; any `core.hooksPath` change (`git config`, `git -c`); when `autonomy.enabled`: unsafe `git push` (`--force`/`-f`/`--force-with-lease`/`+refspec`/`base` branch/`--tags`/`--delete`/`--no-verify`) (see [autonomy.md](autonomy.md)) | `deny` |
| Tamper | Command mentions a protected path, `.verify/`, or `.git/ai-guard` **and** contains a mutating token: `chmod`, `attrib`, `icacls`, `IsReadOnly`, `Set-ItemProperty`, `rm`, `del`, `Remove-Item`, `mv`, `Move-Item`, `cp`, `Copy-Item`, `>`, `>>`, `tee`, `sed -i`, `Set-Content`, `Out-File`, `Add-Content` | `deny` |
| Project | Any regex in `.blueprint.json` `deny_extra` | `deny` |
| Human-only | `ai-guard unlock`, `ai-guard task start`, `ai-guard task done`, `ai-guard auto start`, `ai-guard auto resume`, `git commit`, `git push` | `ask` |
| Other | — | `neutral` |

**PostEdit:** run the guardrail scan for the edited paths (diff versus `HEAD`, or the whole file if untracked). Findings → `deny` with the finding lines as the reason. No findings → `neutral`.

**Stop:**

- Active non-stopped autonomous session (`autonomy.enabled` and `auto-state.json` `active` and not `stopped`/`AUTO_STOP`) → drive `auto next` → `verify` → `auto review` → `auto ship` until queue complete, budget exhausted, or `loop_guard` true; see [autonomy.md](autonomy.md).
- Otherwise (manual sessions):
  - Phase ≠ execute → `neutral`.
  - `REPORT.md` exists and its fingerprint = current → `neutral`.
  - Else, `loop_guard` true → `neutral`, plus a warning on stderr.
  - Else → `deny` with `Run ai-guard verify until green before finishing. Stop and report if blocked by ambiguity.`

**Failure policy:** an exception in `PreEdit` / `PreShell` → `deny` with `ai-guard internal error: <message> (run 'ai-guard doctor' to check the installation)`. An exception in `PostEdit` / `Stop` → `neutral`, plus a warning. The floor catches anything missed.

**Actionable reasons:** every `deny` and `ask` `Decision.reason` must state how to fix or proceed, not merely forbid the action (`PreEdit` reuses `spec_gate.pre_edit_decision`; `PreShell` Bypass/Tamper/Project state the allowed path such as running `git commit` normally, asking a human to run `ai-guard unlock`, or modifying `.blueprint.json` after unlock; `PostEdit` includes formatted findings with `fix:` hints; `Stop` instructs running `ai-guard verify`).

### 2.3 Hook entry

`ai-guard hook HARNESS EVENT`:

1. Read stdin explicitly as UTF-8 (`sys.stdin.buffer.read().decode("utf-8")`) so Windows console codepages (for example `cp1252`) do not mangle non-ASCII payloads, then parse JSON. If `AI_GUARD_HOOK_RECORD=<dir>` is set, write the raw payload to `<dir>/<harness>-<event>-<timestamp>.json`.
2. `adapter.parse(event, payload)` → `Event` or `None`. `None` = not relevant → neutral output.
3. Compatibility gate (engine-cli §2.5), then `rules` → `Decision`.
4. `adapter.render(kind, decision)` → stdout. Exit 0.

Latency target for `PreEdit` / `PreShell`: under 300 ms. No stack checks run in hooks.

### 2.4 Adapter contract (`adapters/base.py`)

```python
class Adapter(Protocol):
    name: str
    def parse(self, event: str, payload: dict) -> Event | None: ...
    def render(self, kind: str, decision: Decision) -> str: ...      # stdout text ("" = no output)
    def files(self, policy: Policy) -> dict[str, str]: ...           # generated path -> content
    def owned_paths(self) -> tuple[str, ...]: ...                    # every path this adapter may generate
```

Generated content is deterministic: no timestamps and no engine version. Markdown files start with `<!-- generated by ai-guard adapters sync; do not edit -->`. JSON files carry no marker (JSON has no comments, and unknown keys can fail harness schema validation); the engine knows they are generated through `owned_paths()`.

### 2.5 `generic` adapter

`files()` → `{}`. `parse()` → `None`. It exists so a project can run the floor only.

### 2.6 Claude Code adapter

Generated files:

- `CLAUDE.md`: marker + `@AGENTS.md`.
- `.claude/skills/{ai-kickoff,ai-interview,ai-review}/SKILL.md`: front-matter `name`, `description`; the body says to read and follow `docs/prompts/0N-*.md`.
- `.claude/settings.json`:

```json
{
  "hooks": {
    "PreToolUse": [
      {"matcher": "Edit|MultiEdit|Write|NotebookEdit", "hooks": [{"type": "command", "command": "ai-guard hook claude pre-edit"}]},
      {"matcher": "Bash", "hooks": [{"type": "command", "command": "ai-guard hook claude pre-shell"}]}
    ],
    "PostToolUse": [
      {"matcher": "Edit|MultiEdit|Write|NotebookEdit", "hooks": [{"type": "command", "command": "ai-guard hook claude post-edit"}]}
    ],
    "Stop": [
      {"hooks": [{"type": "command", "command": "ai-guard hook claude stop"}]}
    ]
  }
}
```

Parse: `hook_event_name`; `tool_name`; `tool_input.file_path` or `tool_input.notebook_path` (`PreEdit`, `PostEdit`); `tool_input.command` (`PreShell`); `cwd`; `stop_hook_active` → `loop_guard`. On `Stop`, non-empty `background_tasks` returns `None` (neutral).

Render (exit 0):

| Kind | Decision | stdout |
| :--- | :--- | :--- |
| PreEdit / PreShell | deny / ask | `{"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny"\|"ask", "permissionDecisionReason": reason}}` |
| PostEdit | deny | `{"decision": "block", "reason": reason}` |
| Stop | deny | `{"decision": "block", "reason": reason}` |
| Any | neutral | empty |

Limitation: user-level settings (`.claude/settings.local.json`, `disableAllHooks`) can disable hooks. `doctor` cannot see this; the floor still applies.

### 2.7 Antigravity adapter

Antigravity loads `AGENTS.md` natively, so no rule bridge is generated (this replaces v2 `.agents/rules/guardrails.md`). Skills replace legacy workflows.

Generated files:

- `.agents/skills/{ai-kickoff,ai-interview,ai-review}/SKILL.md`: same content as the Claude skills.
- `.agents/hooks.json`:

```json
{
  "ai-guard": {
    "PreToolUse": [
      {"matcher": "write_file|edit_file|run_command", "hooks": [{"type": "command", "command": "ai-guard hook antigravity pre-tool", "timeout": 10}]}
    ],
    "PostToolUse": [
      {"matcher": "write_file|edit_file", "hooks": [{"type": "command", "command": "ai-guard hook antigravity post-tool", "timeout": 10}]}
    ],
    "Stop": [
      {"type": "command", "command": "ai-guard hook antigravity stop", "timeout": 30}
    ]
  }
}
```

- Confirmed tool mapping from live captures: `write_file` → `PreEdit`/`PostEdit` (`toolCall.args.Path`), `edit_file` → `PreEdit`/`PostEdit` (`toolCall.args.Path`), `run_command` → `PreShell` (`toolCall.args.CommandLine`); unknown tools → `None`.
- The hook process runs with its working directory set to `.agents/`. Use the payload `cwd` (fallback `workspacePaths[0]`) for the repo root.

Parse: `hookEventName`; `toolCall.name` and `toolCall.args` per the mapping above; `Stop` `continuationActive` → `loop_guard`. On `Stop`, return `None` (neutral) if `fullyIdle` is `false` or if `terminationReason` is present and not `"NO_TOOL_CALL"` (for example `USER_CANCELED` or `ERROR`).

Render:

| Kind | Decision | stdout |
| :--- | :--- | :--- |
| PreEdit / PreShell | deny | `{"decision": "deny", "reason": reason}` |
| PreEdit / PreShell | ask | `{"decision": "force_ask", "reason": reason}` |
| PreEdit / PreShell | neutral | empty (`""`) — returning `{}` causes Antigravity to fail-closed and deny the tool call |
| PostEdit | any | `{}` (Antigravity `PostToolUse` cannot return feedback; findings surface at Stop and verify) |
| Stop | deny | `{"decision": "continue", "reason": reason}` |
| Stop | neutral | `{}` |

L3: the user-level terminal permission policy stays recommended (auto-allow read-only and verify commands; always ask for mutating ones). Documented in the template README only.

### 2.8 `adapters sync [--check]`

- `sync`: for each harness in `policy.harnesses`, write `files()`. Delete existing files in `owned_paths()` of known adapters that are not enabled. If a target is read-only → exit 1 with actionable fix (`<path> is read-only; run 'ai-guard unlock', then 'ai-guard adapters sync', then 'ai-guard lock'`).
- `--check`: compare content (newline-normalized). Missing, different, or stale files → list them and exit 1 with `fix: run 'ai-guard unlock && ai-guard adapters sync && ai-guard lock' (or revert manual edits to generated files)`.
- All `owned_paths()` of enabled adapters join the protected set.

### 2.9 `doctor [--ci]`

Prints `[ok|warn|fail] <check>: <detail>`. Every `[fail]` and `[warn]` item must include an explicit `fix:` line or hint telling the user/agent the exact command or configuration change to resolve it. Exit 1 if any `fail`.

| Check | Local | `--ci` |
| :--- | :--- | :--- |
| Engine version within range; `schema_version` supported | Yes | Yes |
| git and uv on PATH | Yes | Yes |
| `core.hooksPath` = `.githooks` | Yes | No |
| Protected files read-only as expected | Yes | No |
| Filesystem honors permissions (WSL `metadata`, root) | Yes | No |
| Adapter drift | Yes | Yes |
| Per harness: generated hook config present → active layers | Yes | No |
| Antigravity: reminder to check the terminal policy manually | Yes (warn) | No |
| Task state readable; `HEAD` descends from `base` | Yes | No |
| Autonomy (`autonomy-*`, when `autonomy.enabled`): reviewer config, `gh` auth, `base` ruleset/protection, remote `autonomy-paused` issue; see [autonomy-ci.md](autonomy-ci.md) | Yes | No |

## 3. Edge cases

- The payload has no `cwd` → use the process working directory; if that is not inside a repo → neutral and a warning.
- A path outside the repo root in `PreEdit` → neutral (not our concern).
- An absolute Windows path in the payload → made repo-relative with `/` separators; relativization against `repo_root` must normalize Windows drive-letter casing (`d:\...` from Antigravity vs `D:\...` from Claude Code or `Path.resolve()`).
- `MultiEdit` and similar multi-file payloads → every path is checked; any denied path denies the call.
- The `PreShell` regex misses an obfuscated command → caught by the floor (pre-commit protected check, CI).
- `Stop` loop: `loop_guard` true → allow, to avoid an infinite loop.
- Antigravity `Stop` with `fullyIdle: false` or `terminationReason != "NO_TOOL_CALL"` → neutral (does not interrupt background tasks or user cancellation).

## 4. File Touch Map

See front-matter `touch`.

## 5. Acceptance criteria

- **Given** fixture `claude/pre-edit-pyproject.json`, **then** the stdout JSON has `permissionDecision: deny`.
- **Given** fixture `antigravity/pre-tool-no-verify.json` (`git commit --no-verify -m x`), **then** stdout is `{"decision": "deny", ...}`.
- **Given** `ai-guard unlock` in a Claude `Bash` payload, **then** `permissionDecision: ask`. In Antigravity: `force_ask`.
- **Given** `cat pyproject.toml`, **then** neutral output for both harnesses.
- **Given** the execute phase without a matching `REPORT.md`, **then** Claude Stop → `decision: block`; Antigravity Stop → `decision: continue`. With `loop_guard` → neutral.
- **Given** `adapters sync` followed by a manual edit of `CLAUDE.md`, **then** `sync --check` exits 1 and lists `CLAUDE.md`.
- **Given** `claude` removed from `harnesses`, **then** `sync` deletes `CLAUDE.md` and `.claude/settings.json`.
- **Given** an internal exception in `PreShell`, **then** deny with `ai-guard internal error`.
- **Given** any `PreEdit`/`PreShell` denial, `adapters sync --check` drift failure, or `doctor` `[fail]`/`[warn]`, **then** the output includes an actionable fix command or step (not only a prohibition).
- S4 exit criteria in PLAN.md pass in live Claude Code and Antigravity sessions.

## 6. Atomic TDD steps

1. `events.py` types; `rules.py` `PreShell` classifier table tests.
2. `rules.py` `PreEdit` (reuses task-workflow), `PostEdit`, `Stop`.
3. Hook entry: stdin/stdout plumbing, record mode, failure policy.
4. Claude adapter `parse` / `render` against fixtures; `files()` snapshot.
5. Antigravity adapter `parse` / `render` / `files()` against captured fixtures (including `fullyIdle: false` and empty-stdout neutral).
6. `adapters sync` / `--check` / stale deletion; protected-set integration.
7. `doctor` checks with injectable environment probes.
8. Wire drift into `check --staged` (verify-attestation step 4) and Copier `_tasks`.
