"""Unified diff parser, added-line pattern scanner, and allow-list evaluation."""

from __future__ import annotations

import os
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from ai_guard.core.gitutil import (
    ZERO_SHA,
    get_git_config,
    git_diff,
    has_head,
    is_ancestor,
    list_untracked_files,
)
from ai_guard.core.globs import match_any, match_glob, normalize_path
from ai_guard.core.policy import POLICY_FILENAME, AllowRule, Policy, PolicyError
from ai_guard.core.state import TaskState, load_state

DiffMode = Literal["working", "staged", "range"]
FileStatus = Literal["added", "modified", "deleted"]

_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_BINARY_SCAN_BYTES = 8000


@dataclass(frozen=True, slots=True)
class PatternRule:
    """Engine-owned pattern rule for added-line scanning."""

    id: str
    regex: re.Pattern[str]
    category: str


@dataclass(frozen=True, slots=True)
class AddedLine:
    """Single added line in a file diff."""

    line_no: int
    text: str


@dataclass(frozen=True, slots=True)
class FileDiff:
    """Parsed per-file diff summary."""

    path: str
    status: FileStatus
    is_binary: bool = False
    added_lines: tuple[AddedLine, ...] = ()


@dataclass(frozen=True, slots=True)
class Finding:
    """Guardrail check finding."""

    rule: str
    message: str
    path: str | None = None
    line_no: int | None = None
    allowed: bool = False
    allow_reason: str | None = None
    notice: bool = False
    hint: str | None = None


_CATEGORY_HINTS: dict[str, str] = {
    "lint-bypass": (
        "Remove the suppression and fix the underlying lint/type error "
        "(or ask a human to add an approved guardrail_allow entry in .blueprint.json)."
    ),
    "marker": (
        "Resolve the TODO/HACK now or track it in a spec/issue "
        "instead of leaving markers in source code."
    ),
    "test-weakening": (
        "Remove the skip/xfail/only marker and fix the test or implementation "
        "so the full suite runs."
    ),
    "coverage-bypass": (
        "Remove '# pragma: no cover' and cover the branch with tests "
        "(or ask a human to add a guardrail_allow entry in .blueprint.json "
        "or [tool.coverage.report] exclude_lines in pyproject.toml)."
    ),
}


PATTERNS: tuple[PatternRule, ...] = (
    PatternRule("noqa", re.compile(r"#\s*noqa\b"), "lint-bypass"),
    PatternRule("ruff-noqa", re.compile(r"#\s*ruff:\s*noqa\b"), "lint-bypass"),
    PatternRule("type-ignore", re.compile(r"#\s*type:\s*ignore"), "lint-bypass"),
    PatternRule("pyright-ignore", re.compile(r"#\s*pyright:\s*ignore"), "lint-bypass"),
    PatternRule("eslint-disable", re.compile(r"eslint-disable"), "lint-bypass"),
    PatternRule("ts-ignore", re.compile(r"@ts-(ignore|expect-error|nocheck)"), "lint-bypass"),
    PatternRule("biome-ignore", re.compile(r"biome-ignore"), "lint-bypass"),
    PatternRule("todo-hack", re.compile(r"\b(TODO|HACK):"), "marker"),
    PatternRule(
        "pytest-skip",
        re.compile(r"pytest\.mark\.(skip|xfail)|pytest\.(skip|xfail)\("),
        "test-weakening",
    ),
    PatternRule("unittest-skip", re.compile(r"unittest\.skip"), "test-weakening"),
    PatternRule("js-skip-only", re.compile(r"\.(skip|only)\("), "test-weakening"),
    PatternRule("pragma-no-cover", re.compile(r"#\s*pragma:\s*no\s+cover\b"), "coverage-bypass"),
    PatternRule(
        "csharp-pragma-disable",
        re.compile(r"#\s*pragma\s+warning\s+disable\b"),
        "lint-bypass",
    ),
    PatternRule(
        "csharp-suppress-message",
        re.compile(r"\[\s*(?:assembly\s*:\s*)?(?:[\w.]+\.)?SuppressMessage(?:Attribute)?\s*\("),
        "lint-bypass",
    ),
    PatternRule(
        "csharp-nullable-disable",
        re.compile(r"#\s*nullable\s+disable\b"),
        "lint-bypass",
    ),
    PatternRule(
        "csharp-resharper-disable",
        re.compile(r"//\s*ReSharper\s+disable\b"),
        "lint-bypass",
    ),
    PatternRule("csharp-nowarn", re.compile(r"<NoWarn\b"), "lint-bypass"),
    PatternRule(
        "csharp-test-skip",
        re.compile(
            r'\[\s*(?:[\w.]+\.)?(?:Fact|Theory|SkippableFact|SkippableTheory|Test|TestCase|TestMethod|DataTestMethod)\s*\([^]]*\bSkip\s*=|^\s*Skip\s*=\s*"'
        ),
        "test-weakening",
    ),
    PatternRule(
        "csharp-test-ignore",
        re.compile(r"\[\s*(?:[^]\n]*,\s*)?(?:[\w.]+\.)?Ignore(?:Attribute)?\s*(?:\(|\]|,)"),
        "test-weakening",
    ),
)

PATTERN_IDS: frozenset[str] = frozenset(pattern.id for pattern in PATTERNS)


def validate_allow_rules(allow_rules: Sequence[AllowRule]) -> None:
    """Raise PolicyError if any allow rule references an unknown pattern id."""
    for rule in allow_rules:
        if rule.pattern not in PATTERN_IDS:
            raise PolicyError(
                f"guardrail_allow: unknown pattern id {rule.pattern!r}"
            )


def _unquote_c_string(text: str) -> str:
    """Unquote the leading C-style quoted string in a git diff header."""
    out: list[str] = []
    i = 1
    length = len(text)
    escapes = {
        '"': '"',
        "\\": "\\",
        "t": "\t",
        "n": "\n",
        "r": "\r",
    }
    while i < length:
        ch = text[i]
        if ch == '"':
            break
        if ch == "\\" and i + 1 < length:
            nxt = text[i + 1]
            if nxt in escapes:
                out.append(escapes[nxt])
                i += 2
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def _strip_diff_prefix(path: str, prefix: str) -> str:
    if path.startswith(prefix):
        return path[len(prefix) :]
    return path


def _parse_diff_git_path(rest: str) -> str:
    """Extract the normalized repo-relative path from `diff --git <rest>`."""
    if rest.startswith('"'):
        raw_path = _unquote_c_string(rest)
        return normalize_path(_strip_diff_prefix(raw_path, "a/"))

    if len(rest) >= 5 and (len(rest) - 5) % 2 == 0:
        path_len = (len(rest) - 5) // 2
        if (
            rest[:2] == "a/"
            and rest[2 + path_len : 5 + path_len] == " b/"
            and rest[2 : 2 + path_len] == rest[5 + path_len :]
        ):
            return normalize_path(rest[2 : 2 + path_len])

    if " b/" in rest:
        return normalize_path(rest.split(" b/", 1)[1])
    return normalize_path(_strip_diff_prefix(rest, "a/"))


def _split_git_lines(text: str) -> list[str]:
    """Split text strictly on LF and strip one trailing CR per line."""
    if not text:
        return []
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    return [line[:-1] if line.endswith("\r") else line for line in lines]


@dataclass(slots=True)
class _MutableFileDiff:
    path: str
    status: FileStatus = "modified"
    is_binary: bool = False
    added_lines: list[AddedLine] | None = None

    def freeze(self) -> FileDiff:
        return FileDiff(
            path=self.path,
            status=self.status,
            is_binary=self.is_binary,
            added_lines=tuple(self.added_lines or ()),
        )


def parse_unified_diff(diff_text: str) -> tuple[FileDiff, ...]:
    """Parse git unified diff output into per-file FileDiff records."""
    lines = _split_git_lines(diff_text)
    if not lines:
        return ()

    results: list[FileDiff] = []
    current: _MutableFileDiff | None = None
    in_hunk = False
    new_line_no = 0
    remaining_old = 0
    remaining_new = 0

    def flush_current() -> None:
        nonlocal current
        if current is not None:
            results.append(current.freeze())
            current = None

    for line in lines:
        if line.startswith("diff --git "):
            flush_current()
            current = _MutableFileDiff(
                path=_parse_diff_git_path(line[len("diff --git ") :]),
                added_lines=[],
            )
            in_hunk = False
            new_line_no = 0
            remaining_old = 0
            remaining_new = 0
            continue

        if current is not None and current.is_binary:
            continue

        hunk_match = _HUNK_RE.match(line)
        if hunk_match is not None:
            old_count = int(hunk_match.group(2)) if hunk_match.group(2) is not None else 1
            new_line_no = int(hunk_match.group(3))
            new_count = int(hunk_match.group(4)) if hunk_match.group(4) is not None else 1
            remaining_old = old_count
            remaining_new = new_count
            in_hunk = remaining_old > 0 or remaining_new > 0
            continue

        if not in_hunk:
            if line.startswith("new file mode "):
                if current is not None:
                    current.status = "added"
            elif line.startswith("deleted file mode "):
                if current is not None:
                    current.status = "deleted"
            elif line.startswith("Binary files ") or line == "GIT binary patch":
                if current is not None:
                    current.is_binary = True
            elif line == "--- /dev/null":
                if current is not None:
                    current.status = "added"
            elif line == "+++ /dev/null":
                if current is not None:
                    current.status = "deleted"
            elif line.startswith("--- "):
                header_path = line[4:]
                if header_path != "/dev/null" and current is None:
                    current = _MutableFileDiff(
                        path=normalize_path(_strip_diff_prefix(header_path, "a/")),
                        added_lines=[],
                    )
            elif line.startswith("+++ "):
                header_path = line[4:]
                if header_path != "/dev/null":
                    norm = normalize_path(_strip_diff_prefix(header_path, "b/"))
                    if current is None:
                        current = _MutableFileDiff(path=norm, added_lines=[])
                    elif not current.path:
                        current.path = norm
            continue

        if line.startswith("+"):
            if current is not None and current.added_lines is not None:
                current.added_lines.append(AddedLine(line_no=new_line_no, text=line[1:]))
            new_line_no += 1
            remaining_new -= 1
        elif line.startswith("-"):
            remaining_old -= 1
        elif line.startswith(" "):
            new_line_no += 1
            remaining_old -= 1
            remaining_new -= 1
        elif line.startswith("\\"):
            continue

        if remaining_old <= 0 and remaining_new <= 0:
            in_hunk = False

    flush_current()
    return tuple(results)


def _read_untracked_file_diff(repo_root: Path, rel_path: str) -> FileDiff | None:
    """Read an untracked working-tree file as a fully added FileDiff."""
    norm = normalize_path(rel_path)
    full_path = repo_root / norm
    if not full_path.is_file():
        return None
    raw = full_path.read_bytes()
    if b"\x00" in raw[:_BINARY_SCAN_BYTES]:
        return FileDiff(path=norm, status="added", is_binary=True, added_lines=())
    text = raw.decode("utf-8", errors="replace")
    lines = _split_git_lines(text)
    added_lines = tuple(
        AddedLine(line_no=idx, text=line) for idx, line in enumerate(lines, start=1)
    )
    return FileDiff(
        path=norm,
        status="added",
        is_binary=False,
        added_lines=added_lines,
    )


def collect_diff_files(
    repo_root: Path,
    *,
    mode: DiffMode,
    diff_range: str | None = None,
) -> tuple[FileDiff, ...]:
    """Collect parsed FileDiff entries for working, staged, or range mode."""
    diff_text = git_diff(repo_root, mode=mode, diff_range=diff_range)
    diffs = list(parse_unified_diff(diff_text))
    if mode != "working":
        return tuple(diffs)

    seen = {fd.path for fd in diffs}
    for rel_path in list_untracked_files(repo_root):
        norm = normalize_path(rel_path)
        if norm in seen:
            continue
        untracked = _read_untracked_file_diff(repo_root, norm)
        if untracked is not None:
            diffs.append(untracked)
            seen.add(norm)
    return tuple(diffs)


def scan_file_diffs(
    file_diffs: Sequence[FileDiff],
    *,
    source_dirs: Sequence[str],
    allow_rules: Sequence[AllowRule] = (),
) -> tuple[Finding, ...]:
    """Scan added lines in source_dirs against PATTERNS and apply allow_rules."""
    validate_allow_rules(allow_rules)
    findings: list[Finding] = []
    for fd in file_diffs:
        if fd.is_binary or not fd.added_lines or not match_any(fd.path, source_dirs):
            continue
        for added in fd.added_lines:
            for pattern in PATTERNS:
                if pattern.regex.search(added.text) is None:
                    continue
                matched_allow = next(
                    (
                        rule
                        for rule in allow_rules
                        if rule.pattern == pattern.id and match_glob(fd.path, rule.path)
                    ),
                    None,
                )
                findings.append(
                    Finding(
                        rule=pattern.id,
                        message=added.text,
                        path=fd.path,
                        line_no=added.line_no,
                        allowed=matched_allow is not None,
                        allow_reason=(
                            matched_allow.reason if matched_allow is not None else None
                        ),
                        hint=_CATEGORY_HINTS.get(pattern.category),
                    )
                )
    return tuple(findings)


def scan_repo(
    repo_root: Path,
    policy: Policy,
    *,
    mode: DiffMode,
    diff_range: str | None = None,
) -> tuple[Finding, ...]:
    """Collect diffs for repo_root and scan them with policy rules."""
    file_diffs = collect_diff_files(repo_root, mode=mode, diff_range=diff_range)
    return scan_file_diffs(
        file_diffs,
        source_dirs=policy.source_dirs,
        allow_rules=policy.guardrail_allow,
    )


def get_adapter_protected_paths(
    policy: Policy,
    extra_protected: Sequence[str] = (),
) -> tuple[str, ...]:
    """Return deduplicated normalized owned paths for enabled harnesses plus extra_protected."""
    from ai_guard.adapters import enabled_owned_paths

    ordered: list[str] = []
    seen: set[str] = set()
    for raw in (*enabled_owned_paths(policy.harnesses), *extra_protected):
        norm = normalize_path(raw)
        if norm and norm not in seen:
            ordered.append(norm)
            seen.add(norm)
    return tuple(ordered)


def get_protected_patterns(
    policy: Policy,
    *,
    extra_protected: Sequence[str] = (),
) -> tuple[str, ...]:
    """Return deduplicated normalized protected patterns from policy and adapters."""
    ordered: list[str] = []
    seen: set[str] = set()
    implicit: tuple[str, ...] = (
        (POLICY_FILENAME, policy.clean_code.vulture.whitelist)
        if policy.clean_code.vulture.whitelist
        else (POLICY_FILENAME,)
    )
    for raw in (*policy.protected_files, *extra_protected, *implicit):
        norm = normalize_path(raw)
        if norm and norm not in seen:
            ordered.append(norm)
            seen.add(norm)
    return tuple(ordered)


def _static_prefix_dir(repo_root: Path, pattern: str) -> Path:
    """Return the deepest static directory prefix before any wildcard segment."""
    prefix_parts: list[str] = []
    for segment in pattern.split("/"):
        if "*" in segment or "?" in segment:
            break
        if segment:
            prefix_parts.append(segment)
    return repo_root.joinpath(*prefix_parts) if prefix_parts else repo_root


def expand_protected_files(
    repo_root: Path,
    patterns: Sequence[str],
    *,
    extra_files: Sequence[str] = (),
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Expand protected globs to existing regular files and report unmatched patterns."""
    matched: set[str] = set()
    unmatched: list[str] = []
    seen_patterns: set[str] = set()

    for raw in patterns:
        norm = normalize_path(raw)
        if not norm or norm in seen_patterns:
            continue
        seen_patterns.add(norm)

        if "*" not in norm and "?" not in norm:
            candidate = repo_root / norm
            if candidate.is_file() and not candidate.is_symlink():
                matched.add(norm)
            else:
                unmatched.append(norm)
            continue

        prefix_dir = _static_prefix_dir(repo_root, norm)
        if not prefix_dir.is_dir() or prefix_dir.is_symlink():
            unmatched.append(norm)
            continue

        pattern_matched = False
        for dirpath, dirnames, filenames in os.walk(
            prefix_dir, topdown=True, followlinks=False
        ):
            current_dir = Path(dirpath)
            dirnames[:] = [
                d
                for d in dirnames
                if not (current_dir == repo_root and d == ".git")
                and not (current_dir / d).is_symlink()
            ]
            for filename in filenames:
                full = current_dir / filename
                if full.is_symlink() or not full.is_file():
                    continue
                rel = normalize_path(full.relative_to(repo_root).as_posix())
                if match_glob(rel, norm):
                    matched.add(rel)
                    pattern_matched = True

        if not pattern_matched:
            unmatched.append(norm)

    for raw in extra_files:
        norm = normalize_path(raw)
        if not norm:
            continue
        candidate = repo_root / norm
        if candidate.is_file() and not candidate.is_symlink():
            matched.add(norm)

    return tuple(sorted(matched)), tuple(unmatched)


def check_protected_files(
    file_diffs: Sequence[FileDiff],
    protected_patterns: Sequence[str],
    *,
    mode: DiffMode,
    unlocked: bool,
    repo_has_head: bool,
    extra_protected: Sequence[str] = (),
) -> tuple[Finding, ...]:
    """Check diff entries against the protected set for the active mode."""
    if mode in ("working", "staged") and (not repo_has_head or unlocked):
        return ()

    exact_extra = {normalize_path(p) for p in extra_protected if normalize_path(p)}
    all_patterns: list[str] = []
    seen: set[str] = set()
    for raw in (*protected_patterns, POLICY_FILENAME):
        norm = normalize_path(raw)
        if norm and norm not in seen:
            all_patterns.append(norm)
            seen.add(norm)

    findings: list[Finding] = []
    for fd in file_diffs:
        if fd.path in exact_extra or match_any(fd.path, all_patterns):
            if mode == "range":
                findings.append(
                    Finding(
                        rule="protected",
                        message=fd.status,
                        path=fd.path,
                        notice=True,
                    )
                )
            else:
                findings.append(
                    Finding(
                        rule="protected",
                        message=f"{fd.status} while locked",
                        path=fd.path,
                        hint=(
                            f"Revert {fd.path} (git checkout -- {fd.path}), or ask a human "
                            "to run 'ai-guard unlock' before editing protected config."
                        ),
                    )
                )
    return tuple(findings)


def check_verify_staged(file_diffs: Sequence[FileDiff]) -> tuple[Finding, ...]:
    """Flag any added or modified file staged under .verify/."""
    findings: list[Finding] = []
    for fd in file_diffs:
        if fd.status != "deleted" and match_glob(fd.path, ".verify/**"):
            findings.append(
                Finding(
                    rule="verify-staged",
                    message=".verify/ files must not be staged",
                    path=fd.path,
                    hint="Unstage .verify/ files with 'git reset HEAD -- .verify' (keep .verify/ in .gitignore).",
                )
            )
    return tuple(findings)


def check_hooks_path(
    repo_root: Path,
    *,
    expected: str = ".githooks",
) -> tuple[Finding, ...]:
    """Verify git config core.hooksPath matches the expected hook directory."""
    actual = get_git_config(repo_root, "core.hooksPath")
    hint = f"Run 'git config core.hooksPath {expected}' from the repository root."
    if actual is None:
        return (
            Finding(
                rule="hooks-path",
                message=f"core.hooksPath is not set (expected {expected!r})",
                hint=hint,
            ),
        )
    if actual != expected:
        return (
            Finding(
                rule="hooks-path",
                message=f"core.hooksPath is {actual!r} (expected {expected!r})",
                hint=hint,
            ),
        )
    return ()


def check_repo(
    repo_root: Path,
    policy: Policy,
    *,
    mode: DiffMode,
    diff_range: str | None = None,
    unlocked: bool | None = None,
    extra_protected: Sequence[str] = (),
) -> tuple[Finding, ...]:
    """Run all guardrail checks for working, staged, or range mode."""
    file_diffs = collect_diff_files(repo_root, mode=mode, diff_range=diff_range)
    findings: list[Finding] = list(
        scan_file_diffs(
            file_diffs,
            source_dirs=policy.source_dirs,
            allow_rules=policy.guardrail_allow,
        )
    )

    is_unlocked = (
        load_state(repo_root).unlocked
        if (unlocked is None and mode in ("working", "staged"))
        else bool(unlocked)
    )
    repo_has_head = has_head(repo_root) if mode in ("working", "staged") else True

    adapter_extra = get_adapter_protected_paths(policy, extra_protected)
    findings.extend(
        check_protected_files(
            file_diffs,
            get_protected_patterns(policy, extra_protected=extra_protected),
            mode=mode,
            unlocked=is_unlocked,
            repo_has_head=repo_has_head,
            extra_protected=adapter_extra,
        )
    )

    if mode == "staged":
        findings.extend(check_verify_staged(file_diffs))

    if mode in ("working", "staged"):
        findings.extend(check_hooks_path(repo_root))

    return tuple(findings)


@dataclass(frozen=True, slots=True)
class PrePushRefUpdate:
    """Single ref update line parsed from git pre-push stdin."""

    local_ref: str
    local_sha: str
    remote_ref: str
    remote_sha: str


def check_pre_push(
    repo_root: Path,
    policy: Policy,
    stdin_text: str,
    *,
    remote_name: str | None = None,
    remote_url: str | None = None,
    state: TaskState | None = None,
) -> tuple[Finding, ...]:
    """Validate git pre-push ref updates when autonomous mode is enabled."""
    _ = remote_name, remote_url
    if not policy.autonomy.enabled:
        return ()

    active_state = load_state(repo_root) if state is None else state
    if active_state.unlocked:
        return (
            Finding(
                rule="pre-push",
                message="pre-push guardrails bypassed because repository is unlocked for human maintenance/release",
                notice=True,
            ),
        )

    base_ref = f"refs/heads/{policy.autonomy.base}"
    prefix_ref = f"refs/heads/{policy.autonomy.branch_prefix}"
    findings: list[Finding] = []

    for raw_line in stdin_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) != 4:
            findings.append(
                Finding(
                    rule="pre-push-format",
                    message=f"malformed pre-push line: {line!r}",
                    hint="Pass git pre-push stdin lines '<local_ref> <local_sha> <remote_ref> <remote_sha>'.",
                )
            )
            continue

        update = PrePushRefUpdate(*parts)
        if update.local_sha == ZERO_SHA or update.local_ref == "(delete)":
            findings.append(
                Finding(
                    rule="pre-push-delete",
                    message=f"remote deletion of {update.remote_ref} is blocked",
                    path=update.remote_ref,
                    hint="Ask a human to run 'ai-guard unlock' before deleting remote refs, then run 'ai-guard lock'.",
                )
            )
            continue

        if update.remote_ref.startswith("refs/tags/") or update.local_ref.startswith("refs/tags/"):
            findings.append(
                Finding(
                    rule="pre-push-tag",
                    message=f"tag push ({update.remote_ref}) is blocked",
                    path=update.remote_ref,
                    hint="Ask a human to run 'ai-guard unlock' before pushing release tags, then run 'ai-guard lock'.",
                )
            )
            continue

        is_base = update.remote_ref == base_ref
        if is_base:
            findings.append(
                Finding(
                    rule="pre-push-base",
                    message=f"direct push to base branch {policy.autonomy.base!r} ({update.remote_ref}) is blocked",
                    path=update.remote_ref,
                    hint=(
                        f"Push a '{policy.autonomy.branch_prefix}<task_id>' branch via "
                        "'ai-guard auto ship' and merge by PR (or run 'ai-guard unlock' for human maintenance)."
                    ),
                )
            )

        if update.remote_sha != ZERO_SHA and not is_ancestor(
            repo_root, update.remote_sha, update.local_sha
        ):
            findings.append(
                Finding(
                    rule="pre-push-force",
                    message=(
                        f"non-fast-forward push to {update.remote_ref} "
                        f"({update.remote_sha[:12]} -> {update.local_sha[:12]}) is blocked"
                    ),
                    path=update.remote_ref,
                    hint=(
                        "Rebase cleanly and push via 'ai-guard auto ship' without force-pushing "
                        "(or ask a human to run 'ai-guard unlock')."
                    ),
                )
            )

        if (
            active_state.auto
            and not is_base
            and update.remote_ref.startswith("refs/heads/")
            and not update.remote_ref.startswith(prefix_ref)
        ):
            findings.append(
                Finding(
                    rule="pre-push-prefix",
                    message=(
                        f"autonomous push to {update.remote_ref} must use prefix {prefix_ref!r}"
                    ),
                    path=update.remote_ref,
                    hint=(
                        f"Run 'ai-guard auto ship' from the managed "
                        f"'{policy.autonomy.branch_prefix}<task_id>' worktree."
                    ),
                )
            )

    return tuple(findings)


def has_blocking_findings(findings: Sequence[Finding]) -> bool:
    """Return True if at least one finding is neither allowed nor a notice."""
    return any(not finding.allowed and not finding.notice for finding in findings)


def format_finding(finding: Finding) -> str:
    """Format a single Finding for CLI output."""
    if finding.path is not None and finding.line_no is not None:
        prefix = f"{finding.path}:{finding.line_no}: "
    elif finding.path is not None:
        prefix = f"{finding.path}: "
    else:
        prefix = ""

    if finding.notice:
        tag = " (notice)"
    elif finding.allowed and finding.allow_reason:
        tag = f" (allowed: {finding.allow_reason})"
    elif finding.allowed:
        tag = " (allowed)"
    else:
        tag = ""

    line = f"{prefix}[{finding.rule}]{tag} {finding.message}"
    if finding.hint and not finding.allowed and not finding.notice:
        return f"{line}\n  fix: {finding.hint}"
    return line


def format_findings(findings: Sequence[Finding]) -> str:
    """Format all findings plus the summary line."""
    lines = [format_finding(finding) for finding in findings]
    notice_count = sum(1 for finding in findings if finding.notice)
    finding_total = len(findings) - notice_count
    allowed_count = sum(
        1 for finding in findings if finding.allowed and not finding.notice
    )
    noun = "finding" if finding_total == 1 else "findings"
    if notice_count:
        notice_noun = "notice" if notice_count == 1 else "notices"
        lines.append(
            f"{finding_total} {noun} ({allowed_count} allowed, {notice_count} {notice_noun})"
        )
    else:
        lines.append(f"{finding_total} {noun} ({allowed_count} allowed)")
    return "\n".join(lines)
