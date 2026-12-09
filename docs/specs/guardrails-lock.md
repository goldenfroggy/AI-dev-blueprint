---
status: APPROVED
tier: 2
touch:
  - +engine/src/ai_guard/core/globs.py
  - +engine/src/ai_guard/core/guardrails.py
  - +engine/src/ai_guard/core/lock.py
  - +engine/src/ai_guard/core/state.py
  - engine/src/ai_guard/core/gitutil.py
  - engine/src/ai_guard/core/policy.py
  - engine/src/ai_guard/cli.py
  - +engine/tests/test_globs.py
  - +engine/tests/test_guardrails.py
  - +engine/tests/test_lock.py
  - +engine/tests/fixtures/diffs/*.diff
---

# Spec: Guardrails and OS lock

## 1. Scope / Out of scope

**In scope:** Added-line diff scanner for `--working`, `--staged` and `--range`; pattern catalog; allow list; protected-file change detection; `.verify/` staging guard; hooksPath check; `lock`, `unlock`, `status`; glob matching with `**`; environment warnings (WSL, root).

**Out of scope:** Stack checks and the full pre-commit pipeline (verify-attestation); adapter drift (adapters); CI reporting (ci); Tier 1 budget and scope gate (task-workflow).

## 2. Data contracts

### 2.1 Diff sources

All `git` calls use `-c core.quotePath=false` and `--no-color --no-ext-diff --no-renames -U0`.

| Mode | Diff | Untracked files |
| :--- | :--- | :--- |
| `--working` | `git diff HEAD` | Included: each untracked, non-ignored file counts as fully added |
| `--staged` | `git diff --cached` | Not included |
| `--range A...B` | `git diff A...B` | Not included |

Repo without `HEAD`: diff against the empty tree `4b825dc642cb6eb9a060e54bf8d69288fbee4904`.

### 2.2 Scan scope

Only added lines (starting with `+`, excluding `+++`) in files matching `source_dirs`. Binary files are skipped. Trailing `\r` is stripped.

### 2.3 Pattern catalog

Engine-owned. Projects cannot remove patterns.

| id | Regex (Python `re`) | Category |
| :--- | :--- | :--- |
| `noqa` | `#\s*noqa\b` | lint-bypass |
| `ruff-noqa` | `#\s*ruff:\s*noqa\b` | lint-bypass |
| `type-ignore` | `#\s*type:\s*ignore` | lint-bypass |
| `pyright-ignore` | `#\s*pyright:\s*ignore` | lint-bypass |
| `eslint-disable` | `eslint-disable` | lint-bypass |
| `ts-ignore` | `@ts-(ignore\|expect-error\|nocheck)` | lint-bypass |
| `biome-ignore` | `biome-ignore` | lint-bypass |
| `todo-hack` | `\b(TODO\|HACK):` | marker |
| `pytest-skip` | `pytest\.mark\.(skip\|xfail)\|pytest\.(skip\|xfail)\(` | test-weakening |
| `unittest-skip` | `unittest\.skip` | test-weakening |
| `js-skip-only` | `\.(skip\|only)\(` | test-weakening |
| `pragma-no-cover` | `#\s*pragma:\s*no\s+cover\b` | coverage-bypass |
| `csharp-pragma-disable` | `#\s*pragma\s+warning\s+disable\b` | lint-bypass |
| `csharp-suppress-message` | `\[\s*(?:assembly\s*:\s*)?(?:[\w.]+\.)?SuppressMessage(?:Attribute)?\s*\(` | lint-bypass |
| `csharp-nullable-disable` | `#\s*nullable\s+disable\b` | lint-bypass |
| `csharp-resharper-disable` | `//\s*ReSharper\s+disable\b` | lint-bypass |
| `csharp-nowarn` | `<NoWarn\b` | lint-bypass |
| `csharp-test-skip` | `\[\s*(?:[\w.]+\.)?(?:Fact\|Theory\|SkippableFact\|SkippableTheory\|Test\|TestCase\|TestMethod\|DataTestMethod)\s*\([^]]*\bSkip\s*=\|^\s*Skip\s*=\s*"` | test-weakening |
| `csharp-test-ignore` | `\[\s*(?:[^]\n]*,\s*)?(?:[\w.]+\.)?Ignore(?:Attribute)?\s*(?:\(\|\]\|,)` | test-weakening |

### 2.4 Allow list

`.blueprint.json` → `guardrail_allow`:

```json
[{"path": "src/legacy/**", "pattern": "type-ignore", "reason": "untyped vendor SDK"}]
```

A matching finding is suppressed and printed as `allowed`. `.blueprint.json` is protected, so only the human adds entries. An unknown pattern id → exit 3.

### 2.5 Protected set

Protected set = expanded `protected_files` globs ∪ generated adapter files (from the adapters) ∪ `{".blueprint.json"}` (plus `clean_code.vulture.whitelist` when configured).

Any added, modified or deleted protected path in the diff:

- `--working`, `--staged`: failure, unless the task state has `unlocked: true`.
- `--range`: notice only (see ci spec). The human may legitimately change config after `unlock`.
- Initial commit (no `HEAD`): the protected check is skipped, so the first commit after `copier copy` + `lock` succeeds.

Human config-change sequence: `unlock` → edit → `verify` → commit → `lock`. Commit protected changes **before** re-locking; otherwise pre-commit rejects them.

### 2.6 Other checks

| Check | Modes | Failure condition |
| :--- | :--- | :--- |
| `.verify/` guard | `--staged` | Any path under `.verify/` is staged |
| hooksPath | `--working`, `--staged` | `git config --get core.hooksPath` is not `.githooks` |
| `check --pre-push` | `--pre-push` | When `autonomy.enabled` and not `unlocked`: blocks pushes to `autonomy.base`, tags, deletions, non-fast-forward updates, and non-`<branch_prefix>*` pushes when `state.auto`; see [autonomy.md](autonomy.md) |

### 2.7 Output

One line per finding, then a summary. Exit 1 when any finding is not allowed.

```text
src/app/core/x.py:12: [noqa] x = 1  # noqa
pyproject.toml: [protected] modified while locked
2 findings (0 allowed)
```

### 2.8 Lock

| Command | POSIX | Windows |
| :--- | :--- | :--- |
| `lock` | `os.chmod(p, mode & ~0o222)` (keeps the exec bit on hooks) | `os.chmod(p, stat.S_IREAD)` |
| `unlock` (human only) | `os.chmod(p, mode \| 0o200)` | `os.chmod(p, stat.S_IREAD \| stat.S_IWRITE)` |

- `lock` re-stats every file afterwards. A file that is still writable → warning `filesystem ignores permissions`, plus the hints in §2.9.
- `lock` sets `unlocked: false` in the task state; `unlock` sets `unlocked: true`. `core/state.py` holds the minimal `state.json` load/save (a missing file means idle and locked); task-workflow extends it in S3.
- `lock` is idempotent. Globs that match nothing are skipped with a notice. Directories are not locked; new files in protected directories are caught by §2.5.
- `status` prints each protected file with `writable` and `expected`, plus the task phase.

### 2.9 Environment warnings (also shown by `doctor`)

- **WSL:** detected when `/proc/version` contains `microsoft` (case-insensitive). If the repo is under `/mnt/` and its mount options in `/proc/mounts` lack `metadata`, warn: add `[automount]` → `options = "metadata"` to `/etc/wsl.conf`, then run `wsl --shutdown`.
- **Root:** `os.geteuid() == 0` → warn that root ignores read-only permissions.

File paths for `/proc/*` are injectable for tests.

### 2.10 Glob semantics (`globs.py`)

Paths are `/`-separated and relative to the repo root. `*` matches within one segment, `**` matches zero or more segments, `?` matches one character. Matching is case-sensitive. Python 3.10 has no `glob.translate`, so `globs.py` translates patterns to regex itself.

## 3. Edge cases

- Renames: `--no-renames` reports them as delete + add, so protected detection sees both paths.
- A pattern inside a string literal (`"# noqa"`) is still flagged. Accepted false positive; use the allow list.
- A removed line containing a pattern is ignored.
- File names with spaces or Unicode: handled through `core.quotePath=false`.
- A protected file deleted from disk is skipped by `lock`.
- Windows: git cannot replace read-only files during checkout, pull or `copier update`. `status` prints the hint `run ai-guard unlock first`.
- `copier update` sequence: `unlock` → `copier update` → `verify` → commit → `lock`.
- POSIX: `.githooks/pre-commit` stays executable after `lock`.

## 4. File Touch Map

See front-matter `touch`.

## 5. Acceptance criteria

- **Given** an added line `x = 1  # noqa` in `src/a.py`, **when** `check --working` runs, **then** exit 1 with `[noqa]`.
- **Given** the same line in `docs/a.md`, **then** exit 0.
- **Given** an allow entry for `src/legacy/**` + `noqa`, **then** exit 0 and the finding is listed as allowed.
- **Given** only a removed `# noqa` line, **then** exit 0.
- **Given** a staged change to `pyproject.toml` while locked, **then** `check --staged` exits 1. After `unlock`, the protected check passes.
- **Given** a force-staged `.verify/REPORT.md`, **then** `check --staged` exits 1.
- **Given** `core.hooksPath` unset, **then** `check --working` exits 1.
- **Given** `lock`, **then** writing `pyproject.toml` raises `PermissionError` on Windows and Linux, and `.githooks/pre-commit` keeps its exec bit on POSIX.
- **Given** `unlock`, **then** the write succeeds.
- **Given** a repo without `HEAD` and locked protected files staged for the first commit, **then** the protected check passes.

## 6. Atomic TDD steps

1. `globs.py`: `*`, `**`, `?`, anchoring.
2. Unified diff parser, using fixture `.diff` files.
3. Pattern scan and allow list.
4. Protected-set expansion and change detection.
5. hooksPath and `.verify/` guards.
6. `state.py` minimal load/save; `lock` / `unlock` / `status` on a temporary directory.
7. Environment warnings with injected `/proc` files and euid.
8. CLI wiring.
