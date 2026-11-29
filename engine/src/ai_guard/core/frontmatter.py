"""Minimal YAML-subset front-matter parser and serializer."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence

KEY_RE = re.compile(r"^[a-z_][a-z0-9_]*$")


class FrontmatterError(ValueError):
    """Raised when front-matter does not conform to the subset grammar."""


def _strip_matching_quotes(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
        return value[1:-1]
    return value


def _split_lines_preserving_newline(text: str) -> tuple[list[str], bool]:
    if not text:
        return [], False
    ends_with_newline = text.endswith("\n")
    lines = text.split("\n")
    if ends_with_newline:
        lines.pop()
    return [line[:-1] if line.endswith("\r") else line for line in lines], ends_with_newline


def parse_frontmatter(text: str) -> tuple[dict[str, str | list[str]], str]:
    """Parse front-matter subset and return (mapping, markdown_body)."""
    lines, ends_with_newline = _split_lines_preserving_newline(text)
    if not lines or lines[0] != "---":
        raise FrontmatterError("line 1: expected opening '---'")

    close_idx: int | None = None
    for idx in range(1, len(lines)):
        if lines[idx] == "---":
            close_idx = idx
            break
    if close_idx is None:
        raise FrontmatterError("missing closing '---'")

    data: dict[str, str | list[str]] = {}
    current_list_key: str | None = None

    for idx in range(1, close_idx):
        line_no = idx + 1
        line = lines[idx]
        if line.strip() == "" or line.startswith("#"):
            continue

        if line.startswith("  - "):
            if current_list_key is None:
                raise FrontmatterError(
                    f"line {line_no}: list item must follow a 'key:' header"
                )
            item = _strip_matching_quotes(line[4:].strip())
            if not item:
                raise FrontmatterError(f"line {line_no}: empty list item")
            target = data[current_list_key]
            assert isinstance(target, list)
            target.append(item)
            continue

        if line[0].isspace():
            raise FrontmatterError(f"line {line_no}: unexpected indentation")

        if ":" not in line:
            raise FrontmatterError(f"line {line_no}: expected 'key: value' or 'key:'")

        key_raw, rest = line.split(":", 1)
        if not KEY_RE.match(key_raw):
            raise FrontmatterError(f"line {line_no}: invalid key {key_raw!r}")
        if key_raw in data:
            raise FrontmatterError(f"line {line_no}: duplicate key {key_raw!r}")

        val = rest.strip()
        if val == "":
            data[key_raw] = []
            current_list_key = key_raw
        else:
            current_list_key = None
            data[key_raw] = _strip_matching_quotes(val)

    body_lines = lines[close_idx + 1 :]
    body = "\n".join(body_lines)
    if body_lines and ends_with_newline:
        body += "\n"
    elif not body_lines and ends_with_newline and len(lines) > close_idx + 1:
        body = "\n"

    return data, body


def dump_frontmatter(data: Mapping[str, str | Sequence[str]]) -> str:
    """Serialize a mapping of strings and string sequences into subset front-matter."""
    out: list[str] = ["---"]
    for key, value in data.items():
        if not KEY_RE.match(key):
            raise FrontmatterError(f"invalid key {key!r}")
        if isinstance(value, str):
            out.append(f"{key}: {value}")
        else:
            out.append(f"{key}:")
            for item in value:
                out.append(f"  - {item}")
    out.append("---")
    return "\n".join(out) + "\n"
