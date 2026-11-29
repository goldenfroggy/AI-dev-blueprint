"""Unit tests for ai_guard.core.frontmatter."""

from __future__ import annotations

import unittest

from ai_guard.core.frontmatter import (
    FrontmatterError,
    dump_frontmatter,
    parse_frontmatter,
)


class ParseFrontmatterTests(unittest.TestCase):
    def test_parses_scalars_lists_comments_and_body(self) -> None:
        raw = (
            "---\n"
            "# leading comment\n"
            "status: APPROVED\n"
            'tier: "2"\n'
            "note: 'hello: world'\n"
            "\n"
            "touch:\n"
            "  - +src/app/new.py\n"
            "  - 'src/app/old.py'\n"
            "---\n"
            "# Title\n"
            "\n"
            "Body text.\n"
        )
        data, body = parse_frontmatter(raw)
        self.assertEqual(
            data,
            {
                "status": "APPROVED",
                "tier": "2",
                "note": "hello: world",
                "touch": ["+src/app/new.py", "src/app/old.py"],
            },
        )
        self.assertEqual(body, "# Title\n\nBody text.\n")

    def test_parses_empty_list_key(self) -> None:
        raw = "---\nengine: 0.1.0\nchecks:\n---\n# Verify report\n"
        data, body = parse_frontmatter(raw)
        self.assertEqual(data, {"engine": "0.1.0", "checks": []})
        self.assertEqual(body, "# Verify report\n")

    def test_handles_crlf_line_endings(self) -> None:
        raw = "---\r\nverdict: pass\r\nitems:\r\n  - one\r\n---\r\nBody\r\n"
        data, body = parse_frontmatter(raw)
        self.assertEqual(data, {"verdict": "pass", "items": ["one"]})
        self.assertEqual(body, "Body\n")

    def test_dump_round_trip(self) -> None:
        payload: dict[str, str | list[str]] = {
            "engine": "0.1.0",
            "task": "none",
            "checks": ["ruff-lint", "pytest"],
            "empty_list": [],
        }
        dumped = dump_frontmatter(payload)
        parsed, body = parse_frontmatter(dumped + "Body\n")
        self.assertEqual(parsed, payload)
        self.assertEqual(body, "Body\n")

    def test_rejects_invalid_frontmatter(self) -> None:
        bad_inputs = [
            "",
            "no opening fence\n---\n",
            "---\nkey: val\n",
            "---\nBadKey: val\n---\n",
            "---\n1bad: val\n---\n",
            "---\n  - orphan\n---\n",
            "---\n  bad_indent: 1\n---\n",
            "---\nno_colon_here\n---\n",
            "---\na: 1\na: 2\n---\n",
            "---\nitems:\n  -   \n---\n",
        ]
        for raw in bad_inputs:
            with self.subTest(raw=raw):
                with self.assertRaises(FrontmatterError):
                    parse_frontmatter(raw)

    def test_dump_rejects_invalid_key(self) -> None:
        with self.assertRaises(FrontmatterError):
            dump_frontmatter({"BadKey": "1"})


if __name__ == "__main__":
    unittest.main()
