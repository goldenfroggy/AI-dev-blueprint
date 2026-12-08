"""Rule evaluation for canonical PreEdit, PreShell, PostEdit, and Stop events."""

from __future__ import annotations

import re
import shlex
import sys
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import datetime, timezone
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
_GIT_PUSH_RE = re.compile(rf"{_SEGMENT_SEP}{_GIT_PREFIX}\s+push\b([^;&|]*)", re.IGNORECASE)
_PUSH_VALUE_FLAGS = frozenset({"-o", "--push-option", "--repo", "--receive-pack", "--exec"})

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
    (
        "ai-guard auto start",
        re.compile(rf"{_SEGMENT_SEP}ai-guard(?:\.exe)?\s+auto\s+start\b", re.IGNORECASE),
    ),
    (
        "ai-guard auto resume",
        re.compile(rf"{_SEGMENT_SEP}ai-guard(?:\.exe)?\s+auto\s+resume\b", re.IGNORECASE),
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


def _is_autonomous_push_bypass(cmd: str, *, base: str) -> str | None:
    for match in _GIT_PUSH_RE.finditer(cmd):
        tail = match.group(1)
        try:
            tokens = shlex.split(tail)
        except ValueError:
            tokens = tail.split()

        pos_args: list[str] = []
        has_repo_flag = False
        after_double_dash = False
        skip_next = False

        for tok in tokens:
            if skip_next:
                skip_next = False
                continue
            if not after_double_dash:
                if tok == "--":
                    after_double_dash = True
                    continue
                lower = tok.lower()
                if lower in _PUSH_VALUE_FLAGS:
                    if lower == "--repo":
                        has_repo_flag = True
                    skip_next = True
                    continue
                if lower.startswith("--repo="):
                    has_repo_flag = True
                    continue
                if (
                    lower.startswith("--push-option=")
                    or lower.startswith("--receive-pack=")
                    or lower.startswith("--exec=")
                    or (tok.startswith("-o") and len(tok) > 2)
                ):
                    continue
                if (
                    lower in ("--force", "--force-with-lease", "--force-if-includes")
                    or lower.startswith("--force-with-lease=")
                    or (tok.startswith("-") and not tok.startswith("--") and "f" in tok[1:])
                ):
                    return (
                        "Force pushing (git push --force/-f/--force-with-lease) is forbidden in autonomous mode; "
                        "fix: use 'ai-guard auto ship' to rebase and push cleanly, or ask a human to run 'ai-guard unlock'."
                    )
                if lower in ("--tags", "--follow-tags"):
                    return (
                        "Pushing tags is forbidden in autonomous mode; "
                        "fix: ask a human to run 'ai-guard unlock' before pushing release tags, then run 'ai-guard lock'."
                    )
                if lower == "--delete" or (
                    tok.startswith("-") and not tok.startswith("--") and "d" in tok[1:]
                ):
                    return (
                        "Deleting remote refs (git push --delete/-d) is forbidden in autonomous mode; "
                        "fix: use 'ai-guard auto ship' for branch PRs, or ask a human to run 'ai-guard unlock'."
                    )
                if lower == "--no-verify" or (
                    tok.startswith("-") and not tok.startswith("--") and "n" in tok[1:]
                ):
                    return (
                        "Bypassing pre-push hooks (--no-verify/-n) is forbidden in autonomous mode; "
                        "fix: use 'ai-guard auto ship' or run 'git push' without '--no-verify'."
                    )
                if tok.startswith("-"):
                    continue
            pos_args.append(tok)

        for pos in pos_args:
            if pos.startswith("+"):
                return (
                    f"Force refspec push ({pos}) is forbidden in autonomous mode; "
                    "fix: use 'ai-guard auto ship' to rebase and push without '+'."
                )
            if pos.startswith(":"):
                return (
                    f"Deleting remote ref ({pos}) is forbidden in autonomous mode; "
                    "fix: use 'ai-guard auto ship' for branch PRs, or ask a human to run 'ai-guard unlock'."
                )
            if "refs/tags/" in pos:
                return (
                    f"Pushing tag ref ({pos}) is forbidden in autonomous mode; "
                    "fix: ask a human to run 'ai-guard unlock' before pushing release tags, then run 'ai-guard lock'."
                )

        if has_repo_flag:
            refspecs = pos_args
        elif len(pos_args) == 1 and (
            ":" in pos_args[0] or pos_args[0].startswith("refs/") or pos_args[0] == base
        ):
            refspecs = pos_args
        else:
            refspecs = pos_args[1:]

        for refspec in refspecs:
            cleaned = refspec.lstrip("+")
            dst = cleaned.split(":", 1)[1] if ":" in cleaned else cleaned
            if dst == base or dst == f"refs/heads/{base}":
                return (
                    f"Direct push to protected base branch {base!r} is forbidden in autonomous mode; "
                    "fix: use 'ai-guard auto ship' to push an autonomous branch and open a PR, "
                    "or ask a human to run 'ai-guard unlock'."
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
    auto_active = False
    if policy.autonomy.enabled:
        from ai_guard.core.state import is_auto_stop_set, load_auto_state

        auto_state = load_auto_state(repo_root)
        auto_active = (
            auto_state.active
            and not auto_state.stopped
            and not is_auto_stop_set(repo_root)
        )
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
            auto_active=auto_active,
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

    if policy.autonomy.enabled:
        push_bypass = _is_autonomous_push_bypass(cmd, base=policy.autonomy.base)
        if push_bypass is not None:
            return Decision("deny", push_bypass)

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


def _evaluate_manual_stop(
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


def _utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _is_report_fresh(repo_root: Path, fingerprint: str, head: str | None) -> bool:
    from ai_guard.core.frontmatter import FrontmatterError
    from ai_guard.core.verify import read_report, report_path

    if not report_path(repo_root).is_file():
        return False
    try:
        report = read_report(repo_root)
    except FrontmatterError:
        return False
    return report.head == head and report.fingerprint == fingerprint


def evaluate_stop(
    event: Event,
    policy: Policy | None = None,
    *,
    warn: Callable[[str], None] | None = None,
    now: datetime | None = None,
) -> Decision:
    """Evaluate Stop rules for manual tasks or active autonomous sessions."""
    if policy is None or not policy.autonomy.enabled:
        return _evaluate_manual_stop(event, warn=warn)

    from ai_guard.core.autonomy import (
        append_auto_log,
        check_run_budget,
        check_task_budget,
        has_ready_backlog_item,
        is_backlog_complete,
        park_task_stuck,
        stop_run_for_budget,
    )
    from ai_guard.core.backlog import BacklogError, load_backlog
    from ai_guard.core.fingerprint import compute_tree_fingerprint
    from ai_guard.core.gitutil import get_main_repo_root
    from ai_guard.core.guardrails import has_blocking_findings
    from ai_guard.core.review import check_review_gate
    from ai_guard.core.state import (
        AutoTaskRecord,
        is_auto_stop_set,
        load_auto_state,
        load_state,
        save_auto_state,
    )

    repo_root = Path(event.repo_root)
    auto_state = load_auto_state(repo_root)
    if not auto_state.active or auto_state.stopped or is_auto_stop_set(repo_root):
        return _evaluate_manual_stop(event, warn=warn)

    emit_warn = _default_warn if warn is None else warn
    if event.loop_guard:
        emit_warn("ai-guard: Stop loop_guard active; allowing stop in autonomous session")
        return Decision("neutral")

    dt = _utc_now(now)
    run_breach = check_run_budget(auto_state, policy, now=dt)
    if run_breach is not None:
        if auto_state.active_spec is not None:
            _, park_warnings = park_task_stuck(
                repo_root,
                policy,
                spec=auto_state.active_spec,
                reason=run_breach,
                now=dt,
            )
            for msg in park_warnings:
                emit_warn(msg)
        else:
            stop_run_for_budget(repo_root, auto_state, run_breach, now=dt)
        emit_warn(f"ai-guard: autonomous run budget reached ({run_breach}); allowing stop.")
        return Decision("neutral")

    state = load_state(repo_root)
    if state.phase != "idle" and not state.auto:
        return _evaluate_manual_stop(event, warn=warn)

    spec_key = normalize_path(state.spec) if state.spec else None
    rec = auto_state.tasks.get(spec_key) if spec_key else None
    in_active_auto_task = (
        state.auto
        and state.phase != "idle"
        and spec_key is not None
        and (rec is None or rec.status == "in_progress")
    )

    if in_active_auto_task:
        assert spec_key is not None
        active_rec = rec or AutoTaskRecord(
            status="in_progress",
            task_id=state.task_id,
            started=state.started,
        )
        pre_breach = check_task_budget(active_rec, policy, now=dt)
        if pre_breach is not None:
            _, park_warnings = park_task_stuck(
                repo_root, policy, spec=spec_key, reason=pre_breach, now=dt
            )
            for msg in park_warnings:
                emit_warn(msg)
            emit_warn(f"ai-guard: parked {spec_key} as stuck ({pre_breach}); allowing stop.")
            return Decision("neutral")

        next_rec = replace(
            active_rec,
            iterations=active_rec.iterations + 1,
            updated=dt.isoformat(timespec="seconds"),
        )
        tasks = dict(auto_state.tasks)
        tasks[spec_key] = next_rec
        save_auto_state(repo_root, replace(auto_state, tasks=tasks))

        post_breach = check_task_budget(next_rec, policy, now=dt)
        if post_breach is not None:
            _, park_warnings = park_task_stuck(
                repo_root, policy, spec=spec_key, reason=post_breach, now=dt
            )
            for msg in park_warnings:
                emit_warn(msg)
            emit_warn(f"ai-guard: parked {spec_key} as stuck ({post_breach}); allowing stop.")
            return Decision("neutral")

        fp = compute_tree_fingerprint(repo_root)
        if state.phase == "execute":
            if not _is_report_fresh(repo_root, fp.fingerprint, fp.head):
                return Decision(
                    "deny",
                    "Run `ai-guard verify` until green, then run `ai-guard auto review` "
                    "(or `ai-guard auto ship` if local review gate is disabled).",
                )
            return Decision(
                "deny",
                "Run `ai-guard auto review` (or `ai-guard auto ship` if local review gate is disabled).",
            )

        local_review = "local" in policy.autonomy.review_gates
        review_ok = (not local_review) or (
            not has_blocking_findings(check_review_gate(repo_root, state, fp.fingerprint))
        )
        if review_ok:
            return Decision(
                "deny",
                "Run `ai-guard auto ship` to commit, push, open PR, and advance to `ai-guard auto next`.",
            )
        return Decision(
            "deny",
            "Run `ai-guard auto review` to obtain a passing cross-vendor review "
            "(or `ai-guard task resume` to fix findings).",
        )

    if auto_state.active_spec is not None:
        active_rec = auto_state.tasks.get(auto_state.active_spec)
        if active_rec is not None:
            task_breach = check_task_budget(active_rec, policy, now=dt)
            if task_breach is not None:
                _, park_warnings = park_task_stuck(
                    repo_root,
                    policy,
                    spec=auto_state.active_spec,
                    reason=task_breach,
                    now=dt,
                )
                for msg in park_warnings:
                    emit_warn(msg)
                emit_warn(
                    f"ai-guard: parked {auto_state.active_spec} as stuck ({task_breach}); allowing stop."
                )
                return Decision("neutral")
        return Decision(
            "deny",
            f'Autonomous task {auto_state.active_spec} is in progress; '
            f'cd "{auto_state.active_worktree}" and continue, or run `ai-guard auto stop` to halt.',
        )

    main_root = get_main_repo_root(repo_root)
    try:
        items = load_backlog(main_root, policy.autonomy.backlog)
    except BacklogError as exc:
        emit_warn(f"ai-guard: unable to load backlog ({exc}); allowing stop.")
        return Decision("neutral")

    if is_backlog_complete(items, auto_state.tasks):
        updated = replace(auto_state, active=False)
        save_auto_state(main_root, updated)
        append_auto_log(
            main_root,
            run_id=updated.run_id,
            event="queue_complete",
            detail="all backlog tasks done",
            now=dt,
        )
        return Decision("neutral")

    if has_ready_backlog_item(items, auto_state):
        return Decision(
            "deny",
            "Run `ai-guard auto next` to start the next backlog task, or `ai-guard auto stop` to halt.",
        )

    emit_warn(
        "ai-guard: remaining backlog tasks require human action or unsatisfied dependencies; allowing stop."
    )
    return Decision("neutral")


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
            return evaluate_stop(event, policy, warn=emit_warn)
        raise ValueError(f"Unsupported event kind: {event.kind!r}")
    except Exception as exc:
        if event.kind in ("PreEdit", "PreShell"):
            return Decision(
                "deny",
                f"ai-guard internal error: {exc} (run 'ai-guard doctor' to check the installation)",
            )
        emit_warn(f"ai-guard warning ({event.kind}): {exc}")
        return Decision("neutral")
