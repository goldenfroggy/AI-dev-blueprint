"""Server-side autonomous PR verification, CI HTTP cross-vendor reviewer, and GitHub probes."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ai_guard.core.autonomy import parse_reviewer_stdout
from ai_guard.core.fingerprint import compute_range_fingerprint
from ai_guard.core.gitutil import (
    EMPTY_TREE_SHA,
    GitError,
    diff_name_status,
    get_git_config,
    get_merge_base,
    run_git,
)
from ai_guard.core.globs import match_any, normalize_path
from ai_guard.core.guardrails import (
    Finding,
    format_findings,
    get_adapter_protected_paths,
    get_protected_patterns,
    has_blocking_findings,
)
from ai_guard.core.policy import CiReviewerSpec, Policy
from ai_guard.core.review import (
    ARCHITECTURE_REL_PATH,
    REVIEW_PROMPT_REL_PATH,
    ReviewError,
    ReviewVerdict,
    extract_vendor,
)
from ai_guard.core.spec_gate import SpecError, is_path_in_touch_scope, load_spec

CI_REVIEW_COMMENT_MARKER = "<!-- ai-guard-ci-review -->"
REQUIRED_AI_TRAILERS: tuple[str, ...] = (
    "AI-Task",
    "AI-Spec",
    "AI-Executor",
    "AI-Reviewer",
    "AI-Fingerprint",
)
_REQUIRED_TRAILER_SET = frozenset(REQUIRED_AI_TRAILERS)
_BACKTICK_RUN_RE = re.compile(r"`+")
_GITHUB_PR_MERGE_REF_RE = re.compile(r"^refs/pull/\d+/merge$")
_CI_REVIEW_USER_AGENT = "ai-guard-ci-review/1.0"

_PROVIDER_DEFAULT_URLS: dict[str, str] = {
    "openai_compat": "https://api.openai.com/v1/chat/completions",
    "anthropic": "https://api.anthropic.com/v1/messages",
    "google": "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
}
_ANTHROPIC_VERSION = "2023-06-01"
_MAX_RETRY_AFTER_SECONDS = 5.0
_DEFAULT_RETRY_AFTER_SECONDS = 2.0

_FALLBACK_CI_REVIEW_INSTRUCTIONS = (
    "Review the embedded Spec, Architecture, Commit trailers, and Diff in a fresh context.\n"
    "Check spec conformance, test quality, scope adherence, architecture boundaries, "
    "and clean code. Output ONLY YAML front-matter (verdict: pass|fail, reviewer, "
    "diff_sha256) followed by a short ## Findings section."
)

GhRunner = Callable[[Sequence[str], Path], tuple[int, str, str]]
HttpOpener = Callable[..., Any]
SleepFn = Callable[[float], None]


class RemoteProbeError(RuntimeError):
    """Raised when querying remote GitHub state via `gh` fails."""


@dataclass(frozen=True, slots=True)
class CiReviewResult:
    """Outcome of `ai-guard auto ci-review`."""

    passed: bool
    message: str
    skipped: bool = False
    verdict: ReviewVerdict | None = None
    reviewer: str | None = None
    warnings: tuple[str, ...] = ()


def _is_valid_vendor_model(value: str | None) -> bool:
    if not value or any(ch.isspace() for ch in value):
        return False
    if value.count("/") != 1:
        return False
    vendor, model = value.split("/", 1)
    return bool(vendor and model)


def parse_commit_trailers(message: str) -> dict[str, str]:
    """Extract AI-* trailers from the commit body/trailer lines (excluding subject)."""
    lines = message.splitlines()
    trailers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" not in line:
            continue
        key, raw_val = line.split(":", 1)
        cleaned_key = key.strip()
        if cleaned_key in _REQUIRED_TRAILER_SET:
            trailers[cleaned_key] = raw_val.strip()
    return trailers


def _resolve_pr_head_commit(
    repo_root: Path,
    *,
    env: Mapping[str, str] | None = None,
) -> str:
    """Resolve the PR head commit when GitHub Actions checks out `refs/pull/<n>/merge`."""
    active_env = os.environ if env is None else env
    github_ref = active_env.get("GITHUB_REF", "").strip()
    if _GITHUB_PR_MERGE_REF_RE.match(github_ref) is None:
        return "HEAD"
    parts = run_git(["rev-list", "--parents", "-n", "1", "HEAD"], cwd=repo_root).stdout.strip().split()
    if len(parts) == 3:
        return parts[2]
    return "HEAD"


def verify_autonomous_pr(
    repo_root: Path,
    policy: Policy,
    *,
    base: str,
    head_ref: str | None,
    env: Mapping[str, str] | None = None,
) -> tuple[Finding, ...]:
    """Verify trailers, vendor separation, fingerprint, spec immutability, scope, and protected files."""
    if not policy.autonomy.enabled:
        return ()
    cleaned_head = (head_ref or "").strip()
    if not cleaned_head or not cleaned_head.startswith(policy.autonomy.branch_prefix):
        return ()

    pr_head = _resolve_pr_head_commit(repo_root, env=env)
    anchor = (
        EMPTY_TREE_SHA
        if base == EMPTY_TREE_SHA
        else get_merge_base(repo_root, base, pr_head)
    )
    findings: list[Finding] = []

    commit_msg = run_git(["log", "-1", "--format=%B", pr_head], cwd=repo_root).stdout
    trailers = parse_commit_trailers(commit_msg)
    missing_or_blank = [
        key for key in REQUIRED_AI_TRAILERS if not trailers.get(key, "").strip()
    ]
    if missing_or_blank:
        findings.append(
            Finding(
                rule="auto-trailer",
                message=f"missing or blank commit trailer(s): {', '.join(missing_or_blank)}",
                hint=(
                    "Ship autonomous branches via 'ai-guard auto ship' so all 5 required "
                    "AI-* trailers are recorded on the commit."
                ),
            )
        )

    ai_executor = trailers.get("AI-Executor", "").strip()
    ai_reviewer = trailers.get("AI-Reviewer", "").strip()
    if ai_executor and not _is_valid_vendor_model(ai_executor):
        findings.append(
            Finding(
                rule="auto-vendor",
                message=f"invalid AI-Executor {ai_executor!r} (expected '<vendor>/<model>')",
                hint=(
                    "Set a valid '<vendor>/<model>' executor in .blueprint.json or "
                    "'ai-guard auto start --executor', then re-ship with 'ai-guard auto ship'."
                ),
            )
        )
    elif ai_executor and ai_reviewer:
        exec_vendor = extract_vendor(ai_executor)
        if ai_reviewer == "ci-pending":
            if "local" in policy.autonomy.review_gates:
                findings.append(
                    Finding(
                        rule="auto-vendor",
                        message=(
                            "AI-Reviewer 'ci-pending' is not permitted when 'local' is in "
                            "autonomy.review_gates"
                        ),
                        hint=(
                            "Run 'ai-guard auto review' with a cross-vendor local reviewer and "
                            "re-ship via 'ai-guard auto ship'."
                        ),
                    )
                )
        elif not _is_valid_vendor_model(ai_reviewer):
            findings.append(
                Finding(
                    rule="auto-vendor",
                    message=f"invalid AI-Reviewer {ai_reviewer!r} (expected '<vendor>/<model>' or 'ci-pending')",
                    hint="Run 'ai-guard auto review' with a cross-vendor reviewer and re-ship.",
                )
            )
        else:
            rev_vendor = extract_vendor(ai_reviewer)
            if exec_vendor is not None and rev_vendor == exec_vendor:
                findings.append(
                    Finding(
                        rule="auto-vendor",
                        message=(
                            f"AI-Reviewer ({ai_reviewer}) shares vendor {exec_vendor!r} with "
                            f"AI-Executor ({ai_executor})"
                        ),
                        hint=(
                            "Use a reviewer from a different vendor via 'ai-guard auto review' "
                            "and re-ship."
                        ),
                    )
                )

    ai_fp = trailers.get("AI-Fingerprint", "").strip()
    expected_fp = compute_range_fingerprint(repo_root, base, pr_head).fingerprint
    if ai_fp and ai_fp != expected_fp:
        findings.append(
            Finding(
                rule="auto-fingerprint",
                message=(
                    f"AI-Fingerprint ({ai_fp}) does not match PR range fingerprint ({expected_fp})"
                ),
                hint=(
                    "Run 'ai-guard verify' and re-ship with 'ai-guard auto ship' so "
                    "AI-Fingerprint matches the PR tree."
                ),
            )
        )

    changed_entries = diff_name_status(repo_root, anchor, pr_head)
    ai_spec = trailers.get("AI-Spec", "").strip()
    spec_data = None
    spec_norm = normalize_path(ai_spec) if ai_spec else ""
    spec_modified = False

    if ai_spec:
        try:
            spec_data = load_spec(repo_root, spec_norm)
        except SpecError as exc:
            findings.append(
                Finding(
                    rule="auto-spec",
                    message=f"invalid AI-Spec ({exc})",
                    path=spec_norm or None,
                    hint="Reference a valid APPROVED tier-2 spec in AI-Spec and re-ship.",
                )
            )
        else:
            if spec_data.status != "APPROVED":
                findings.append(
                    Finding(
                        rule="auto-spec",
                        message=f"AI-Spec {spec_norm} has status {spec_data.status!r} (expected 'APPROVED')",
                        path=spec_norm,
                        hint="Have a human approve the spec ('status: APPROVED') before autonomous execution.",
                    )
                )
            if any(path == spec_norm for _status, path in changed_entries):
                spec_modified = True
                findings.append(
                    Finding(
                        rule="auto-spec",
                        message=f"approved AI-Spec {spec_norm} was modified in PR range",
                        path=spec_norm,
                        hint=(
                            f"Revert changes to {spec_norm} against {base} and re-ship; "
                            "specs are immutable during execution."
                        ),
                    )
                )

    adapter_extra = get_adapter_protected_paths(policy)
    exact_extra = {normalize_path(p) for p in adapter_extra if normalize_path(p)}
    protected_patterns = get_protected_patterns(policy, extra_protected=adapter_extra)

    for status, path in changed_entries:
        if path in exact_extra or match_any(path, protected_patterns):
            findings.append(
                Finding(
                    rule="auto-protected",
                    message=f"autonomous PR modified protected file: {path}",
                    path=path,
                    hint=(
                        f"Revert {path}; autonomous PRs may not touch protected files. "
                        "Ask a human to make protected changes manually."
                    ),
                )
            )

        if spec_data is None:
            continue
        if spec_modified and path == spec_norm:
            continue
        is_new = status == "A"
        if not is_path_in_touch_scope(path, spec_data.touch, is_new=is_new):
            if is_new and is_path_in_touch_scope(path, spec_data.touch, is_new=False):
                hint = (
                    f"Delete new file '{path}' (spec.touch lacks '+' create prefix) "
                    "or ask a human to update the spec and restart."
                )
            elif is_new:
                hint = (
                    f"Remove '{path}' from the autonomous branch or ask a human to add "
                    f"'+{path}' to {spec_norm}."
                )
            else:
                hint = (
                    f"Revert '{path}' or ask a human to add '{path}' to {spec_norm}."
                )
            findings.append(
                Finding(
                    rule="auto-scope",
                    message=f"out-of-scope change for {spec_norm}: {path}",
                    path=path,
                    hint=hint,
                )
            )

    return tuple(findings)


def _default_gh_runner(args: Sequence[str], cwd: Path) -> tuple[int, str, str]:
    gh_bin = shutil.which("gh")
    if gh_bin is None:
        return 127, "", "gh CLI not found on PATH"
    try:
        proc = subprocess.run(
            [gh_bin, *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            shell=False,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, "", str(exc)
    return proc.returncode, proc.stdout, proc.stderr


def parse_github_repo_slug(remote_url: str) -> tuple[str, str] | None:
    """Parse (owner, repo) from an HTTPS or SSH GitHub remote URL."""
    cleaned = remote_url.strip().rstrip("/")
    if not cleaned:
        return None
    if cleaned.startswith("git@github.com:"):
        path_part = cleaned[len("git@github.com:") :]
    else:
        parsed = urllib.parse.urlparse(cleaned)
        host = (parsed.hostname or "").lower()
        if host != "github.com":
            return None
        path_part = parsed.path.lstrip("/")
    path_part = path_part.removesuffix(".git").strip("/")
    parts = [seg for seg in path_part.split("/") if seg]
    if len(parts) != 2:
        return None
    owner, repo = parts
    if not owner or not repo:
        return None
    return owner, repo


def _resolve_github_slug(
    repo_root: Path,
    *,
    remote_url: str | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[str, str] | None:
    url = remote_url
    if url is None:
        try:
            url = get_git_config(repo_root, "remote.origin.url")
        except GitError:
            url = None
    if url:
        slug = parse_github_repo_slug(url)
        if slug is not None:
            return slug
    active_env = os.environ if env is None else env
    gh_repo = active_env.get("GITHUB_REPOSITORY", "").strip()
    if gh_repo.count("/") == 1:
        owner, repo = (seg.strip() for seg in gh_repo.split("/", 1))
        if owner and repo:
            return owner, repo
    return None


def _required_status_contexts(policy: Policy) -> tuple[str, ...]:
    contexts = ["ai-guard"]
    if "ci" in policy.autonomy.review_gates:
        contexts.append("ai-guard/review")
    return tuple(contexts)


def _extract_ruleset_contexts(rule: Mapping[str, Any]) -> set[str]:
    params = rule.get("parameters")
    if not isinstance(params, Mapping):
        return set()
    raw_checks = params.get("required_status_checks")
    if not isinstance(raw_checks, list):
        return set()
    contexts: set[str] = set()
    for entry in raw_checks:
        if isinstance(entry, Mapping):
            ctx = entry.get("context")
            if isinstance(ctx, str) and ctx.strip():
                contexts.add(ctx.strip())
    return contexts


def _evaluate_rulesets(
    rules: list[object],
    *,
    base: str,
    required_contexts: Sequence[str],
) -> tuple[bool, str, str | None]:
    rule_types: set[str] = set()
    found_contexts: set[str] = set()
    for item in rules:
        if not isinstance(item, Mapping):
            continue
        rtype = item.get("type")
        if isinstance(rtype, str) and rtype:
            rule_types.add(rtype)
            if rtype == "required_status_checks":
                found_contexts.update(_extract_ruleset_contexts(item))

    missing_rules: list[str] = []
    if "pull_request" not in rule_types:
        missing_rules.append("pull_request")
    if "non_fast_forward" not in rule_types:
        missing_rules.append("non_fast_forward")
    if "required_status_checks" not in rule_types:
        missing_rules.append("required_status_checks")

    missing_checks = [ctx for ctx in required_contexts if ctx not in found_contexts]
    if missing_rules or missing_checks:
        parts: list[str] = []
        if missing_rules:
            parts.append(f"missing rule(s): {', '.join(missing_rules)}")
        if missing_checks:
            parts.append(f"missing required check(s): {', '.join(missing_checks)}")
        detail = f"GitHub ruleset for base {base!r} is incomplete ({'; '.join(parts)})"
        fix = (
            f"Configure a GitHub Ruleset for '{base}' requiring pull requests, "
            f"non-fast-forward (block force push), and status checks: "
            f"{', '.join(required_contexts)}."
        )
        return False, detail, fix

    return (
        True,
        f"GitHub ruleset protects {base!r} (checks: {', '.join(required_contexts)})",
        None,
    )


def _evaluate_classic_protection(
    data: Mapping[str, Any],
    *,
    base: str,
    required_contexts: Sequence[str],
) -> tuple[bool, str, str | None]:
    missing: list[str] = []
    if not isinstance(data.get("required_pull_request_reviews"), Mapping):
        missing.append("required_pull_request_reviews")
    allow_force = data.get("allow_force_pushes")
    if not isinstance(allow_force, Mapping) or allow_force.get("enabled") is not False:
        missing.append("allow_force_pushes=false")

    status_checks = data.get("required_status_checks")
    found_contexts: set[str] = set()
    if isinstance(status_checks, Mapping):
        raw_contexts = status_checks.get("contexts")
        if isinstance(raw_contexts, list):
            for item in raw_contexts:
                if isinstance(item, str) and item.strip():
                    found_contexts.add(item.strip())
        raw_checks = status_checks.get("checks")
        if isinstance(raw_checks, list):
            for item in raw_checks:
                if isinstance(item, Mapping):
                    ctx = item.get("context")
                    if isinstance(ctx, str) and ctx.strip():
                        found_contexts.add(ctx.strip())
    else:
        missing.append("required_status_checks")

    missing_checks = [ctx for ctx in required_contexts if ctx not in found_contexts]
    if missing or missing_checks:
        parts: list[str] = []
        if missing:
            parts.append(f"missing: {', '.join(missing)}")
        if missing_checks:
            parts.append(f"missing required check(s): {', '.join(missing_checks)}")
        detail = f"GitHub branch protection for {base!r} is incomplete ({'; '.join(parts)})"
        fix = (
            f"Enable GitHub Ruleset (or classic branch protection) on '{base}' requiring "
            f"pull requests, blocking force pushes, and requiring checks: "
            f"{', '.join(required_contexts)}."
        )
        return False, detail, fix

    return (
        True,
        f"GitHub branch protection protects {base!r} (checks: {', '.join(required_contexts)})",
        None,
    )


def check_github_base_protection(
    repo_root: Path,
    policy: Policy,
    *,
    gh_runner: GhRunner | None = None,
    remote_url: str | None = None,
) -> tuple[bool, str, str | None]:
    """Verify via `gh` that `policy.autonomy.base` has PR, no-force-push, and status-check protection."""
    runner = _default_gh_runner if gh_runner is None else gh_runner
    auth_rc, _auth_out, auth_err = runner(["auth", "status"], repo_root)
    if auth_rc != 0:
        detail = auth_err.strip() or "gh is not authenticated"
        return (
            False,
            f"GitHub CLI auth check failed ({detail})",
            "Install GitHub CLI 'gh' and run 'gh auth login' with repository access.",
        )

    slug = _resolve_github_slug(repo_root, remote_url=remote_url)
    if slug is None:
        return (
            False,
            "origin remote is missing or not a github.com repository",
            "Configure a GitHub 'origin' remote (for example 'git remote add origin https://github.com/OWNER/REPO.git').",
        )

    owner, repo = slug
    base = policy.autonomy.base
    required_contexts = _required_status_contexts(policy)

    rules_rc, rules_out, rules_err = runner(
        ["api", f"repos/{owner}/{repo}/rules/branches/{base}"],
        repo_root,
    )
    if rules_rc == 0:
        try:
            parsed_rules = json.loads(rules_out or "[]")
        except json.JSONDecodeError as exc:
            return (
                False,
                f"invalid JSON from GitHub rulesets API ({exc})",
                "Re-run 'ai-guard doctor' and verify GitHub API connectivity.",
            )
        if isinstance(parsed_rules, list) and parsed_rules:
            return _evaluate_rulesets(
                parsed_rules,
                base=base,
                required_contexts=required_contexts,
            )

    prot_rc, prot_out, prot_err = runner(
        ["api", f"repos/{owner}/{repo}/branches/{base}/protection"],
        repo_root,
    )
    if prot_rc == 0:
        try:
            parsed_prot = json.loads(prot_out or "{}")
        except json.JSONDecodeError as exc:
            return (
                False,
                f"invalid JSON from GitHub branch protection API ({exc})",
                "Re-run 'ai-guard doctor' and verify GitHub API connectivity.",
            )
        if isinstance(parsed_prot, Mapping):
            return _evaluate_classic_protection(
                parsed_prot,
                base=base,
                required_contexts=required_contexts,
            )

    api_detail = (prot_err or rules_err).strip() or "no active ruleset or branch protection"
    return (
        False,
        f"base branch {base!r} is unprotected or protection could not be verified ({api_detail})",
        (
            f"Enable a GitHub Ruleset on '{base}' requiring pull requests, blocking force pushes, "
            f"and requiring status checks ({', '.join(required_contexts)})."
        ),
    )


def check_remote_autonomy_pause(
    repo_root: Path,
    *,
    gh_runner: GhRunner | None = None,
) -> tuple[bool, str | None, str | None]:
    """Query GitHub for an open `autonomy-paused` issue; fail closed via RemoteProbeError."""
    runner = _default_gh_runner if gh_runner is None else gh_runner
    rc, stdout, stderr = runner(
        [
            "issue",
            "list",
            "--label",
            "autonomy-paused",
            "--state",
            "open",
            "--json",
            "number,url,title",
            "--limit",
            "1",
        ],
        repo_root,
    )
    if rc != 0:
        detail = stderr.strip() or stdout.strip() or f"exit {rc}"
        raise RemoteProbeError(
            f"unable to check remote autonomy-paused issues via gh ({detail}); "
            "fix: verify 'gh auth login' and network access"
        )
    try:
        parsed = json.loads(stdout or "[]")
    except json.JSONDecodeError as exc:
        raise RemoteProbeError(
            f"invalid JSON from 'gh issue list' ({exc}); "
            "fix: upgrade 'gh' CLI and verify repository access"
        ) from exc
    if not isinstance(parsed, list):
        raise RemoteProbeError(
            "unexpected non-list JSON from 'gh issue list'; "
            "fix: upgrade 'gh' CLI and verify repository access"
        )
    if not parsed:
        return False, None, None
    first = parsed[0]
    if not isinstance(first, Mapping):
        return True, None, None
    url = first.get("url")
    title = first.get("title")
    return (
        True,
        url.strip() if isinstance(url, str) and url.strip() else None,
        title.strip() if isinstance(title, str) and title.strip() else None,
    )


def _fence_for_text(text: str) -> str:
    max_run = max((len(m.group(0)) for m in _BACKTICK_RUN_RE.finditer(text)), default=0)
    return "`" * max(3, max_run + 1)


def _build_ci_review_prompt(
    repo_root: Path,
    *,
    anchor: str,
    spec_rel: str,
    trailers: Mapping[str, str],
    fingerprint: str,
    max_diff_bytes: int,
    head_commit: str = "HEAD",
) -> tuple[str | None, str | None]:
    diff_text = run_git(
        ["diff", "--no-color", "--no-ext-diff", "--no-renames", anchor, head_commit],
        cwd=repo_root,
    ).stdout.rstrip("\n")
    diff_bytes = len(diff_text.encode("utf-8"))
    if diff_bytes > max_diff_bytes:
        return (
            None,
            f"PR diff size ({diff_bytes} bytes) exceeds autonomy.ci_review.max_diff_bytes "
            f"({max_diff_bytes} bytes); "
            f"fix: split the spec or reduce diff size below {max_diff_bytes} bytes",
        )

    diff_stat = run_git(
        ["diff", "--stat", "--no-color", "--no-renames", anchor, head_commit],
        cwd=repo_root,
    ).stdout.strip()

    prompt_file = repo_root / REVIEW_PROMPT_REL_PATH
    if prompt_file.is_file():
        instructions = prompt_file.read_text(encoding="utf-8").strip()
    else:
        instructions = _FALLBACK_CI_REVIEW_INSTRUCTIONS

    spec_file = repo_root / normalize_path(spec_rel)
    spec_text = spec_file.read_text(encoding="utf-8").strip() if spec_file.is_file() else ""

    arch_file = repo_root / ARCHITECTURE_REL_PATH
    arch_text = (
        arch_file.read_text(encoding="utf-8").strip()
        if arch_file.is_file()
        else "_docs/ARCHITECTURE.md not present in repository._"
    )

    trailer_lines = "\n".join(f"{k}: {trailers[k]}" for k in REQUIRED_AI_TRAILERS if k in trailers)
    diff_fence = _fence_for_text(diff_text)
    sections = [
        "# CI Review Bundle",
        f"fingerprint: {fingerprint}   (copy into output as diff_sha256)",
        "",
        "## Instructions",
        instructions,
        "",
        "## Commit trailers",
        trailer_lines,
        "",
        "## Spec",
        spec_text,
        "",
        "## Architecture",
        arch_text,
        "",
        "## Diff stat",
        diff_stat or "(no stat)",
        "",
        "## Diff",
        f"{diff_fence}diff",
        diff_text,
        diff_fence,
        "",
        "## Required output",
        "```markdown",
        "---",
        "verdict: pass",
        "reviewer: <vendor/model>",
        f"diff_sha256: {fingerprint}",
        "---",
        "## Findings",
        "...",
        "```",
        "",
    ]
    return "\n".join(sections), None


def _select_ci_reviewer(
    policy: Policy,
    ai_executor: str,
    env: Mapping[str, str],
) -> tuple[CiReviewerSpec | None, str | None, str | None]:
    exec_vendor = extract_vendor(ai_executor)
    if exec_vendor is None:
        return (
            None,
            None,
            f"invalid AI-Executor {ai_executor!r}; "
            "fix: set a valid '<vendor>/<model>' executor and re-ship",
        )
    reviewers = policy.autonomy.ci_review.reviewers
    if not reviewers:
        return (
            None,
            None,
            "no reviewers configured under autonomy.ci_review.reviewers in .blueprint.json; "
            "fix: unlock .blueprint.json and configure a cross-vendor reviewer in autonomy.ci_review.reviewers",
        )

    saw_cross_vendor = False
    missing_envs: list[str] = []
    for spec in reviewers:
        if extract_vendor(spec.id) == exec_vendor:
            continue
        saw_cross_vendor = True
        api_key = env.get(spec.api_key_env, "").strip()
        if api_key:
            return spec, api_key, None
        missing_envs.append(spec.api_key_env)

    if not saw_cross_vendor:
        return (
            None,
            None,
            f"no cross-vendor CI reviewer configured for executor {ai_executor!r}; "
            "fix: add a reviewer from a different vendor in autonomy.ci_review.reviewers",
        )
    return (
        None,
        None,
        f"CI reviewer API key env var(s) not set ({', '.join(missing_envs)}); "
        f"fix: configure repository secret {missing_envs[0]} for the CI review workflow",
    )


def _redact_secret(text: str, secret: str) -> str:
    if not secret:
        return text
    return text.replace(secret, "[REDACTED]")


def _build_provider_request(
    spec: CiReviewerSpec,
    api_key: str,
    prompt_text: str,
    *,
    max_output_tokens: int,
) -> tuple[urllib.request.Request, str]:
    system_msg = (
        "You are an independent cross-vendor code reviewer. "
        "Reply ONLY with YAML front-matter (verdict, reviewer, diff_sha256) and a ## Findings markdown body."
    )
    if spec.provider == "openai_compat":
        url = spec.base_url or _PROVIDER_DEFAULT_URLS["openai_compat"]
        headers = {
            "Content-Type": "application/json",
            "User-Agent": _CI_REVIEW_USER_AGENT,
            "Authorization": f"Bearer {api_key}",
        }
        payload: dict[str, Any] = {
            "model": spec.model,
            "temperature": 0,
            "max_tokens": max_output_tokens,
            "messages": [
                {"role": "system", "content": system_msg},
                {"role": "user", "content": prompt_text},
            ],
        }
    elif spec.provider == "anthropic":
        url = spec.base_url or _PROVIDER_DEFAULT_URLS["anthropic"]
        headers = {
            "Content-Type": "application/json",
            "User-Agent": _CI_REVIEW_USER_AGENT,
            "x-api-key": api_key,
            "anthropic-version": _ANTHROPIC_VERSION,
        }
        payload = {
            "model": spec.model,
            "temperature": 0,
            "max_tokens": max_output_tokens,
            "system": system_msg,
            "messages": [{"role": "user", "content": prompt_text}],
        }
    else:
        url = spec.base_url or _PROVIDER_DEFAULT_URLS["google"].format(
            model=urllib.parse.quote(spec.model, safe="")
        )
        headers = {
            "Content-Type": "application/json",
            "User-Agent": _CI_REVIEW_USER_AGENT,
            "x-goog-api-key": api_key,
        }
        payload = {
            "systemInstruction": {"parts": [{"text": system_msg}]},
            "contents": [{"role": "user", "parts": [{"text": prompt_text}]}],
            "generationConfig": {
                "temperature": 0,
                "maxOutputTokens": max_output_tokens,
            },
        }

    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    return req, url


def _extract_provider_text(provider: str, data: object) -> str:
    if not isinstance(data, Mapping):
        raise ValueError("response JSON is not an object")

    if provider == "openai_compat":
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise ValueError("missing choices in OpenAI-compatible response")
        first = choices[0]
        if not isinstance(first, Mapping):
            raise ValueError("invalid choice entry in OpenAI-compatible response")
        msg = first.get("message")
        if not isinstance(msg, Mapping):
            raise ValueError("missing message in OpenAI-compatible response")
        content = msg.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts = [
                str(block.get("text", ""))
                for block in content
                if isinstance(block, Mapping) and block.get("type") == "text"
            ]
            joined = "".join(parts).strip()
            if joined:
                return joined
        raise ValueError("missing text content in OpenAI-compatible response")

    if provider == "anthropic":
        blocks = data.get("content")
        if not isinstance(blocks, list) or not blocks:
            raise ValueError("missing content blocks in Anthropic response")
        parts = [
            str(block.get("text", ""))
            for block in blocks
            if isinstance(block, Mapping) and block.get("type") == "text"
        ]
        joined = "\n".join(p for p in parts if p).strip()
        if not joined:
            raise ValueError("missing text content in Anthropic response")
        return joined

    candidates = data.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        raise ValueError("missing candidates in Google response")
    first = candidates[0]
    if not isinstance(first, Mapping):
        raise ValueError("invalid candidate in Google response")
    content = first.get("content")
    if not isinstance(content, Mapping):
        raise ValueError("missing content in Google response")
    parts_list = content.get("parts")
    if not isinstance(parts_list, list) or not parts_list:
        raise ValueError("missing parts in Google response")
    texts = [
        str(part.get("text", ""))
        for part in parts_list
        if isinstance(part, Mapping) and isinstance(part.get("text"), str)
    ]
    joined = "\n".join(t for t in texts if t).strip()
    if not joined:
        raise ValueError("missing text parts in Google response")
    return joined


def _parse_retry_after(headers: Mapping[str, str] | None) -> float:
    if not headers:
        return _DEFAULT_RETRY_AFTER_SECONDS
    raw = headers.get("Retry-After") or headers.get("retry-after")
    if not raw:
        return _DEFAULT_RETRY_AFTER_SECONDS
    try:
        delay = float(raw.strip())
    except ValueError:
        return _DEFAULT_RETRY_AFTER_SECONDS
    if delay < 0:
        return 0.0
    return min(delay, _MAX_RETRY_AFTER_SECONDS)


def _invoke_ci_reviewer_http(
    spec: CiReviewerSpec,
    api_key: str,
    prompt_text: str,
    *,
    max_output_tokens: int,
    timeout_seconds: int,
    http_opener: HttpOpener | None = None,
    sleep_fn: SleepFn | None = None,
) -> tuple[str | None, str | None]:
    opener = urllib.request.urlopen if http_opener is None else http_opener
    sleeper = time.sleep if sleep_fn is None else sleep_fn
    req, _url = _build_provider_request(
        spec,
        api_key,
        prompt_text,
        max_output_tokens=max_output_tokens,
    )

    last_error = ""
    for attempt in range(2):
        try:
            with opener(req, timeout=timeout_seconds) as resp:
                raw_bytes = resp.read()
            decoded = raw_bytes.decode("utf-8", errors="replace")
            parsed = json.loads(decoded)
            return _extract_provider_text(spec.provider, parsed), None
        except urllib.error.HTTPError as exc:
            status = getattr(exc, "code", 0)
            safe_reason = _redact_secret(str(getattr(exc, "reason", exc)), api_key)
            last_error = f"HTTP {status} ({safe_reason})"
            if attempt == 0 and (status == 429 or 500 <= status < 600):
                sleeper(_parse_retry_after(getattr(exc, "headers", None)))
                continue
            return (
                None,
                f"CI reviewer {spec.id} API request failed ({last_error}); "
                f"fix: verify {spec.api_key_env}, provider settings, and re-run the review job",
            )
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            safe_exc = _redact_secret(str(exc), api_key)
            return (
                None,
                f"CI reviewer {spec.id} network/timeout error ({safe_exc}); "
                "fix: re-run the review job or increase autonomy.ci_review.timeout_seconds",
            )
        except (json.JSONDecodeError, ValueError) as exc:
            safe_exc = _redact_secret(str(exc), api_key)
            return (
                None,
                f"CI reviewer {spec.id} returned unreadable JSON response ({safe_exc}); "
                "fix: check autonomy.ci_review.reviewers configuration and re-run",
            )

    return (
        None,
        f"CI reviewer {spec.id} API request failed ({last_error}); "
        "fix: re-run the review job or check provider rate limits",
    )


def _check_pr_review_rate_limit(
    repo_root: Path,
    policy: Policy,
    *,
    pr_number: str,
    gh_runner: GhRunner,
    env: Mapping[str, str],
) -> str | None:
    slug = _resolve_github_slug(repo_root, env=env)
    if slug is None:
        return (
            "unable to resolve GitHub owner/repo for PR comment rate-limit check; "
            "fix: set GITHUB_REPOSITORY or configure a GitHub 'origin' remote"
        )
    owner, repo = slug
    rc, stdout, stderr = gh_runner(
        ["api", f"repos/{owner}/{repo}/issues/{pr_number}/comments"],
        repo_root,
    )
    if rc != 0:
        detail = stderr.strip() or stdout.strip() or f"exit {rc}"
        return (
            f"failed to query PR #{pr_number} comments via gh ({detail}); "
            "fix: ensure GH_TOKEN has pull-requests read/write access"
        )
    try:
        comments = json.loads(stdout or "[]")
    except json.JSONDecodeError as exc:
        return (
            f"invalid JSON from gh PR comments API ({exc}); "
            "fix: re-run the CI review workflow"
        )
    if not isinstance(comments, list):
        return (
            "unexpected non-list response from gh PR comments API; "
            "fix: re-run the CI review workflow"
        )
    prior_count = sum(
        1
        for item in comments
        if isinstance(item, Mapping)
        and isinstance(item.get("body"), str)
        and CI_REVIEW_COMMENT_MARKER in item["body"]
    )
    limit = policy.autonomy.ci_review.max_reviews_per_pr
    if prior_count >= limit:
        return (
            f"PR #{pr_number} reached CI review cap ({prior_count}/{limit}); "
            f"fix: review findings manually or increase autonomy.ci_review.max_reviews_per_pr"
        )
    return None


def _post_ci_review_comment(
    repo_root: Path,
    *,
    pr_number: str,
    verdict: ReviewVerdict,
    fingerprint: str,
    gh_runner: GhRunner,
) -> str | None:
    body_text = verdict.body.strip() or "No findings reported."
    comment_lines = [
        CI_REVIEW_COMMENT_MARKER,
        f"**CI Review (`{verdict.reviewer or 'unknown'}`):** `{verdict.verdict}`",
        f"- **Range Fingerprint:** `{fingerprint}`",
        "",
        body_text,
    ]
    rc, _stdout, stderr = gh_runner(
        ["pr", "comment", pr_number, "--body", "\n".join(comment_lines)],
        repo_root,
    )
    if rc != 0:
        detail = stderr.strip() or f"exit {rc}"
        return (
            f"warning: failed to post CI review comment on PR #{pr_number} ({detail}); "
            "fix: verify pull-requests: write permission on workflow token"
        )
    return None


def auto_ci_review(
    repo_root: Path,
    policy: Policy,
    *,
    base: str,
    head_ref: str | None = None,
    pr_number: str | None = None,
    comment: bool = False,
    http_opener: HttpOpener | None = None,
    gh_runner: GhRunner | None = None,
    sleep_fn: SleepFn | None = None,
    env: Mapping[str, str] | None = None,
) -> CiReviewResult:
    """Run headless CI cross-vendor review for autonomous PRs."""
    active_env = os.environ if env is None else env
    cleaned_head = (head_ref or "").strip()

    if not policy.autonomy.enabled:
        return CiReviewResult(
            passed=True,
            skipped=True,
            message="ci-review skipped: autonomy is disabled in .blueprint.json",
        )
    if "ci" not in policy.autonomy.review_gates:
        return CiReviewResult(
            passed=True,
            skipped=True,
            message="ci-review skipped: 'ci' is not in autonomy.review_gates",
        )
    if not cleaned_head.startswith(policy.autonomy.branch_prefix):
        return CiReviewResult(
            passed=True,
            skipped=True,
            message=(
                f"ci-review skipped: head_ref {cleaned_head!r} does not match "
                f"{policy.autonomy.branch_prefix!r} (human PR pass-through)"
            ),
        )

    pre_findings = verify_autonomous_pr(
        repo_root,
        policy,
        base=base,
        head_ref=cleaned_head,
        env=active_env,
    )
    if has_blocking_findings(pre_findings):
        return CiReviewResult(
            passed=False,
            message=format_findings(pre_findings),
        )

    runner = _default_gh_runner if gh_runner is None else gh_runner
    effective_pr = (
        pr_number.strip()
        if pr_number is not None and pr_number.strip()
        else active_env.get("GITHUB_PR_NUMBER", "").strip()
    )
    if effective_pr:
        rate_err = _check_pr_review_rate_limit(
            repo_root,
            policy,
            pr_number=effective_pr,
            gh_runner=runner,
            env=active_env,
        )
        if rate_err is not None:
            return CiReviewResult(passed=False, message=rate_err)

    pr_head = _resolve_pr_head_commit(repo_root, env=active_env)
    anchor = (
        EMPTY_TREE_SHA
        if base == EMPTY_TREE_SHA
        else get_merge_base(repo_root, base, pr_head)
    )
    commit_msg = run_git(["log", "-1", "--format=%B", pr_head], cwd=repo_root).stdout
    trailers = parse_commit_trailers(commit_msg)
    range_fp = compute_range_fingerprint(repo_root, base, pr_head)

    prompt_text, prompt_err = _build_ci_review_prompt(
        repo_root,
        anchor=anchor,
        spec_rel=trailers.get("AI-Spec", ""),
        trailers=trailers,
        fingerprint=range_fp.fingerprint,
        max_diff_bytes=policy.autonomy.ci_review.max_diff_bytes,
        head_commit=pr_head,
    )
    if prompt_err is not None or prompt_text is None:
        return CiReviewResult(
            passed=False,
            message=prompt_err or "unable to build CI review prompt; fix: check diff and spec",
        )

    ai_executor = trailers.get("AI-Executor", "")
    selected, api_key, select_err = _select_ci_reviewer(policy, ai_executor, active_env)
    if select_err is not None or selected is None or api_key is None:
        return CiReviewResult(
            passed=False,
            message=select_err or "unable to select CI reviewer; fix: check autonomy.ci_review",
        )

    model_text, http_err = _invoke_ci_reviewer_http(
        selected,
        api_key,
        prompt_text,
        max_output_tokens=policy.autonomy.ci_review.max_output_tokens,
        timeout_seconds=policy.autonomy.ci_review.timeout_seconds,
        http_opener=http_opener,
        sleep_fn=sleep_fn,
    )
    if http_err is not None or model_text is None:
        return CiReviewResult(
            passed=False,
            message=http_err or "CI reviewer request failed; fix: re-run the review job",
            reviewer=selected.id,
        )

    try:
        verdict = parse_reviewer_stdout(
            model_text,
            expected_fingerprint=range_fp.fingerprint,
            configured_reviewer=selected.id,
            executor=ai_executor,
        )
    except ReviewError as exc:
        return CiReviewResult(
            passed=False,
            message=(
                f"invalid CI reviewer output from {selected.id} ({exc}); "
                "fix: ensure the configured reviewer returns valid YAML front-matter "
                "(verdict: pass|fail, cross-vendor reviewer, matching diff_sha256)"
            ),
            reviewer=selected.id,
        )

    warnings: list[str] = []
    if comment and effective_pr:
        comment_warn = _post_ci_review_comment(
            repo_root,
            pr_number=effective_pr,
            verdict=verdict,
            fingerprint=range_fp.fingerprint,
            gh_runner=runner,
        )
        if comment_warn is not None:
            warnings.append(comment_warn)

    if verdict.verdict == "fail":
        findings_body = verdict.body.strip()
        msg_parts = [f"CI review failed ({verdict.reviewer}): verdict: fail"]
        if findings_body:
            msg_parts.append(findings_body)
        msg_parts.append(
            "fix: address the review findings above, run 'ai-guard verify', and re-ship via 'ai-guard auto ship'."
        )
        return CiReviewResult(
            passed=False,
            message="\n".join(msg_parts),
            verdict=verdict,
            reviewer=verdict.reviewer,
            warnings=tuple(warnings),
        )

    return CiReviewResult(
        passed=True,
        message=(
            f"CI review passed ({verdict.reviewer}, fingerprint={range_fp.fingerprint[:12]})."
        ),
        verdict=verdict,
        reviewer=verdict.reviewer,
        warnings=tuple(warnings),
    )
