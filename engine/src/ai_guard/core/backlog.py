"""Stdlib-only Markdown backlog queue parser and dependency validator."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from ai_guard.core.globs import normalize_path
from ai_guard.core.state import AutoState

_CHECKBOX_PREFIX_RE = re.compile(r"^\s*[-*]\s+\[")
_CHECKBOX_LINE_RE = re.compile(r"^\s*[-*]\s+\[(?P<mark>[^\]]*)\](?P<rest>.*)$")
_DEPENDS_CLAUSE_RE = re.compile(r"^\(\s*depends\s*:\s*(?P<deps>[^)]*)\)$")


class BacklogError(ValueError):
    """Raised when the autonomous backlog file is missing, malformed, or cyclic."""


@dataclass(frozen=True, slots=True)
class BacklogItem:
    """Single parsed task entry from docs/BACKLOG.md."""

    spec: str
    checked: bool
    depends: tuple[str, ...]
    line_no: int


def _strip_html_comments(line: str, *, in_comment: bool) -> tuple[str, bool]:
    """Strip HTML comments from a single line, tracking multi-line comment state."""
    out: list[str] = []
    pos = 0
    length = len(line)
    while pos < length:
        if in_comment:
            end_idx = line.find("-->", pos)
            if end_idx == -1:
                return "".join(out), True
            pos = end_idx + 3
            in_comment = False
        else:
            start_idx = line.find("<!--", pos)
            if start_idx == -1:
                out.append(line[pos:])
                break
            out.append(line[pos:start_idx])
            pos = start_idx + 4
            in_comment = True
    return "".join(out), in_comment


def _normalize_backlog_path(raw: str, *, source: str, line_no: int, label: str) -> str:
    cleaned = raw.strip()
    if not cleaned:
        raise BacklogError(
            f"{source}:{line_no}: missing {label}; fix: use '- [ ] docs/specs/<feature>.md'"
        )
    if any(ch.isspace() for ch in cleaned):
        raise BacklogError(
            f"{source}:{line_no}: invalid {label} {cleaned!r} (contains whitespace); "
            "fix: use a single repo-relative spec path and optional '(depends: a.md, b.md)'"
        )
    if cleaned.startswith("/") or cleaned.startswith("\\"):
        raise BacklogError(
            f"{source}:{line_no}: {label} {cleaned!r} must be repo-relative; "
            "fix: remove leading '/' or '\\'"
        )
    norm = normalize_path(cleaned)
    if not norm or norm == "." or norm.startswith("/"):
        raise BacklogError(
            f"{source}:{line_no}: invalid {label} {cleaned!r}; "
            "fix: provide a repo-relative path like 'docs/specs/feature.md'"
        )
    if len(norm) >= 2 and norm[0].isalpha() and norm[1] == ":":
        raise BacklogError(
            f"{source}:{line_no}: {label} {cleaned!r} must not contain a drive letter; "
            "fix: use a repo-relative path"
        )
    if ".." in norm.split("/"):
        raise BacklogError(
            f"{source}:{line_no}: {label} {cleaned!r} must not contain '..' segments; "
            "fix: use a repo-relative path"
        )
    return norm


def _parse_depends_clause(
    clause: str,
    *,
    source: str,
    line_no: int,
) -> tuple[str, ...]:
    match = _DEPENDS_CLAUSE_RE.match(clause)
    if match is None:
        raise BacklogError(
            f"{source}:{line_no}: malformed trailing metadata {clause!r}; "
            "fix: use '(depends: docs/specs/a.md, docs/specs/b.md)'"
        )
    raw_deps = match.group("deps").strip()
    if not raw_deps:
        raise BacklogError(
            f"{source}:{line_no}: empty '(depends: ...)' clause; "
            "fix: list at least one spec path or remove the clause"
        )

    deps: list[str] = []
    seen: set[str] = set()
    for token in raw_deps.split(","):
        if not token.strip():
            raise BacklogError(
                f"{source}:{line_no}: empty dependency entry in {clause!r}; "
                "fix: separate valid spec paths with commas"
            )
        dep = _normalize_backlog_path(
            token, source=source, line_no=line_no, label="dependency path"
        )
        if dep not in seen:
            seen.add(dep)
            deps.append(dep)
    return tuple(deps)


def _detect_cycle(items_by_spec: Mapping[str, BacklogItem]) -> list[str] | None:
    """Return a cycle path [a, b, ..., a] if dependencies form a cycle, else None."""
    state: dict[str, int] = {}  # 0/absent=unvisited, 1=visiting, 2=done
    stack: list[str] = []
    stack_pos: dict[str, int] = {}

    def _dfs(node: str) -> list[str] | None:
        state[node] = 1
        stack_pos[node] = len(stack)
        stack.append(node)
        for dep in items_by_spec[node].depends:
            dep_state = state.get(dep, 0)
            if dep_state == 1:
                start_idx = stack_pos[dep]
                return [*stack[start_idx:], dep]
            if dep_state == 0:
                found = _dfs(dep)
                if found is not None:
                    return found
        stack.pop()
        stack_pos.pop(node, None)
        state[node] = 2
        return None

    for spec in items_by_spec:
        if state.get(spec, 0) == 0:
            found = _dfs(spec)
            if found is not None:
                return found
    return None


def parse_backlog(text: str, *, source: str = "docs/BACKLOG.md") -> tuple[BacklogItem, ...]:
    """Parse and validate a Markdown backlog queue."""
    items: list[BacklogItem] = []
    seen_lines: dict[str, int] = {}
    in_comment = False

    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        cleaned_line, in_comment = _strip_html_comments(raw_line, in_comment=in_comment)
        if not _CHECKBOX_PREFIX_RE.match(cleaned_line):
            continue

        match = _CHECKBOX_LINE_RE.match(cleaned_line)
        if match is None:
            raise BacklogError(
                f"{source}:{line_no}: malformed checkbox entry (missing ']'); "
                "fix: use '- [ ] docs/specs/<feature>.md'"
            )

        mark = match.group("mark")
        if mark not in (" ", "x", "X"):
            raise BacklogError(
                f"{source}:{line_no}: invalid checkbox mark [{mark}]; "
                "fix: use '[ ]' or '[x]'"
            )

        rest = match.group("rest")
        if rest and not rest[0].isspace():
            raise BacklogError(
                f"{source}:{line_no}: expected space after '[{mark}]'; "
                "fix: use '- [ ] docs/specs/<feature>.md'"
            )

        rest_stripped = rest.strip()
        if not rest_stripped:
            raise BacklogError(
                f"{source}:{line_no}: missing spec path after '[{mark}]'; "
                "fix: use '- [ ] docs/specs/<feature>.md'"
            )

        paren_idx = rest_stripped.find("(")
        if paren_idx != -1:
            spec_raw = rest_stripped[:paren_idx].strip()
            meta_raw = rest_stripped[paren_idx:].strip()
        else:
            spec_raw = rest_stripped
            meta_raw = ""

        spec = _normalize_backlog_path(
            spec_raw, source=source, line_no=line_no, label="spec path"
        )
        depends = (
            _parse_depends_clause(meta_raw, source=source, line_no=line_no)
            if meta_raw
            else ()
        )

        if spec in seen_lines:
            raise BacklogError(
                f"{source}:{line_no}: duplicate spec {spec!r} (first seen at line {seen_lines[spec]}); "
                "fix: keep only one backlog entry per spec"
            )
        seen_lines[spec] = line_no
        items.append(
            BacklogItem(
                spec=spec,
                checked=(mark in ("x", "X")),
                depends=depends,
                line_no=line_no,
            )
        )

    items_by_spec = {item.spec: item for item in items}
    for item in items:
        for dep in item.depends:
            if dep == item.spec:
                raise BacklogError(
                    f"{source}:{item.line_no}: spec {item.spec!r} cannot depend on itself; "
                    "fix: remove the self-dependency"
                )
            if dep not in items_by_spec:
                raise BacklogError(
                    f"{source}:{item.line_no}: unknown dependency {dep!r} not listed in {source}; "
                    f"fix: add '- [ ] {dep}' to {source} or fix the path"
                )

    cycle = _detect_cycle(items_by_spec)
    if cycle is not None:
        cycle_text = " -> ".join(cycle)
        raise BacklogError(
            f"{source}: dependency cycle detected: {cycle_text}; "
            "fix: break the cycle in '(depends: ...)'"
        )

    return tuple(items)


def load_backlog(
    repo_root: Path,
    backlog_rel_path: str = "docs/BACKLOG.md",
) -> tuple[BacklogItem, ...]:
    """Load and parse the configured backlog file from repo_root."""
    path = repo_root / backlog_rel_path
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise BacklogError(
            f"Unable to read backlog file {backlog_rel_path} ({exc}); "
            f"fix: create {backlog_rel_path} with '- [ ] docs/specs/<feature>.md' entries "
            "or update autonomy.backlog in .blueprint.json"
        ) from exc
    return parse_backlog(text, source=backlog_rel_path)


def is_dependency_satisfied(
    dep: str,
    items_by_spec: Mapping[str, BacklogItem],
    auto_state: AutoState,
) -> bool:
    """Return True if dependency spec is checked in backlog or done in auto_state."""
    dep_item = items_by_spec.get(dep)
    if dep_item is not None and dep_item.checked:
        return True
    record = auto_state.tasks.get(dep)
    return record is not None and record.status == "done"
