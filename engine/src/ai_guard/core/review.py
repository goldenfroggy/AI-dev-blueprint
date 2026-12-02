"""Review bundle generation and REVIEW.md verdict validation."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from ai_guard.core.frontmatter import FrontmatterError, parse_frontmatter
from ai_guard.core.gitutil import git_diff_from_base, list_untracked_files
from ai_guard.core.globs import match_glob, normalize_path
from ai_guard.core.guardrails import Finding
from ai_guard.core.state import StateError, TaskState

REVIEW_BUNDLE_REL_PATH = Path(".verify") / "REVIEW_BUNDLE.md"
REVIEW_REL_PATH = Path(".verify") / "REVIEW.md"
REVIEW_PROMPT_REL_PATH = Path("docs") / "prompts" / "02-review.md"
ARCHITECTURE_REL_PATH = Path("docs") / "ARCHITECTURE.md"
_REPORT_REL_PATH = Path(".verify") / "REPORT.md"
_BINARY_SCAN_BYTES = 8000
_BACKTICK_RUN_RE = re.compile(r"`+")
_MISSING_ARCHITECTURE_NOTE = "_docs/ARCHITECTURE.md not present in repository._"

_FALLBACK_INSTRUCTIONS = (
    "Review the embedded Spec, Architecture, Verify report, and Diff in a fresh context.\n"
    "Check spec conformance, test quality, scope adherence, architecture boundaries, "
    "and clean code. Write `.verify/REVIEW.md` using the required output format below."
)

_REQUIRED_OUTPUT_TEMPLATE = """```markdown
---
verdict: pass
reviewer: <vendor/model>
diff_sha256: <fingerprint from the bundle>
---
## Findings
...
```"""


class ReviewError(ValueError):
    """Raised when REVIEW.md or bundle inputs cannot be read or parsed."""


@dataclass(frozen=True, slots=True)
class ReviewVerdict:
    """Parsed front-matter and body from .verify/REVIEW.md."""

    verdict: str
    reviewer: str | None
    diff_sha256: str
    body: str


def review_bundle_path(repo_root: Path) -> Path:
    """Return the path to .verify/REVIEW_BUNDLE.md."""
    return repo_root / REVIEW_BUNDLE_REL_PATH


def review_path(repo_root: Path) -> Path:
    """Return the path to .verify/REVIEW.md."""
    return repo_root / REVIEW_REL_PATH


def delete_review(repo_root: Path) -> bool:
    """Delete .verify/REVIEW.md if it exists; return True if removed."""
    target = review_path(repo_root)
    if target.is_file():
        target.unlink()
        return True
    return False


def extract_vendor(model_id: str | None) -> str | None:
    """Extract the lowercase vendor prefix before '/' from a vendor/model identifier."""
    if not model_id or "/" not in model_id:
        return None
    vendor = model_id.split("/", 1)[0].strip().lower()
    return vendor or None


def _format_untracked_file_diff(repo_root: Path, rel_path: str) -> str:
    norm = normalize_path(rel_path)
    full_path = repo_root / norm
    if not full_path.is_file():
        return ""
    raw = full_path.read_bytes()
    header = [f"diff --git a/{norm} b/{norm}", "new file mode 100644"]
    if b"\x00" in raw[:_BINARY_SCAN_BYTES]:
        header.append(f"Binary files /dev/null and b/{norm} differ")
        return "\n".join(header) + "\n"

    text = raw.decode("utf-8", errors="replace")
    lines = text.splitlines()
    header.extend(["--- /dev/null", f"+++ b/{norm}"])
    if lines:
        header.append(f"@@ -0,0 +1,{len(lines)} @@")
        header.extend(f"+{line}" for line in lines)
    return "\n".join(header) + "\n"


def build_review_diff(repo_root: Path, base: str) -> str:
    """Build combined unified diff from base plus untracked non-ignored files."""
    parts: list[str] = []
    tracked_diff = git_diff_from_base(repo_root, base)
    if tracked_diff:
        parts.append(tracked_diff.rstrip("\n") + "\n")

    for rel_path in sorted(list_untracked_files(repo_root)):
        if match_glob(rel_path, ".verify/**"):
            continue
        untracked_diff = _format_untracked_file_diff(repo_root, rel_path)
        if untracked_diff:
            parts.append(untracked_diff)

    return "".join(parts)


def _fence_for_text(text: str) -> str:
    max_run = max((len(m.group(0)) for m in _BACKTICK_RUN_RE.finditer(text)), default=0)
    return "`" * max(3, max_run + 1)


def write_review_bundle(
    repo_root: Path,
    state: TaskState,
    fingerprint: str,
) -> Path:
    """Write self-contained .verify/REVIEW_BUNDLE.md for an independent reviewer."""
    if not state.spec or not state.base:
        raise StateError(
            "Active Tier 2 state missing spec/base metadata (run 'ai-guard task done --abort' to reset)"
        )

    prompt_file = repo_root / REVIEW_PROMPT_REL_PATH
    if prompt_file.is_file():
        instructions = prompt_file.read_text(encoding="utf-8").strip()
    else:
        instructions = _FALLBACK_INSTRUCTIONS

    spec_file = repo_root / normalize_path(state.spec)
    if not spec_file.is_file():
        raise ReviewError(f"Spec file not found: {state.spec}")
    spec_text = spec_file.read_text(encoding="utf-8").strip()

    arch_file = repo_root / ARCHITECTURE_REL_PATH
    if arch_file.is_file():
        arch_text = arch_file.read_text(encoding="utf-8").strip()
    else:
        arch_text = _MISSING_ARCHITECTURE_NOTE

    rep_file = repo_root / _REPORT_REL_PATH
    if not rep_file.is_file():
        raise ReviewError(".verify/REPORT.md not found; run ai-guard verify first")
    report_text = rep_file.read_text(encoding="utf-8").strip()

    diff_text = build_review_diff(repo_root, state.base).rstrip("\n")
    diff_fence = _fence_for_text(diff_text)

    sections = [
        "# Review bundle",
        f"fingerprint: {fingerprint}   (copy into REVIEW.md as diff_sha256)",
        "",
        "## Instructions",
        instructions,
        "",
        "## Spec",
        spec_text,
        "",
        "## Architecture",
        arch_text,
        "",
        "## Verify report",
        report_text,
        "",
        "## Diff",
        f"{diff_fence}diff",
        diff_text,
        diff_fence,
        "",
        "## Required output",
        _REQUIRED_OUTPUT_TEMPLATE,
        "",
    ]

    target = review_bundle_path(repo_root)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write("\n".join(sections))
    return target


def read_review_verdict(repo_root: Path) -> ReviewVerdict:
    """Read and validate .verify/REVIEW.md front-matter."""
    target = review_path(repo_root)
    try:
        raw = target.read_text(encoding="utf-8")
    except OSError as exc:
        raise ReviewError(f"Unable to read {target}: {exc}") from exc

    try:
        data, body = parse_frontmatter(raw)
    except FrontmatterError as exc:
        raise ReviewError(f"{target}: {exc}") from exc

    verdict = data.get("verdict")
    if not isinstance(verdict, str) or not verdict:
        raise ReviewError(f"{target}: missing or invalid string key 'verdict'")

    diff_sha256 = data.get("diff_sha256")
    if not isinstance(diff_sha256, str) or not diff_sha256:
        raise ReviewError(f"{target}: missing or invalid string key 'diff_sha256'")

    reviewer_raw = data.get("reviewer")
    if reviewer_raw is not None and not isinstance(reviewer_raw, str):
        raise ReviewError(f"{target}: 'reviewer' must be a string")

    return ReviewVerdict(
        verdict=verdict,
        reviewer=reviewer_raw if reviewer_raw else None,
        diff_sha256=diff_sha256,
        body=body,
    )


def check_review_gate(
    repo_root: Path,
    state: TaskState,
    current_fingerprint: str,
) -> tuple[Finding, ...]:
    """Validate .verify/REVIEW.md for Tier 2 pre-commit and emit cross-vendor notice."""
    target = review_path(repo_root)
    rel = ".verify/REVIEW.md"
    if not target.is_file():
        return (
            Finding(
                rule="review",
                message=".verify/REVIEW.md missing: run task review and write verdict",
                path=rel,
                hint=(
                    "Run 'ai-guard task review' to generate .verify/REVIEW_BUNDLE.md, "
                    "then have [Reviewer] write .verify/REVIEW.md with verdict: pass "
                    "and the bundle fingerprint."
                ),
            ),
        )

    try:
        review = read_review_verdict(repo_root)
    except ReviewError as exc:
        return (
            Finding(
                rule="review",
                message=str(exc),
                path=rel,
                hint=(
                    "Fix .verify/REVIEW.md front-matter (required keys: verdict, diff_sha256) "
                    "using the template in .verify/REVIEW_BUNDLE.md."
                ),
            ),
        )

    findings: list[Finding] = []
    if review.verdict != "pass":
        findings.append(
            Finding(
                rule="review",
                message=f"REVIEW.md verdict is {review.verdict!r} (expected 'pass')",
                path=rel,
                hint=(
                    "Run 'ai-guard task resume', fix the review findings, "
                    "re-run 'ai-guard verify', then run 'ai-guard task review' for a fresh review."
                ),
            )
        )
    if review.diff_sha256 != current_fingerprint:
        findings.append(
            Finding(
                rule="review",
                message="REVIEW.md diff_sha256 does not match current fingerprint",
                path=rel,
                hint=(
                    "Run 'ai-guard verify' and 'ai-guard task review', then have [Reviewer] "
                    "update .verify/REVIEW.md with the new bundle fingerprint."
                ),
            )
        )

    exec_vendor = extract_vendor(state.executor)
    rev_vendor = extract_vendor(review.reviewer)
    if exec_vendor is not None and rev_vendor is not None and exec_vendor == rev_vendor:
        findings.append(
            Finding(
                rule="review-vendor",
                message=(
                    f"executor ({state.executor}) and reviewer ({review.reviewer}) "
                    f"share vendor {exec_vendor!r}"
                ),
                path=rel,
                notice=True,
            )
        )

    return tuple(findings)
