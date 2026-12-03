"""Adapter registry, sync, and drift detection helpers."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from ai_guard.adapters.antigravity import AntigravityAdapter
from ai_guard.adapters.base import Adapter
from ai_guard.adapters.claude import ClaudeAdapter
from ai_guard.adapters.codex import CodexAdapter
from ai_guard.adapters.cursor import CursorAdapter
from ai_guard.adapters.gemini_cli import GeminiCliAdapter
from ai_guard.adapters.generic import GenericAdapter
from ai_guard.adapters.opencode import OpenCodeAdapter
from ai_guard.core.globs import normalize_path
from ai_guard.core.policy import Policy

if TYPE_CHECKING:
    from ai_guard.core.guardrails import Finding

ADAPTER_REGISTRY: dict[str, Adapter] = {
    "generic": GenericAdapter(),
    "claude": ClaudeAdapter(),
    "antigravity": AntigravityAdapter(),
    "gemini_cli": GeminiCliAdapter(),
    "codex": CodexAdapter(),
    "cursor": CursorAdapter(),
    "opencode": OpenCodeAdapter(),
}
KNOWN_HARNESSES: frozenset[str] = frozenset(ADAPTER_REGISTRY)

DRIFT_FIX_HINT = (
    "run 'ai-guard unlock && ai-guard adapters sync && ai-guard lock' "
    "(or revert manual edits to generated files)"
)


@dataclass(frozen=True, slots=True)
class AdapterSyncResult:
    """Outcome of running ai-guard adapters sync."""

    passed: bool
    written: tuple[str, ...]
    unchanged: tuple[str, ...]
    deleted: tuple[str, ...]
    errors: tuple[str, ...]


def get_adapter(name: str) -> Adapter:
    """Return the registered adapter for name or raise KeyError."""
    if name not in ADAPTER_REGISTRY:
        raise KeyError(f"Unknown harness adapter: {name!r}")
    return ADAPTER_REGISTRY[name]


def enabled_owned_paths(harnesses: Sequence[str]) -> tuple[str, ...]:
    """Return deduplicated owned_paths across all enabled harnesses in order."""
    ordered: list[str] = []
    seen: set[str] = set()
    for harness in harnesses:
        adapter = ADAPTER_REGISTRY.get(harness)
        if adapter is None:
            continue
        for path in adapter.owned_paths():
            norm = normalize_path(path)
            if norm and norm not in seen:
                ordered.append(norm)
                seen.add(norm)
    return tuple(ordered)


def all_known_owned_paths() -> tuple[str, ...]:
    """Return deduplicated owned_paths across all registered adapters in order."""
    return enabled_owned_paths(tuple(ADAPTER_REGISTRY))


def desired_adapter_files(policy: Policy) -> dict[str, str]:
    """Build deterministic mapping of repo-relative path to content for enabled harnesses."""
    desired: dict[str, str] = {}
    for harness in policy.harnesses:
        adapter = get_adapter(harness)
        for raw_path, content in adapter.files(policy).items():
            norm = normalize_path(raw_path)
            if norm:
                desired[norm] = content
    return desired


def _normalize_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _readonly_error(rel_path: str) -> str:
    return (
        f"{rel_path} is read-only; run 'ai-guard unlock', "
        "then 'ai-guard adapters sync', then 'ai-guard lock'"
    )


def _prune_empty_parents(path: Path, repo_root: Path) -> None:
    parent = path.parent
    while parent != repo_root:
        try:
            parent.rmdir()
        except OSError:
            break
        parent = parent.parent


def check_adapter_drift(repo_root: Path, policy: Policy) -> tuple[Finding, ...]:
    """Return adapter-drift findings for missing, modified, or stale generated files."""
    from ai_guard.core.guardrails import Finding

    desired = desired_adapter_files(policy)
    stale_candidates = [p for p in all_known_owned_paths() if p not in desired]
    findings: list[Finding] = []

    for rel, expected in desired.items():
        target = repo_root / rel
        if target.is_dir():
            findings.append(
                Finding(
                    rule="adapter-drift",
                    message="generated adapter path is a directory",
                    path=rel,
                    hint=DRIFT_FIX_HINT,
                )
            )
            continue
        if not target.is_file():
            findings.append(
                Finding(
                    rule="adapter-drift",
                    message="missing generated adapter file",
                    path=rel,
                    hint=DRIFT_FIX_HINT,
                )
            )
            continue
        try:
            actual = target.read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError):
            findings.append(
                Finding(
                    rule="adapter-drift",
                    message="generated adapter file differs from expected",
                    path=rel,
                    hint=DRIFT_FIX_HINT,
                )
            )
            continue
        if _normalize_newlines(actual) != _normalize_newlines(expected):
            findings.append(
                Finding(
                    rule="adapter-drift",
                    message="generated adapter file differs from expected",
                    path=rel,
                    hint=DRIFT_FIX_HINT,
                )
            )

    for rel in stale_candidates:
        target = repo_root / rel
        if target.is_file():
            findings.append(
                Finding(
                    rule="adapter-drift",
                    message="stale generated adapter file (harness disabled)",
                    path=rel,
                    hint=DRIFT_FIX_HINT,
                )
            )

    return tuple(findings)


def sync_adapters(repo_root: Path, policy: Policy) -> AdapterSyncResult:
    """Write desired adapter files and delete stale files from disabled harnesses."""
    from ai_guard.core.lock import is_file_writable

    desired = desired_adapter_files(policy)
    stale_candidates = [p for p in all_known_owned_paths() if p not in desired]
    errors: list[str] = []

    for rel in desired:
        target = repo_root / rel
        if target.is_dir():
            errors.append(
                f"{rel} is a directory; remove or rename it, then run 'ai-guard adapters sync'"
            )
        elif target.is_file() and not is_file_writable(target):
            errors.append(_readonly_error(rel))

    for rel in stale_candidates:
        target = repo_root / rel
        if target.is_file() and not is_file_writable(target):
            errors.append(_readonly_error(rel))

    if errors:
        return AdapterSyncResult(
            passed=False,
            written=(),
            unchanged=(),
            deleted=(),
            errors=tuple(errors),
        )

    written: list[str] = []
    unchanged: list[str] = []
    deleted: list[str] = []

    for rel, content in desired.items():
        target = repo_root / rel
        encoded = content.encode("utf-8")
        try:
            if target.is_file() and target.read_bytes() == encoded:
                unchanged.append(rel)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("w", encoding="utf-8", newline="\n") as handle:
                handle.write(content)
            written.append(rel)
        except PermissionError:
            return AdapterSyncResult(
                passed=False,
                written=tuple(written),
                unchanged=tuple(unchanged),
                deleted=tuple(deleted),
                errors=(_readonly_error(rel),),
            )

    for rel in stale_candidates:
        target = repo_root / rel
        if target.is_file():
            try:
                target.unlink()
            except PermissionError:
                return AdapterSyncResult(
                    passed=False,
                    written=tuple(written),
                    unchanged=tuple(unchanged),
                    deleted=tuple(deleted),
                    errors=(_readonly_error(rel),),
                )
            deleted.append(rel)
            _prune_empty_parents(target, repo_root)

    return AdapterSyncResult(
        passed=True,
        written=tuple(written),
        unchanged=tuple(unchanged),
        deleted=tuple(deleted),
        errors=(),
    )


def format_sync_result(result: AdapterSyncResult) -> str:
    """Format AdapterSyncResult for CLI stdout/stderr."""
    if not result.passed:
        return "\n".join(result.errors)
    lines = [
        f"Synced adapters: {len(result.written)} written, "
        f"{len(result.unchanged)} unchanged, {len(result.deleted)} deleted."
    ]
    for path in result.written:
        lines.append(f"  written: {path}")
    for path in result.deleted:
        lines.append(f"  deleted: {path}")
    return "\n".join(lines)
