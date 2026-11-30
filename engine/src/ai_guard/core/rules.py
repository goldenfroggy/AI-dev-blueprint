"""Rule evaluation for canonical PreEdit, PreShell, PostEdit, and Stop events."""

from __future__ import annotations

import re
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from ai_guard.core.events import Decision, Event
from ai_guard.core.globs import match_any, match_glob, normalize_path
from ai_guard.core.policy import Policy

if TYPE_CHECKING:
    from ai_guard.core.guardrails import FileDiff

_BINARY_SCAN_BYTES = 8000
_SEGMENT_SEP = r"(?:^|[;&|]\s*)"
_GIT_PREFIX = r"git(?:\.exe)?\b(?:\s+(?:-[Cc]\s+\S+|-\S+|--\S+))*"

_BYPASS_NO_VERIFY_RE = re.compile(
    rf"{_SEGMENT_SEP}{_GIT_PREFIX}\s+commit\b[^;&|]*\s(?:--no-verify(?=\s|$)|-(?!-)[A-Za-z]*n[A-Za-z]*(?=\s|$))",
    re.IGNORECASE,
)
_BYPASS_GIT_C_HOOKS_RE = re.compile(
    rf"{_SEGMENT_SEP}git(?:\.exe)?\b[^;&|]*\s-c\s+['\"]?core\.hooksPath(?:=|\s|['\"]|$)",
    re.IGNORECASE,
)
_BYPASS_GIT_CONFIG_HOOKS_RE = re.compile(
    rf"{_SEGMENT_SEP}{_GIT_PREFIX}\s+config\b([^;&|]*)",
    re.IGNORECASE,
)
_HOOKS_PATH_TOKEN_RE = re.compile(r"\bcore\.hooksPath\b", re.IGNORECASE)
_READ_ONLY_CONFIG_FLAGS = frozenset({"--get", "--get-all", "--get-regexp", "-l", "--list"})

_MUTATE_WORD_RE = re.compile(
    r"\b(chmod|attrib|icacls|IsReadOnly|Set-ItemProperty|rm|del|Remove-Item|mv|Move-Item|cp|Copy-Item|tee|Set-Content|Out-File|Add-Content)\b",
    re.IGNORECASE,
)
_SED_INPLACE_RE = re.compile(r"\bsed\b[^;&|]*(?:\s-[A-Za-z]*i\b|\s--in-place\b)", re.IGNORECASE)
_REDIR_RE = re.compile(r"(?<!-)(?:>>|>)")

_HUMAN_ONLY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("ai-guard unlock", re.compile(rf"{_SEGMENT_SEP}ai-guard(?:\.exe)?\s+unlock\b", re.IGNORECASE)),
    (
        "ai-guard task start",
        re.compile(rf"{_SEGMENT_SEP}ai-guard(?:\.exe)?\s+task\s+start\b", re.IGNORECASE),
    ),
    (
        "ai-guard task done",
        re.compile(rf"{_SEGMENT_SEP}ai-guard(?:\.exe)?\s+task\s+done\b", re.IGNORECASE),
    ),
    ("git commit", re.compile(rf"{_SEGMENT_SEP}{_GIT_PREFIX}\s+commit\b", re.IGNORECASE)),
    ("git push", re.compile(rf"{_SEGMENT_SEP}{_GIT_PREFIX}\s+push\b", re.IGNORECASE)),
)

_TOKEN_SPLIT_RE = re.compile(r"""[\s"'=<>|;&(),]+""")
_WINDOWS_DRIVE_PREFIX_RE = re.compile(r"^[A-Za-z]:/")


def _default_warn(message: str) -> None:
    print(message, file=sys.stderr)


def _resolve_extra_protected(
    policy: Policy,
    extra_protected: Sequence[str] | None,
) -> tuple[str, ...]:
    if extra_protected is not None:
        return tuple(extra_protected)
    from ai_guard.adapters import enabled_owned_paths

    return enabled_owned_paths(policy.harnesses)


def _relativize_for_repo(repo_root: Path, raw_path: str) -> str | None:
    """Normalize raw_path relative to repo_root, returning None if outside."""
    norm = normalize_path(raw_path.strip())
    if not norm:
        return None
    resolved_root = repo_root.resolve()
    candidate = Path(raw_path)
    if not candidate.is_absolute():
        candidate = resolved_root / norm
    resolved = candidate.resolve(strict=False)
    try:
        rel = resolved.relative_to(resolved_root).as_posix()
    except ValueError:
        return None
    rel_norm = normalize_path(rel)
    if not rel_norm or rel_norm == ".":
        return None
    return rel_norm


def _is_bypass_command(cmd: str) -> str | None:
    if _BYPASS_NO_VERIFY_RE.search(cmd) is not None:
        return (
            "Bypassing git hooks (--no-verify/-n) is forbidden; "
            "run 'ai-guard verify' until green and commit normally with 'git commit'."
        )
    if _BYPASS_GIT_C_HOOKS_RE.search(cmd) is not None:
        return (
            "Modifying git core.hooksPath is forbidden; keep core.hooksPath set to "
            "'.githooks' (run 'git config core.hooksPath .githooks' if misconfigured)."
        )
    for match in _BYPASS_GIT_CONFIG_HOOKS_RE.finditer(cmd):
        tail = match.group(1)
        if _HOOKS_PATH_TOKEN_RE.search(tail) is None:
            continue
        tokens = [tok for tok in tail.split() if tok]
        is_readonly = False
        if any(tok.lower() in _READ_ONLY_CONFIG_FLAGS for tok in tokens):
            non_flag = [tok for tok in tokens if not tok.startswith("-")]
            if len(non_flag) == 1 and non_flag[0].lower() == "core.hookspath":
                is_readonly = True
        if not is_readonly:
            return (
                "Modifying git core.hooksPath is forbidden; keep core.hooksPath set to "
                "'.githooks' (run 'git config core.hooksPath .githooks' if misconfigured)."
            )
    return None


def _has_mutating_token(cmd: str) -> bool:
    return (
        _MUTATE_WORD_RE.search(cmd) is not None
        or _SED_INPLACE_RE.search(cmd) is not None
        or _REDIR_RE.search(cmd) is not None
    )


def _static_glob_prefix(pattern: str) -> str | None:
    if "*" not in pattern and "?" not in pattern:
        return None
    parts: list[str] = []
    for segment in pattern.split("/"):
        if "*" in segment or "?" in segment:
            break
        if segment:
            parts.append(segment)
    return "/".join(parts) if parts else None


def _strip_repo_prefix(token: str, root_variants: Sequence[str]) -> str:
    lowered = token.casefold()
    for root in root_variants:
        if lowered == root:
            return ""
        prefix = f"{root}/"
        if lowered.startswith(prefix):
            return token[len(prefix) :]
    return token


def _find_tampered_target(
    cmd: str,
    repo_root: str,
    protected_patterns: Sequence[str],
    exact_extra: set[str],
) -> str | None:
    norm_cmd = cmd.replace("\\", "/")
    root_variants: list[str] = []
    norm_root = normalize_path(repo_root.strip()).rstrip("/")
    if norm_root:
        root_variants.append(norm_root.casefold())
    if repo_root.strip():
        try:
            resolved = normalize_path(str(Path(repo_root).resolve(strict=False))).rstrip("/")
            if resolved and resolved.casefold() not in root_variants:
                root_variants.append(resolved.casefold())
        except OSError:
            pass

    glob_prefixes = {
        prefix
        for pattern in protected_patterns
        if (prefix := _static_glob_prefix(pattern)) is not None
    }

    for raw_tok in _TOKEN_SPLIT_RE.split(norm_cmd):
        if not raw_tok:
            continue
        cleaned = _strip_repo_prefix(raw_tok, root_variants)
        cleaned = normalize_path(cleaned).rstrip("/")
        if not cleaned or _WINDOWS_DRIVE_PREFIX_RE.match(cleaned):
            continue
        lowered = cleaned.casefold()
        if (
            lowered == ".verify"
            or lowered.startswith(".verify/")
            or lowered == ".git/ai-guard"
            or lowered.startswith(".git/ai-guard/")
        ):
            return cleaned
        if (
            cleaned in exact_extra
            or match_any(cleaned, protected_patterns)
            or cleaned in glob_prefixes
        ):
            return cleaned
    return None


def evaluate_pre_edit(
    event: Event,
    policy: Policy,
    *,
    extra_protected: Sequence[str] = (),
) -> Decision:
    """Evaluate PreEdit rules across all target paths in event."""
    if not event.paths:
        return Decision("neutral")

    from ai_guard.core.spec_gate import load_spec, pre_edit_decision
    from ai_guard.core.state import load_state

    repo_root = Path(event.repo_root)
    state = load_state(repo_root)
    spec = (
        load_spec(repo_root, state.spec)
        if state.phase == "execute" and state.tier == 2 and state.spec
        else None
    )

    for raw_path in event.paths:
        rel_path = _relativize_for_repo(repo_root, raw_path)
        if rel_path is None:
            continue
        path_exists = (repo_root / rel_path).exists()
        res = pre_edit_decision(
            policy,
            state,
            spec,
            rel_path,
            path_exists=path_exists,
            extra_protected=extra_protected,
        )
        if res.action == "deny":
            return Decision("deny", res.reason)

    return Decision("neutral")


def evaluate_pre_shell(
    event: Event,
    policy: Policy,
    *,
    extra_protected: Sequence[str] = (),
) -> Decision:
    """Evaluate PreShell rules in priority order: Bypass -> Tamper -> Project -> Human-only."""
    if not event.command:
        return Decision("neutral")

    cmd = " ".join(event.command.split())
    if not cmd:
        return Decision("neutral")

    bypass_reason = _is_bypass_command(cmd)
    if bypass_reason is not None:
        return Decision("deny", bypass_reason)

    if _has_mutating_token(cmd):
        from ai_guard.core.guardrails import get_protected_patterns

        protected_patterns = get_protected_patterns(policy, extra_protected=extra_protected)
        exact_extra = {normalize_path(p) for p in extra_protected if normalize_path(p)}
        tamper_target = _find_tampered_target(
            cmd, event.repo_root, protected_patterns, exact_extra
        )
        if tamper_target is not None:
            lowered = tamper_target.casefold()
            if lowered.startswith(".verify") or lowered.startswith(".git/ai-guard"):
                return Decision(
                    "deny",
                    "Direct mutation of engine-managed paths (.verify/ or .git/ai-guard) "
                    "is forbidden; use 'ai-guard verify', 'ai-guard task *', or 'ai-guard status' instead.",
                )
            return Decision(
                "deny",
                f"Direct mutation of protected path ({tamper_target}) via shell is forbidden; "
                "ask a human to run 'ai-guard unlock', make the change safely, then run 'ai-guard lock'.",
            )

    for pattern in policy.deny_extra:
        if re.search(pattern, cmd) is not None:
            return Decision(
                "deny",
                f"Command matches project deny_extra rule ({pattern!r}); use an allowed command "
                "or ask a human to update 'deny_extra' in .blueprint.json after 'ai-guard unlock'.",
            )

    for label, pattern in _HUMAN_ONLY_PATTERNS:
        if pattern.search(cmd) is not None:
            return Decision(
                "ask",
                f"Human-only command ({label}); ask the human to review and approve or run it directly.",
            )

    return Decision("neutral")


def _read_untracked_diff(repo_root: Path, rel_path: str) -> FileDiff | None:
    from ai_guard.core.guardrails import AddedLine, FileDiff

    full_path = repo_root / rel_path
    if not full_path.is_file():
        return None
    raw = full_path.read_bytes()
    if b"\x00" in raw[:_BINARY_SCAN_BYTES]:
        return FileDiff(path=rel_path, status="added", is_binary=True, added_lines=())
    text = raw.decode("utf-8", errors="replace")
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    added = tuple(
        AddedLine(line_no=idx, text=line[:-1] if line.endswith("\r") else line)
        for idx, line in enumerate(lines, start=1)
    )
    return FileDiff(path=rel_path, status="added", is_binary=False, added_lines=added)


def evaluate_post_edit(event: Event, policy: Policy) -> Decision:
    """Scan added lines for edited paths in source_dirs."""
    if not event.paths:
        return Decision("neutral")

    repo_root = Path(event.repo_root)
    target_paths: list[str] = []
    seen: set[str] = set()
    for raw_path in event.paths:
        rel = _relativize_for_repo(repo_root, raw_path)
        if rel is None or rel in seen or not match_any(rel, policy.source_dirs):
            continue
        target_paths.append(rel)
        seen.add(rel)

    if not target_paths:
        return Decision("neutral")

    from ai_guard.core.gitutil import EMPTY_TREE_SHA, has_head, run_git
    from ai_guard.core.guardrails import (
        format_finding,
        has_blocking_findings,
        parse_unified_diff,
        scan_file_diffs,
    )

    base = "HEAD" if has_head(repo_root) else EMPTY_TREE_SHA
    diff_result = run_git(
        ["diff", "--no-color", "--no-ext-diff", "--no-renames", "-U0", base, "--", *target_paths],
        cwd=repo_root,
    )
    diffs = list(parse_unified_diff(diff_result.stdout))
    seen_diffs = {fd.path for fd in diffs}
    missing = [path for path in target_paths if path not in seen_diffs]
    if missing:
        untracked_res = run_git(
            ["ls-files", "--others", "--exclude-standard", "-z", "--", *missing],
            cwd=repo_root,
        )
        for entry in untracked_res.stdout.split("\0"):
            if not entry:
                continue
            norm = normalize_path(entry)
            if norm not in seen_diffs:
                untracked_diff = _read_untracked_diff(repo_root, norm)
                if untracked_diff is not None:
                    diffs.append(untracked_diff)
                    seen_diffs.add(norm)

    if not diffs:
        return Decision("neutral")

    findings = scan_file_diffs(
        diffs,
        source_dirs=policy.source_dirs,
        allow_rules=policy.guardrail_allow,
    )
    blocking = [f for f in findings if not f.allowed and not f.notice]
    if has_blocking_findings(blocking):
        reason = "\n".join(format_finding(f) for f in blocking)
        return Decision("deny", reason)
    return Decision("neutral")


def evaluate_stop(
    event: Event,
    *,
    warn: Callable[[str], None] | None = None,
) -> Decision:
    """Block finishing the execute phase until REPORT.md matches current fingerprint."""
    from ai_guard.core.fingerprint import compute_tree_fingerprint
    from ai_guard.core.frontmatter import FrontmatterError
    from ai_guard.core.state import load_state
    from ai_guard.core.verify import read_report, report_path

    repo_root = Path(event.repo_root)
    state = load_state(repo_root)
    if state.phase != "execute":
        return Decision("neutral")

    report_ok = False
    if report_path(repo_root).is_file():
        try:
            report = read_report(repo_root)
            fp = compute_tree_fingerprint(repo_root)
            report_ok = report.head == fp.head and report.fingerprint == fp.fingerprint
        except FrontmatterError:
            report_ok = False

    if report_ok:
        return Decision("neutral")

    if event.loop_guard:
        emit_warn = _default_warn if warn is None else warn
        emit_warn(
            "ai-guard: Stop loop_guard active; allowing stop despite missing or stale .verify/REPORT.md"
        )
        return Decision("neutral")

    return Decision(
        "deny",
        "Run ai-guard verify until green before finishing. Stop and report if blocked by ambiguity.",
    )


def evaluate_event(
    event: Event,
    policy: Policy,
    *,
    extra_protected: Sequence[str] | None = None,
    warn: Callable[[str], None] | None = None,
) -> Decision:
    """Dispatch canonical Event to its rule evaluator under the S4 failure policy."""
    emit_warn = _default_warn if warn is None else warn
    try:
        effective_extra = _resolve_extra_protected(policy, extra_protected)
        if event.kind == "PreEdit":
            return evaluate_pre_edit(event, policy, extra_protected=effective_extra)
        if event.kind == "PreShell":
            return evaluate_pre_shell(event, policy, extra_protected=effective_extra)
        if event.kind == "PostEdit":
            return evaluate_post_edit(event, policy)
        if event.kind == "Stop":
            return evaluate_stop(event, warn=emit_warn)
        raise ValueError(f"Unsupported event kind: {event.kind!r}")
    except Exception as exc:
        if event.kind in ("PreEdit", "PreShell"):
            return Decision(
                "deny",
                f"ai-guard internal error: {exc} (run 'ai-guard doctor' to check the installation)",
            )
        emit_warn(f"ai-guard warning ({event.kind}): {exc}")
        return Decision("neutral")
