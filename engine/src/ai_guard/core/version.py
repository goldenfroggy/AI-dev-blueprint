"""Version parsing and range matching for ai-guard."""

from __future__ import annotations

import operator
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass

Version = tuple[int, int, int]


class VersionError(ValueError):
    """Raised when a version or version range cannot be parsed."""


_OPS: dict[str, Callable[[Version, Version], bool]] = {
    ">=": operator.ge,
    "<=": operator.le,
    "==": operator.eq,
    ">": operator.gt,
    "<": operator.lt,
}

_STRICT_VERSION_RE = re.compile(r"^(\d+)\.(\d+)(?:\.(\d+))?$")
_VERSION_RE = re.compile(
    r"^(\d+)\.(\d+)(?:\.(\d+)(?:[.\-+][A-Za-z0-9][^\s,]*|[A-Za-z][^\s,]*)?)?$"
)


@dataclass(frozen=True, slots=True)
class Clause:
    """Single comparison clause in a version range."""

    op: str
    version: Version

    def matches(self, version: Version) -> bool:
        """Return True if version satisfies this clause."""
        return _OPS[self.op](version, self.version)


def parse_version(text: str, *, allow_suffix: bool = True) -> Version:
    """Parse MAJOR.MINOR[.PATCH] (with optional suffix when allowed) into a 3-tuple."""
    cleaned = text.strip()
    pattern = _VERSION_RE if allow_suffix else _STRICT_VERSION_RE
    match = pattern.match(cleaned)
    if match is None:
        raise VersionError(f"Invalid version {text!r}")
    major, minor, patch = match.groups()
    return (int(major), int(minor), int(patch) if patch is not None else 0)


def parse_range(text: str) -> tuple[Clause, ...]:
    """Parse a comma-separated version range into Clause objects."""
    cleaned = text.strip()
    if not cleaned:
        raise VersionError(f"Invalid version range {text!r}")

    clauses: list[Clause] = []
    for raw_clause in cleaned.split(","):
        clause_text = raw_clause.strip()
        if not clause_text:
            raise VersionError(f"Invalid empty clause in version range {text!r}")

        matched_op = next((op for op in _OPS if clause_text.startswith(op)), None)
        if matched_op is None:
            raise VersionError(f"Missing or unsupported operator in {clause_text!r}")

        version_part = clause_text[len(matched_op) :]
        clauses.append(
            Clause(op=matched_op, version=parse_version(version_part, allow_suffix=False))
        )

    return tuple(clauses)


def satisfies(version: str | Version, version_range: str | Sequence[Clause]) -> bool:
    """Return True if version satisfies all clauses in version_range."""
    parsed_version = (
        parse_version(version) if isinstance(version, str) else version
    )
    clauses = (
        parse_range(version_range)
        if isinstance(version_range, str)
        else version_range
    )
    return all(clause.matches(parsed_version) for clause in clauses)
