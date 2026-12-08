"""Spec parsing, Tier 2 scope/immutability gate, Tier 1 budget, and PreEdit rules."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from ai_guard.core.frontmatter import FrontmatterError, parse_frontmatter
from ai_guard.core.globs import match_any, match_glob, normalize_path
from ai_guard.core.guardrails import Finding, get_protected_patterns
from ai_guard.core.policy import Policy
from ai_guard.core.state import StateError, TaskState

_BINARY_SCAN_BYTES = 8000
_VALID_STATUSES: frozenset[str] = frozenset({"DRAFT", "APPROVED"})
_REVIEW_FILE_PATH = ".verify/REVIEW.md"


class SpecError(ValueError):
    """Raised when a spec file is missing, unreadable, or fails validation."""


@dataclass(frozen=True, slots=True)
class TouchRule:
    """Single parsed entry from a spec's `touch` list."""

    pattern: str
    allow_create: bool
    raw: str


@dataclass(frozen=True, slots=True)
class SpecData:
    """Validated Tier 2 spec front-matter, digest, and markdown body."""

    path: str
    status: Literal["DRAFT", "APPROVED"]
    tier: int
    touch: tuple[TouchRule, ...]
    sha256: str
    body: str


@dataclass(frozen=True, slots=True)
class PreEditDecision:
    """PreEdit rule evaluation result consumed by harness adapters."""

    action: Literal["neutral", "deny"]
    reason: str = ""


def compute_file_sha256(path: Path) -> str:
    """Return the hex SHA-256 digest of a file's raw bytes."""
    import hashlib

    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError as exc:
        raise SpecError(f"Unable to read {path}: {exc}") from exc


def _parse_touch_rules(raw_touch: object, *, source: str) -> tuple[TouchRule, ...]:
    if not isinstance(raw_touch, list) or not raw_touch:
        raise SpecError(f"{source}: 'touch' must be a non-empty list of globs")

    rules: list[TouchRule] = []
    for idx, item in enumerate(raw_touch):
        if not isinstance(item, str) or not item.strip():
            raise SpecError(f"{source}: touch[{idx}] must be a non-empty string")
        stripped = item.strip()
        allow_create = stripped.startswith("+")
        raw_pattern = stripped[1:].strip() if allow_create else stripped
        pattern = normalize_path(raw_pattern)
        if not pattern:
            raise SpecError(f"{source}: touch[{idx}] has empty glob pattern")
        rules.append(TouchRule(pattern=pattern, allow_create=allow_create, raw=stripped))
    return tuple(rules)


def parse_spec(
    text: str,
    *,
    path: str = "<spec>",
    sha256: str = "",
) -> SpecData:
    """Parse and validate Tier 2 spec markdown front-matter."""
    try:
        data, body = parse_frontmatter(text)
    except FrontmatterError as exc:
        raise SpecError(f"{path}: {exc}") from exc

    status = data.get("status")
    if not isinstance(status, str) or status not in _VALID_STATUSES:
        raise SpecError(f"{path}: 'status' must be 'DRAFT' or 'APPROVED'")

    tier_raw = data.get("tier")
    if tier_raw != "2":
        raise SpecError(f"{path}: 'tier' must be 2")

    touch = _parse_touch_rules(data.get("touch"), source=path)
    if sha256:
        digest = sha256
    else:
        import hashlib

        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()

    return SpecData(
        path=normalize_path(path),
        status=status,  # type: ignore[arg-type]
        tier=2,
        touch=touch,
        sha256=digest,
        body=body,
    )


def load_spec(repo_root: Path, spec_rel_path: str) -> SpecData:
    """Read, hash, and validate a spec file relative to repo_root."""
    norm = normalize_path(spec_rel_path)
    if not norm:
        raise SpecError("Spec path must not be empty")

    resolved_root = repo_root.resolve()
    full_path = (resolved_root / norm).resolve()
    if not full_path.is_relative_to(resolved_root):
        raise SpecError(f"{spec_rel_path}: spec path escapes repository root")
    if not full_path.is_file():
        raise SpecError(f"{norm}: spec file not found")

    try:
        raw_bytes = full_path.read_bytes()
    except OSError as exc:
        raise SpecError(f"Unable to read {norm}: {exc}") from exc

    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SpecError(f"{norm}: spec must be valid UTF-8: {exc}") from exc

    import hashlib

    sha256 = hashlib.sha256(raw_bytes).hexdigest()
    return parse_spec(text, path=norm, sha256=sha256)


def is_path_in_touch_scope(
    path: str,
    touch: Sequence[TouchRule],
    *,
    is_new: bool,
) -> bool:
    """Return True if path is permitted by touch rules for create vs modify/delete."""
    norm = normalize_path(path)
    if not norm:
        return False
    for rule in touch:
        if is_new and not rule.allow_create:
            continue
        if match_glob(norm, rule.pattern):
            return True
    return False


def _ancestry_notice(repo_root: Path, base: str | None) -> list[Finding]:
    if not base:
        return []
    from ai_guard.core.gitutil import is_ancestor

    if is_ancestor(repo_root, base, "HEAD"):
        return []
    return [
        Finding(
            rule="task-base",
            message=f"HEAD is not a descendant of task base {base[:12]}",
            notice=True,
        )
    ]


def check_spec_gate(repo_root: Path, state: TaskState) -> tuple[Finding, ...]:
    """Verify Tier 2 spec immutability and touch scope relative to task base."""
    if not state.spec or not state.spec_sha256 or not state.base:
        raise StateError(
            "Active Tier 2 state missing spec/base metadata (run 'ai-guard task done --abort' to reset)"
        )

    findings = _ancestry_notice(repo_root, state.base)
    spec_norm = normalize_path(state.spec)
    spec_file = repo_root / spec_norm

    spec_modified_hint = (
        f"Revert {spec_norm} (git checkout -- {spec_norm}), or ask a human to run "
        "'ai-guard task done --abort', update the spec, and restart the task."
    )
    spec_modified = False
    if not spec_file.is_file():
        spec_modified = True
        findings.append(
            Finding(
                rule="spec-gate",
                message="approved spec modified",
                path=spec_norm,
                hint=spec_modified_hint,
            )
        )
    else:
        current_sha = compute_file_sha256(spec_file)
        if current_sha != state.spec_sha256:
            spec_modified = True
            findings.append(
                Finding(
                    rule="spec-gate",
                    message="approved spec modified",
                    path=spec_norm,
                    hint=spec_modified_hint,
                )
            )

    if not spec_file.is_file():
        return tuple(findings)

    try:
        spec_data = load_spec(repo_root, spec_norm)
    except SpecError:
        if spec_modified:
            return tuple(findings)
        raise

    from ai_guard.core.gitutil import diff_name_status, list_untracked_files

    changed: dict[str, str] = {}
    for status, path in diff_name_status(repo_root, state.base):
        changed[path] = status
    for path in list_untracked_files(repo_root):
        changed.setdefault(path, "?")

    for path in sorted(changed):
        if match_glob(path, ".verify/**"):
            continue
        if spec_modified and path == spec_norm:
            continue
        is_new = changed[path] in ("A", "?")
        if not is_path_in_touch_scope(path, spec_data.touch, is_new=is_new):
            if is_new and is_path_in_touch_scope(path, spec_data.touch, is_new=False):
                scope_hint = (
                    f"Delete new file '{path}' (touch glob lacks '+' create prefix) "
                    f"or ask a human to abort, add '+{path}' to spec touch, and restart."
                )
            elif is_new:
                scope_hint = (
                    f"Remove '{path}' or ask a human to abort the task, "
                    f"add '+{path}' to spec touch, and restart."
                )
            else:
                scope_hint = (
                    f"Revert '{path}' (git checkout -- {path}) or ask a human to abort "
                    f"the task, add '{path}' to spec touch, and restart."
                )
            findings.append(
                Finding(
                    rule="spec-gate",
                    message=f"out-of-scope: {path}",
                    path=path,
                    hint=scope_hint,
                )
            )

    return tuple(findings)


def _count_untracked_lines(path: Path) -> int:
    if not path.is_file():
        return 0
    raw = path.read_bytes()
    if b"\x00" in raw[:_BINARY_SCAN_BYTES]:
        return 0
    return len(raw.splitlines())


def check_tier1_budget(
    repo_root: Path,
    policy: Policy,
    state: TaskState,
) -> tuple[Finding, ...]:
    """Verify Tier 1 total changed + untracked line count stays within tier1_max_lines."""
    if not state.base:
        raise StateError(
            "Active Tier 1 state missing base commit (run 'ai-guard task done --abort' to reset)"
        )

    from ai_guard.core.gitutil import diff_numstat, list_untracked_files

    findings = _ancestry_notice(repo_root, state.base)
    numstat_entries = diff_numstat(repo_root, state.base)

    total_lines = 0
    seen_paths: set[str] = set()
    for entry in numstat_entries:
        seen_paths.add(entry.path)
        if match_glob(entry.path, ".verify/**"):
            continue
        if not entry.is_binary:
            total_lines += entry.added + entry.deleted

    for rel_path in list_untracked_files(repo_root):
        if rel_path in seen_paths or match_glob(rel_path, ".verify/**"):
            continue
        total_lines += _count_untracked_lines(repo_root / rel_path)

    if total_lines > policy.tier1_max_lines:
        findings.append(
            Finding(
                rule="tier1-budget",
                message=(
                    f"exceeds Tier 1 budget ({total_lines} > {policy.tier1_max_lines}): "
                    "write a Spec"
                ),
                hint=(
                    f"Trim the diff to <= {policy.tier1_max_lines} lines, or ask a human to "
                    "run 'ai-guard task done --abort', approve a Tier 2 spec in docs/specs/, "
                    "and run 'ai-guard task start <spec>'."
                ),
            )
        )

    return tuple(findings)


def run_task_gate(
    repo_root: Path,
    policy: Policy,
    state: TaskState,
) -> tuple[Finding, ...]:
    """Run the appropriate task gate (Tier 2 spec_gate or Tier 1 budget)."""
    if state.phase == "idle":
        return ()
    if state.tier == 2:
        return check_spec_gate(repo_root, state)
    if state.tier == 1:
        return check_tier1_budget(repo_root, policy, state)
    raise StateError(
        f"Invalid active task tier {state.tier!r} (run 'ai-guard task done --abort' to reset)"
    )


def pre_edit_decision(
    policy: Policy,
    state: TaskState,
    spec: SpecData | None,
    path: str,
    *,
    path_exists: bool,
    extra_protected: Sequence[str] = (),
    auto_active: bool = False,
) -> PreEditDecision:
    """Evaluate PreEdit rules for the current phase, lock state, and touch scope."""
    norm = normalize_path(path)
    if state.phase == "review":
        if state.auto:
            return PreEditDecision(
                "deny",
                "autonomous review phase: .verify/REVIEW.md is engine-written; "
                "run 'ai-guard auto review' or 'ai-guard task resume'.",
            )
        if norm == _REVIEW_FILE_PATH:
            return PreEditDecision("neutral")
        return PreEditDecision(
            "deny",
            f"review phase: only {_REVIEW_FILE_PATH} may be edited; "
            "run 'ai-guard task resume' first to edit code.",
        )

    if match_glob(norm, ".verify/**"):
        return PreEditDecision(
            "deny",
            ".verify/ artifacts are engine-managed; run 'ai-guard verify' or 'ai-guard task review' to update them.",
        )

    if not state.unlocked:
        if policy.autonomy.enabled and auto_active and norm == normalize_path(policy.autonomy.backlog):
            return PreEditDecision(
                "deny",
                f"autonomous backlog ({norm}) is locked during an active run; "
                "run 'ai-guard auto stop' and 'ai-guard unlock' to edit.",
            )
        protected_patterns = get_protected_patterns(policy, extra_protected=extra_protected)
        exact_extra = {normalize_path(p) for p in extra_protected if normalize_path(p)}
        if norm in exact_extra or match_any(norm, protected_patterns):
            return PreEditDecision(
                "deny",
                f"protected file: {norm}; ask a human to run 'ai-guard unlock' before editing.",
            )

    if state.phase == "execute" and state.tier == 2:
        if state.spec and norm == normalize_path(state.spec):
            return PreEditDecision(
                "deny",
                f"approved spec is immutable: {norm}; ask a human to abort and restart if spec changes are needed.",
            )
        if spec is None:
            return PreEditDecision(
                "deny",
                "active Tier 2 task has no loaded spec; run 'ai-guard task done --abort' and restart.",
            )
        is_new = not path_exists
        if not is_path_in_touch_scope(norm, spec.touch, is_new=is_new):
            if is_new and is_path_in_touch_scope(norm, spec.touch, is_new=False):
                return PreEditDecision(
                    "deny",
                    f"out-of-scope (new file requires +glob): {norm}; only touch-listed files may be created.",
                )
            return PreEditDecision(
                "deny",
                f"out-of-scope: {norm}; edit only files listed in spec touch or ask a human to update and restart.",
            )

    return PreEditDecision("neutral")
