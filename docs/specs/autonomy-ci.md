---
status: APPROVED
tier: 2
touch:
  - engine/src/ai_guard/cli.py
  - engine/src/ai_guard/doctor.py
  - engine/src/ai_guard/core/policy.py
  - engine/src/ai_guard/core/gitutil.py
  - engine/src/ai_guard/core/fingerprint.py
  - engine/src/ai_guard/core/ci.py
  - engine/src/ai_guard/core/autonomy.py
  - +engine/src/ai_guard/core/ci_review.py
  - +engine/tests/test_ci_review.py
  - engine/tests/test_policy.py
  - engine/tests/test_fingerprint.py
  - engine/tests/test_ci.py
  - engine/tests/test_doctor.py
  - engine/tests/test_autonomy.py
  - engine/tests/test_cli.py
  - template/{% if enable_ci %}.github{% endif %}/workflows/ai-guard.yml.jinja
  - +template/{% if enable_ci %}.github{% endif %}/workflows/{% if enable_autonomy | default(false) %}ai-review.yml{% endif %}.jinja
  - +template/{% if enable_ci %}.github{% endif %}/workflows/{% if enable_autonomy | default(false) %}ai-red-main.yml{% endif %}.jinja
  - template/README.md.jinja
  - docs/ARCHITECTURE.md
  - docs/specs/ci.md
  - docs/specs/engine-cli.md
  - docs/specs/template.md
---

# Spec: Autonomous mode server-side gates and CI review

Implements [ADR 0009](../adr/0009-autonomous-mode.md) server-side (L6) gates and extends [autonomy.md](autonomy.md) and [ci.md](ci.md). When `autonomy.enabled` is `false` or omitted in `.blueprint.json`, `ai-guard ci`, `ai-guard doctor`, and all GitHub Actions workflows behave identically to v0.1.5.

## 1. Scope / Out of scope

**In scope:**

- Optional `autonomy.ci_review` configuration block in `.blueprint.json` (`engine/src/ai_guard/core/policy.py`, `schema_version` stays `1`).
- Range-based tree fingerprint `compute_range_fingerprint` (`core/fingerprint.py`, `core/gitutil.py`) and `auto_ship` rebase/pre-commit fingerprint alignment (`core/autonomy.py`).
- Server-side autonomous PR verification (`core/ci_review.py`, `core/ci.py`, `cli.py`): `ai-guard ci --base REF [--head-ref BRANCH]` enforcing the 5 `AI-*` trailers, cross-vendor `AI-Reviewer`, exact `AI-Fingerprint`, `APPROVED` Tier 2 `AI-Spec`, `spec.touch` scope, and zero protected-file overlap on `<branch_prefix>*` PRs.
- Headless CI cross-vendor reviewer command `ai-guard auto ci-review` (`core/ci_review.py`, `cli.py`) using Python stdlib `urllib.request` (`openai_compat`, `anthropic`, `google`), secrets via environment variables, and PR comment rate-limit/cost controls.
- Template workflows: `ai-guard.yml.jinja` update (`--head-ref`), `ai-review.yml.jinja` (posts required `ai-guard/review` status check), and `ai-red-main.yml.jinja` (reverts red AI merges on `base` via PR and pauses autonomy via an open `autonomy-paused` GitHub Issue using default `GITHUB_TOKEN`).
- GitHub Rulesets contract (`base`, `refs/tags/*`, `<branch_prefix>*`) and narrow credential permission matrix.
- Local remote-state `doctor` checks (`autonomy-reviewer`, `autonomy-gh-auth`, `autonomy-base-protection`, `autonomy-remote-pause`) and fail-closed enforcement in `auto start`, `auto next`, and `auto ship` whenever `base` lacks protection or `autonomy-paused` is open.

**Out of scope:**

- Mutating GitHub repository settings or creating rulesets automatically from `ai-guard` CLI.
- Running `ai-review.yml` with secrets on fork PRs (`pull_request_target` is explicitly excluded to prevent secret exfiltration).
- Non-GitHub CI providers such as GitLab MRs (deferred to S8.6).
- Third-party HTTP or LLM SDK dependencies (engine runtime stays Python 3.10+ stdlib only).
- Changing `.blueprint.json` `schema_version` from `1`.

## 2. Data contracts

### 2.1 `.blueprint.json` `autonomy.ci_review` (`engine/src/ai_guard/core/policy.py`)

Add `"ci_review"` to `_AUTONOMY_KEYS`. When omitted or `{}`, defaults yield `AutonomyCiReviewConfig()`.

Schema with defaults:

```json
"autonomy": {
  "ci_review": {
    "reviewers": {
      "anthropic/claude-sonnet-4-5": {
        "provider": "anthropic",
        "model": "claude-sonnet-4-5",
        "base_url": null,
        "api_key_env": "AI_REVIEW_API_KEY"
      }
    },
    "max_diff_bytes": 100000,
    "max_output_tokens": 2048,
    "timeout_seconds": 120,
    "max_reviews_per_pr": 5
  }
}
```

Frozen dataclasses (`slots=True`):

- `CiReviewerSpec(id: str, provider: Literal["openai_compat", "anthropic", "google"], model: str, base_url: str | None = None, api_key_env: str = "AI_REVIEW_API_KEY")`
- `AutonomyCiReviewConfig(reviewers: tuple[CiReviewerSpec, ...] = (), max_diff_bytes: int = 100_000, max_output_tokens: int = 2048, timeout_seconds: int = 120, max_reviews_per_pr: int = 5)`
- Attach `ci_review: AutonomyCiReviewConfig = AutonomyCiReviewConfig()` on `AutonomyConfig`.

Provider default endpoints (used when `base_url` is `null`):

| `provider` | Default endpoint | Auth header |
| :--- | :--- | :--- |
| `openai_compat` | `https://api.openai.com/v1/chat/completions` | `Authorization: Bearer <key>` |
| `anthropic` | `https://api.anthropic.com/v1/messages` | `x-api-key: <key>`, `anthropic-version: 2023-06-01` |
| `google` | `https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent` | `x-goog-api-key: <key>` |

Validation rules (invalid values raise `PolicyError`, exit `3`, naming the offending field):

| Field | Type | Default | Constraints |
| :--- | :--- | :--- | :--- |
| `autonomy.ci_review` | `object` | `{}` | Keys in `{reviewers, max_diff_bytes, max_output_tokens, timeout_seconds, max_reviews_per_pr}` |
| `autonomy.ci_review.reviewers` | `object` | `{}` | Keys are `<vendor>/<model>`; empty `{}` is schema-valid so fresh templates pass `verify`/`lock`, while `auto ci-review` fails closed with `fix:` |
| `reviewers.<id>.provider` | `str` | Required | One of `{"openai_compat", "anthropic", "google"}` |
| `reviewers.<id>.model` | `str` | Required | Non-empty string without whitespace |
| `reviewers.<id>.base_url` | `str \| null` | `null` | When non-null: non-empty URL starting with `https://` without whitespace |
| `reviewers.<id>.api_key_env` | `str` | `"AI_REVIEW_API_KEY"` | Matches `^[A-Z][A-Z0-9_]*$` |
| `autonomy.ci_review.max_diff_bytes` | `int` | `100000` | Strict `int` (not `bool`), `>= 1` |
| `autonomy.ci_review.max_output_tokens` | `int` | `2048` | Strict `int` (not `bool`), `>= 1` |
| `autonomy.ci_review.timeout_seconds` | `int` | `120` | Strict `int` (not `bool`), `>= 1` |
| `autonomy.ci_review.max_reviews_per_pr` | `int` | `5` | Strict `int` (not `bool`), `>= 1` |

### 2.2 Range tree fingerprint & `auto_ship` alignment (`core/fingerprint.py`, `core/gitutil.py`, `core/autonomy.py`)

`compute_tree_fingerprint(repo_root)` hashes `HEAD` + working-tree changes vs `HEAD` (used locally before committing). Once a PR branch is committed, CI compares the whole PR diff against the merge base with `base`:

- Add `get_merge_base(repo_root: Path, ref_a: str, ref_b: str = "HEAD") -> str` and `ls_tree_blobs(repo_root: Path, tree_ref: str, paths: Sequence[str]) -> dict[str, str]` in `core/gitutil.py` (single `git ls-tree -r -z` invocation, zero per-file subprocesses).
- Add `compute_range_fingerprint(repo_root: Path, base_ref: str, head_ref: str = "HEAD") -> TreeFingerprint` in `core/fingerprint.py`:
  1. Resolve `anchor = EMPTY_TREE_SHA` when `base_ref == EMPTY_TREE_SHA`, else `get_merge_base(repo_root, base_ref, head_ref)`.
  2. List changed paths via `git diff --name-only --no-renames -z <anchor> <head_ref>`, strip `.verify/**`, and sort lexicographically.
  3. Fetch `<head_ref>` blob SHAs via `ls_tree_blobs(repo_root, head_ref, sorted_paths)`; missing (deleted) paths map to `"DELETED"`.
  4. Hash `sha256(f"{anchor}\n" + concat(f"{p}\0{blob}\n"))`. For a single-commit branch atop `base_ref`, `anchor == state.base` and `compute_range_fingerprint` equals `compute_tree_fingerprint` before commit bit-for-bit.
- **`auto_ship` alignment fixes (`core/autonomy.py`):**
  1. **After clean `rebase_onto(repo_root, upstream_ref)`:** run `git reset --soft <new_base_sha>` (and `save_state` with `base=new_base_sha, phase="execute"`) before `run_verify` / `auto_review` / `commit_staged(..., amend=False)` so `compute_tree_fingerprint` and `.verify/REPORT.md` / `AI-Fingerprint` use `new_base_sha` as `HEAD` instead of hashing against a stale pre-amend parent commit.
  2. **Pre-committed clean branch (`not dirty and has_existing_commit and not retry_committed`):** compute `attested_fp = compute_range_fingerprint(repo_root, state.base, "HEAD").fingerprint` (or reset/re-attest if uncommitted vs committed state diverged) so `AI-Fingerprint` matches CI `compute_range_fingerprint` even across multiple commits or amended trailers.

### 2.3 Server-side autonomous PR verification (`core/ci_review.py`, `core/ci.py`, `cli.py`)

Extend `ai-guard ci --base REF [--head-ref BRANCH]`:

- `--head-ref` defaults to `os.environ.get("GITHUB_HEAD_REF", "").strip() or None`.
- Add `autonomy_findings: tuple[Finding, ...]` (default `()`) to `CiResult`; `CiResult.passed` requires `not has_blocking_findings(autonomy_findings)`.
- Autonomous PR verification (`verify_autonomous_pr(repo_root, policy, *, base, head_ref)`) runs in `run_ci` **only when** `policy.autonomy.enabled` is `True` and `head_ref` is non-empty and `head_ref.startswith(policy.autonomy.branch_prefix)`. Human PRs, direct pushes to `base`, and repos with `autonomy.enabled == false` skip it with zero change.
- Required checks on `<branch_prefix>*` PRs (every failure emits an actionable `fix:` hint):
  1. **5 `AI-*` trailers present on `HEAD` commit message:** `AI-Task`, `AI-Spec`, `AI-Executor`, `AI-Reviewer`, `AI-Fingerprint` parsed from trailing/body trailer block of `git log -1 --format=%B HEAD` (fail if any trailer is missing or blank).
  2. **Executor & cross-vendor reviewer:** `AI-Executor` must match `<vendor>/<model>`; `AI-Reviewer` must either equal `"ci-pending"` (permitted **only** when `"local"` not in `policy.autonomy.review_gates`) or match `<vendor>/<model>` whose vendor `!= extract_vendor(AI-Executor)`.
  3. **Tree fingerprint match:** `AI-Fingerprint` must equal `compute_range_fingerprint(repo_root, base, "HEAD").fingerprint`.
  4. **Approved Tier 2 spec & immutability:** `AI-Spec` must exist in the repo, parse via `load_spec` with `status == "APPROVED"` and `tier == 2`, and must **not** appear in `diff_name_status(repo_root, merge_base)`.
  5. **Touch scope:** Every changed path in `diff_name_status(repo_root, merge_base)` must match `spec.touch` (same `+` create-only rule as `spec_gate.py`: `+path` entries fail if status is not `"A"`).
  6. **Zero protected-file overlap:** No changed path in `merge_base..HEAD` may match `get_protected_patterns(policy)` or `get_adapter_protected_paths(policy)` (blocking failure on `ai/*`, overriding idle notice mode).

### 2.4 CI cross-vendor reviewer (`ai-guard auto ci-review`, `core/ci_review.py`, `cli.py`)

Add CLI subcommand `ai-guard auto ci-review --base REF --head-ref BRANCH [--pr NUMBER] [--comment]` (always runs compatibility gate via `check_compatibility`):

- **Pass-through conditions (exit `0`, zero HTTP calls):**
  - `not policy.autonomy.enabled`
  - `"ci" not in policy.autonomy.review_gates`
  - `not head_ref.startswith(policy.autonomy.branch_prefix)` (ensures human PRs targeting `base` pass the required `ai-guard/review` status check cleanly without spending API tokens).
- **Active execution flow:**
  1. **Zero-token pre-flight:** Run `verify_autonomous_pr(repo_root, policy, base=base, head_ref=head_ref)`. If any blocking finding exists, fail exit `1` immediately with findings + `fix:` without calling any LLM API.
  2. **Per-PR rate limit check:** When `--pr NUMBER` is provided (or `GITHUB_PR_NUMBER` set), count existing PR comments containing the marker `<!-- ai-guard-ci-review -->` via `gh api repos/{owner}/{repo}/issues/{pr}/comments`. If count `>= policy.autonomy.ci_review.max_reviews_per_pr`, fail exit `1` with `fix:`.
  3. **Build deterministic review payload:** Assemble in-memory bundle from `docs/prompts/02-review.md` (or fallback instructions), `AI-Spec`, `docs/ARCHITECTURE.md`, commit trailers, `git diff --stat <merge_base>...HEAD`, and `git diff <merge_base>...HEAD`. Measure UTF-8 byte length of the diff; if `> ci_review.max_diff_bytes`, fail closed with exit `1` and `fix: split the spec or reduce diff size below <max_diff_bytes> bytes` (zero partial-diff blind spots and zero wasted API call).
  4. **Cross-vendor reviewer selection:** Inspect `policy.autonomy.ci_review.reviewers` in order; pick the first reviewer whose `extract_vendor(r.id) != extract_vendor(ai_executor)` AND `os.environ.get(r.api_key_env, "").strip()` is non-empty. Fail closed exit `1` with `fix:` if none qualify (never self-review, never log key values).
  5. **Stdlib HTTPS call (`urllib.request`):** POST JSON with `temperature: 0`, `max_output_tokens` (provider-mapped: `max_tokens` / `maxOutputTokens`), and `timeout=ci_review.timeout_seconds`. Retry at most once on HTTP `429` or `5xx` (using bounded `Retry-After` up to 5s or 2s backoff); fail immediately on `4xx` (`401`/`403`/`400`), network error, or timeout without echoing auth headers or key values.
  6. **Strict verdict validation:** Parse model text via `parse_reviewer_stdout` (`core/autonomy.py`), verifying `verdict in {"pass", "fail"}`, cross-vendor `reviewer`, and `diff_sha256 == range_fingerprint`. Invalid/unparseable output exits `1` with `fix:`.
  7. **Optional PR comment (`--comment`):** Post sanitized markdown summary prefixed with `<!-- ai-guard-ci-review -->` to `--pr` via `gh pr comment` (best-effort warning if comment fails; never overrides review verdict exit code).
  8. Exit `0` when `verdict == "pass"`; exit `1` when `verdict == "fail"` (printing findings and `fix:`).

### 2.5 Template GitHub Actions workflows

Note: Conditional workflow filenames use `enable_autonomy | default(false)` until S7.14 adds `enable_autonomy` to `copier.yml` so existing S7.13 Copier smoke matrices render cleanly when `enable_autonomy` is undefined.

1. **`template/{% if enable_ci %}.github{% endif %}/workflows/ai-guard.yml.jinja`:**
   - Set explicit job permissions `permissions: { contents: read }`.
   - Pass `--head-ref "${{ '{{' }} github.head_ref {{ '}}' }}"` to `ai-guard ci --base "${{ '{{' }} steps.base.outputs.ref {{ '}}' }}"` (empty string on push events).
2. **`template/{% if enable_ci %}.github{% endif %}/workflows/{% if enable_autonomy | default(false) %}ai-review.yml{% endif %}.jinja`:**
   - Triggers: `pull_request: { types: [opened, synchronize, reopened], branches: ["{{ autonomy_base | default('main') }}"] }`.
   - `concurrency: { group: "ai-review-${{ '{{' }} github.event.pull_request.number {{ '}}' }}", cancel-in-progress: true }`.
   - `permissions: { contents: read, pull-requests: write }`.
   - Job `review` (`name: ai-guard/review`, `runs-on: ubuntu-latest`, `timeout-minutes: 5`).
   - Fork PR safety gate: skip API review and fail with clear message if `github.event.pull_request.head.repo.full_name != github.repository` (`secrets` are unavailable on fork `pull_request` anyway).
   - Steps: `actions/checkout@v4` (`fetch-depth: 0`), `astral-sh/setup-uv@v6`, `uv tool install "{{ engine_source }}@engine-v{{ engine_series }}#subdirectory=engine"`, then run `ai-guard auto ci-review --base "origin/${{ '{{' }} github.base_ref {{ '}}' }}" --head-ref "${{ '{{' }} github.head_ref {{ '}}' }}" --pr "${{ '{{' }} github.event.pull_request.number {{ '}}' }}" --comment` with `GH_TOKEN: ${{ '{{' }} github.token {{ '}}' }}` and `AI_REVIEW_API_KEY: ${{ '{{' }} secrets.AI_REVIEW_API_KEY {{ '}}' }}`.
3. **`template/{% if enable_ci %}.github{% endif %}/workflows/{% if enable_autonomy | default(false) %}ai-red-main.yml{% endif %}.jinja`:**
   - Triggers: `workflow_run: { workflows: ["ai-guard"], types: [completed], branches: ["{{ autonomy_base | default('main') }}"] }`.
   - Condition: `github.event.workflow_run.conclusion == 'failure' && github.event.workflow_run.event == 'push'`.
   - `permissions: { contents: write, pull-requests: write, issues: write }` (uses default `GITHUB_TOKEN`; no extra PAT required).
   - Steps (idempotent):
     1. Inspect `head_sha = github.event.workflow_run.head_sha`. Check whether commit message contains `AI-Task:` OR an associated merged PR had head branch matching `branch_prefix` (`gh api repos/{owner}/{repo}/commits/{sha}/pulls`). If neither (human commit), exit `0` without reverting or pausing.
     2. Ensure label `autonomy-paused` exists (`gh label create autonomy-paused --color B60205 --description "Autonomous mode paused after red base CI" || true`).
     3. Check for existing open issue with label `autonomy-paused`; if none, create revert branch `revert/ai-${sha:0:8}`, run `git revert --no-edit` (`-m 1` when commit has >1 parent), push branch, and open revert PR via `gh pr create --base <base> --head revert/ai-<short>`. If `git revert` hits conflicts, skip push/PR and note manual revert needed.
     4. Open (or comment on existing) `autonomy-paused` GitHub Issue containing the failing `workflow_run.html_url`, `head_sha`, revert PR URL (or conflict notice), and exact human resume steps (`merge/fix revert PR -> close this issue -> run 'ai-guard auto resume'`).

### 2.6 GitHub Rulesets & narrow credential

Repository owners enabling `autonomy.enabled: true` configure three GitHub Rulesets (documented in `template/README.md.jinja`, verified read-only by `ai-guard`):

1. **`base` branch ruleset (`refs/heads/<autonomy.base>`):**
   - `pull_request` required (`required_approving_review_count >= 0`; `0` allows solo `merge: "auto"` after status checks, `1` requires human approval).
   - `required_status_checks` with `strict_required_status_checks_policy: true`, requiring `ai-guard` (and `ai-guard/review` whenever `"ci" in autonomy.review_gates`).
   - `non_fast_forward` (block force push) and `deletion` (block branch deletion).
2. **Release tags ruleset (`refs/tags/*`):**
   - Restrict tag creation, update, and deletion to repository admins / release workflows only (not the autonomous credential).
3. **Autonomous branches ruleset (`refs/heads/<autonomy.branch_prefix>*`):**
   - `non_fast_forward` enabled (prevents force-push tampering of reviewed `ai/*` history).

Narrow credential contract for local `gh` / Git push token (Fine-grained PAT or GitHub App scoped to the single target repository):

| Permission | Level | Why |
| :--- | :--- | :--- |
| `Contents` | Read and write | Push `<branch_prefix>*` branches (blocked on `base` and `tags` by rulesets) |
| `Pull requests` | Read and write | `gh pr create`, `gh pr comment`, `gh pr merge --auto --squash` |
| `Issues` | Read and write | Create `stuck` issues and query `autonomy-paused` issues |
| `Metadata` | Read-only | Required by GitHub API / `gh` |
| `Administration`, `Workflows`, `Secrets`, `Variables`, `Environments` | **No access** | Prevents modifying rulesets, `.github/workflows/*`, secrets, or variables |

### 2.7 Remote `doctor` checks & fail-closed autonomy gates (`doctor.py`, `core/ci_review.py`, `core/autonomy.py`)

Add GitHub probe helpers in `core/ci_review.py` (with injectable `gh_runner` for deterministic unit tests):

- `parse_github_repo_slug(remote_url: str) -> tuple[str, str] | None`: parses `https://github.com/OWNER/REPO[.git]` and `git@github.com:OWNER/REPO[.git]`.
- `check_github_base_protection(repo_root, policy, *, gh_runner=None) -> tuple[bool, str, str | None]`:
  1. Checks `gh auth status` succeeds.
  2. Resolves `origin` remote URL -> `owner/repo` slug.
  3. Calls `gh api repos/{owner}/{repo}/rules/branches/{policy.autonomy.base}` and inspects active rule `type` entries: requires `pull_request`, `non_fast_forward`, and `required_status_checks` containing `ai-guard` (plus `ai-guard/review` when `"ci" in policy.autonomy.review_gates`).
  4. If Rulesets endpoint returns 404/empty (for example classic branch protection), falls back to `gh api repos/{owner}/{repo}/branches/{policy.autonomy.base}/protection` checking `required_pull_request_reviews`, `allow_force_pushes.enabled == false`, and `required_status_checks.contexts`.
  5. Returns `(False, reason, fix_hint)` whenever auth fails, `gh` is missing, remote is non-GitHub/unreachable, or any required rule/check is missing (actionable `fix:` naming the missing ruleset/status check or `gh auth login`).
- `check_remote_autonomy_pause(repo_root, *, gh_runner=None) -> tuple[bool, str | None, str | None]`:
  - Runs `gh issue list --label autonomy-paused --state open --json number,url,title --limit 1`.
  - Returns `(True, issue_url, title)` if an open `autonomy-paused` issue exists; returns `(False, None, None)` when none exist; raises/returns diagnostic error if `gh` query fails (fail-closed in `auto start`/`auto next`).

`doctor.py` integration:

- Extend `DoctorProbes` with optional `gh_runner` probe (defaulting to real `gh` invocation).
- When `policy is not None and policy.autonomy.enabled and not ci`: emit 4 checks (skipped entirely when `autonomy.enabled == false` or `--ci` is passed):
  1. `autonomy-reviewer`: verifies local cross-vendor reviewer CLI on PATH (`"local"` gate) and/or `autonomy.ci_review.reviewers` non-empty (`"ci"` gate). Status `fail` + `fix:` if misconfigured.
  2. `autonomy-gh-auth`: verifies `gh` on PATH and `gh auth status` succeeds. Status `fail` + `fix:` if missing/unauthenticated.
  3. `autonomy-base-protection`: calls `check_github_base_protection`. Status `fail` + `fix:` if `base` lacks `pull_request`, `non_fast_forward`, or required status checks (always fail-closed regardless of `merge: "manual"` or `"auto"`).
  4. `autonomy-remote-pause`: calls `check_remote_autonomy_pause`. Status `fail` + `fix:` if an open `autonomy-paused` issue exists (or `warn`/`fail` if `gh` check failed).

Fail-closed runtime gates (`core/autonomy.py`):

- **`auto_start`:** After verifying local preconditions, fail closed (exit `1`) if `check_github_base_protection` fails OR `check_remote_autonomy_pause` reports an open `autonomy-paused` issue (or `gh` failure).
- **`auto_next`:** Check `check_remote_autonomy_pause` before picking a task. If paused remotely, write `AUTO_STOP`, set `auto_state.stopped = True, active = False, stop_reason = "remote autonomy-paused issue <url>"`, save state, log `auto_stop`, and return `passed=False` with the issue URL and `fix:`.
- **`auto_ship`:** Re-check `check_github_base_protection` right before pushing `<branch>` to `origin` so autonomy cannot ship to an unprotected `base`.

### 2.8 Cost & rate-limit controls

| Control | Mechanism | Default | Effect |
| :--- | :--- | :--- | :--- |
| Superseded PR runs | GitHub `concurrency` (`cancel-in-progress: true`) per PR | Enabled | Cancels stale review runs on force-push/re-push |
| Pre-flight gate | `verify_autonomous_pr` before API call | Enabled | Spends 0 tokens when trailers, fingerprint, or scope are invalid |
| Diff size cap | `autonomy.ci_review.max_diff_bytes` | `100000` bytes | Fails closed before calling LLM API on oversized diffs |
| Output token cap | `autonomy.ci_review.max_output_tokens` | `2048` tokens | Bounds completion cost per review call |
| Timeout cap | `autonomy.ci_review.timeout_seconds` & job `timeout-minutes: 5` | `120s` / `5m` | Prevents hung HTTP connections burning runner minutes |
| Per-PR review cap | `autonomy.ci_review.max_reviews_per_pr` via `<!-- ai-guard-ci-review -->` | `5` | Stops infinite push/review/fail loops on a PR |
| Retry & human PR zero-cost | Max 1 transient retry (`429`/`5xx`); non-`ai/*` & fork PR pass-through | `1` retry | Avoids retry storms and bills 0 tokens on human/fork PRs |

## 3. Edge cases

- **Non-autonomous repo (`autonomy.enabled: false` or omitted):** `ai-guard ci` skips `verify_autonomous_pr`; `ai-guard auto ci-review` exits `0` immediately; `doctor` emits zero `autonomy-*` checks.
- **Human PR targeting `base` in an autonomous repo (`head_ref` lacks `branch_prefix`):** `ai-guard ci` skips autonomous trailer/scope checks; `ai-review.yml` passes `ai-guard/review` with exit `0` and zero API calls so required branch protection never blocks human PRs.
- **Fork PR targeting `base`:** `ai-review.yml` detects `head.repo.full_name != github.repository`, skips API review (no secret access), and fails clearly with `fix:`.
- **Clean `rebase_onto` inside `auto_ship`:** `git reset --soft <new_base_sha>` aligns `HEAD` before re-verify/re-review/commit so `AI-Fingerprint` matches `compute_range_fingerprint(repo_root, base, "HEAD")` in CI.
- **Multi-commit `ai/*` branch pushed via `auto_ship`:** `compute_range_fingerprint` hashes `<merge_base>` + changed paths vs `<merge_base>`, matching CI even when the branch has >1 commit.
- **Tampered trailer, out-of-scope edit, or protected-file edit on `ai/*` PR:** `verify_autonomous_pr` fails `ai-guard ci` (and pre-flights `auto ci-review` with 0 API tokens spent) citing the exact offending path/trailer and `fix:`.
- **Same-vendor reviewer or missing API key env:** `auto ci-review` fails closed (exit `1`) with `fix:`; API key value is never printed, logged, or placed in URL query strings (`x-goog-api-key` header used for Google).
- **Human commit breaks `base` CI (`ai-red-main.yml`):** commit has no `AI-Task:` trailer and no merged `branch_prefix` PR -> workflow exits `0` without reverting or opening `autonomy-paused`.
- **Revert conflict or repeated `ai-red-main.yml` triggers:** revert conflict still opens/updates the `autonomy-paused` issue with manual revert instructions; duplicate triggers update the existing open `autonomy-paused` issue instead of creating duplicate revert PRs or issues.
- **GitHub Free private repo (Rulesets API unavailable/403/404) or offline `gh`:** `check_github_base_protection` fails closed on `doctor`, `auto start`, and `auto ship` with an explicit `fix:` explaining how to enable rulesets/protection or authenticate `gh`.
- **`actions/checkout@v4` synthetic merge refs (`refs/pull/<n>/merge`) and HTTP `User-Agent`:** GitHub Actions `pull_request` checkouts place `HEAD` on a 2-parent merge commit; `verify_autonomous_pr` and `auto_ci_review` resolve `HEAD^2` via `_resolve_pr_head_commit` when `GITHUB_REF` matches `^refs/pull/\d+/merge$`, and HTTP reviewer calls send `User-Agent: ai-guard-ci-review/1.0`.
- **Windows-safe conditional workflow filenames:** `ai-review.yml.jinja` and `ai-red-main.yml.jinja` use `{% if enable_autonomy is defined and enable_autonomy %}` in their filenames because NTFS forbids `|`.
- **`ai-red-main.yml` `GITHUB_TOKEN` permissions and revert PR triggers:** Opening revert PRs with the default `GITHUB_TOKEN` requires repository setting `can_approve_pull_request_reviews=true` (Settings -> Actions -> General), and `GITHUB_TOKEN`-created revert PRs do not trigger `pull_request` workflows under strict rulesets until a human closes and reopens the revert PR.

## 4. File Touch Map

See front-matter `touch`.

## 5. Acceptance criteria

- **Given** `autonomy.enabled: false` (or non-`branch_prefix` PR), **when** `ai-guard ci`, `ai-guard auto ci-review`, or `ai-guard doctor` runs, **then** behavior matches v0.1.5 identically and zero LLM API calls or `autonomy-*` doctor checks occur.
- **Given** a `branch_prefix` PR commit created by `auto_ship` (including post-rebase and multi-commit cases), **when** `ai-guard ci --base origin/main --head-ref ai/task-1` runs, **then** `compute_range_fingerprint` matches `AI-Fingerprint`, all 5 trailers, `APPROVED` Tier 2 `AI-Spec`, `spec.touch`, and zero protected-file overlap pass; tampering with any of them fails `ai-guard ci` with `fix:`.
- **Given** `ai-guard auto ci-review` with mocked `urllib` HTTP responses (`openai_compat`, `anthropic`, `google`), **then** cross-vendor review passes on `verdict: pass` with matching `diff_sha256`, fails on `verdict: fail`, blocks on same-vendor/oversized-diff/PR-cap/4xx/5xx without leaking secrets, and spends 0 API calls when pre-flight fails.
- **Given** rendered `ai-guard.yml`, `ai-review.yml`, and `ai-red-main.yml`, **then** all YAML parses cleanly, `ai-review.yml` emits status `ai-guard/review` with fork guard + concurrency + `timeout-minutes`, and `ai-red-main.yml` uses `GITHUB_TOKEN` only to revert AI-merged failures and open an `autonomy-paused` issue.
- **Given** mocked `gh` probe outputs, **when** `base` lacks `pull_request` / `non_fast_forward` / required checks or an open `autonomy-paused` issue exists, **then** `ai-guard doctor`, `auto start`, `auto next` (for pause), and `auto ship` (for protection) fail closed with actionable `fix:` hints.

## 6. Atomic TDD steps (S7.13)

1. Extend `core/policy.py` (`AutonomyCiReviewConfig`, `CiReviewerSpec`, validation) + `test_policy.py`.
2. Add `get_merge_base` / `ls_tree_blobs` (`core/gitutil.py`), `compute_range_fingerprint` (`core/fingerprint.py`), and `auto_ship` soft-reset/range-fingerprint alignment (`core/autonomy.py`) + `test_fingerprint.py`, `test_autonomy.py`.
3. Implement `core/ci_review.py` (`verify_autonomous_pr`, stdlib HTTP reviewers, `auto_ci_review`, `parse_github_repo_slug`, `check_github_base_protection`, `check_remote_autonomy_pause`) + `test_ci_review.py` (with mocked `urllib` and `gh`).
4. Wire `ai-guard ci --head-ref` (`core/ci.py`), `ai-guard auto ci-review` (`cli.py`), remote `doctor` checks (`doctor.py`), and fail-closed `auto_start`/`auto_next`/`auto_ship` gates (`core/autonomy.py`) + `test_ci.py`, `test_doctor.py`, `test_autonomy.py`, `test_cli.py`.
5. Update `ai-guard.yml.jinja` and add `ai-review.yml.jinja` / `ai-red-main.yml.jinja` (using `enable_autonomy | default(false)` until S7.14 updates `copier.yml` and docs), verify Copier smoke YAML rendering, and run full `unittest`.
