"""Glob matching with ** support for repo-relative paths."""

from __future__ import annotations

import re
from collections.abc import Iterable
from functools import lru_cache


def normalize_path(path: str) -> str:
    """Normalize separators to '/' and strip repeated leading './' prefixes."""
    normalized = path.replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


def _translate_segment(segment: str) -> str:
    """Translate a single non-'**' path segment into a regex fragment."""
    if segment and set(segment) == {"*"}:
        return r"[^/]+"

    out: list[str] = []
    i = 0
    length = len(segment)
    while i < length:
        ch = segment[i]
        if ch == "*":
            while i + 1 < length and segment[i + 1] == "*":
                i += 1
            out.append(r"[^/]*")
        elif ch == "?":
            out.append(r"[^/]")
        else:
            out.append(re.escape(ch))
        i += 1
    return "".join(out)


def glob_to_regex(pattern: str) -> str:
    """Translate a case-sensitive repo-relative glob pattern into an anchored regex."""
    norm = normalize_path(pattern)
    if not norm:
        raise ValueError("Glob pattern must not be empty")

    raw_segments = norm.split("/")
    segments: list[str] = []
    for seg in raw_segments:
        if seg == "**" and segments and segments[-1] == "**":
            continue
        segments.append(seg)

    parts: list[str] = [r"\A"]
    need_slash = False
    last_idx = len(segments) - 1

    for i, seg in enumerate(segments):
        if seg == "**":
            if need_slash:
                parts.append("/")
            if i == last_idx:
                parts.append(r"[^/]+(?:/[^/]+)*")
            else:
                parts.append(r"(?:[^/]+/)*")
            need_slash = False
        else:
            if need_slash:
                parts.append("/")
            parts.append(_translate_segment(seg))
            need_slash = True

    parts.append(r"\Z")
    return "".join(parts)


@lru_cache(maxsize=256)
def compile_glob(pattern: str) -> re.Pattern[str]:
    """Compile and cache a glob pattern as a regex Pattern."""
    return re.compile(glob_to_regex(pattern))


def match_glob(path: str, pattern: str) -> bool:
    """Return True if repo-relative path matches pattern."""
    norm_path = normalize_path(path)
    if not norm_path:
        return False
    return compile_glob(pattern).match(norm_path) is not None


def match_any(path: str, patterns: Iterable[str]) -> bool:
    """Return True if repo-relative path matches at least one pattern."""
    norm_path = normalize_path(path)
    if not norm_path:
        return False
    return any(compile_glob(pattern).match(norm_path) is not None for pattern in patterns)
