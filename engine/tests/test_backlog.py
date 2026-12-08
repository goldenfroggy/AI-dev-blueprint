"""Unit tests for ai_guard.core.backlog."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from ai_guard.core.backlog import (
    BacklogError,
    BacklogItem,
    is_dependency_satisfied,
    load_backlog,
    parse_backlog,
)
from ai_guard.core.state import AutoState, AutoTaskRecord


class ParseBacklogTests(unittest.TestCase):
    def test_parses_valid_backlog_with_comments_prose_and_depends(self) -> None:
        text = """# Project Backlog

Intro prose line that is ignored.
- Plain bullet note ignored

<!-- single-line comment - [ ] docs/specs/ignored1.md -->
<!--
multi-line comment:
- [ ] docs/specs/ignored2.md
-->

- [ ] ./docs/specs/auth.md
  * [x] docs\\specs\\users.md (depends: ./docs/specs/auth.md, docs/specs/auth.md)
- [X] docs/specs/billing.md <!-- inline comment -->
* [ ] docs/specs/reports.md (depends: docs/specs/users.md, docs/specs/billing.md)
"""
        items = parse_backlog(text, source="docs/BACKLOG.md")
        self.assertEqual(
            items,
            (
                BacklogItem(
                    spec="docs/specs/auth.md",
                    checked=False,
                    depends=(),
                    line_no=12,
                ),
                BacklogItem(
                    spec="docs/specs/users.md",
                    checked=True,
                    depends=("docs/specs/auth.md",),
                    line_no=13,
                ),
                BacklogItem(
                    spec="docs/specs/billing.md",
                    checked=True,
                    depends=(),
                    line_no=14,
                ),
                BacklogItem(
                    spec="docs/specs/reports.md",
                    checked=False,
                    depends=("docs/specs/users.md", "docs/specs/billing.md"),
                    line_no=15,
                ),
            ),
        )

    def test_rejects_malformed_lines_with_line_number_and_fix_hint(self) -> None:
        bad_cases = [
            ("- [ docs/specs/a.md", "line", "docs/BACKLOG.md:1"),
            ("- [?] docs/specs/a.md", "docs/BACKLOG.md:1", "invalid checkbox mark"),
            ("- [ ]docs/specs/a.md", "docs/BACKLOG.md:1", "expected space"),
            ("- [ ]", "docs/BACKLOG.md:1", "missing spec path"),
            ("- [ ]   ", "docs/BACKLOG.md:1", "missing spec path"),
            ("- [ ] (depends: docs/specs/a.md)", "docs/BACKLOG.md:1", "missing spec path"),
            ("- [ ] docs/specs/a.md extra", "docs/BACKLOG.md:1", "whitespace"),
            ("- [ ] docs/specs/a.md (foo: bar)", "docs/BACKLOG.md:1", "malformed trailing metadata"),
            ("- [ ] docs/specs/a.md (depends:)", "docs/BACKLOG.md:1", "empty"),
            ("- [ ] docs/specs/a.md (depends: docs/specs/b.md, )", "docs/BACKLOG.md:1", "empty dependency"),
            ("- [ ] /abs/spec.md", "docs/BACKLOG.md:1", "repo-relative"),
            (r"- [ ] C:\specs\a.md", "docs/BACKLOG.md:1", "drive letter"),
            ("- [ ] ../specs/a.md", "docs/BACKLOG.md:1", "'..'"),
            ("- [ ] .", "docs/BACKLOG.md:1", "invalid spec path"),
        ]
        for text, expected_loc, expected_detail in bad_cases:
            with self.subTest(text=text):
                with self.assertRaises(BacklogError) as ctx:
                    parse_backlog(text, source="docs/BACKLOG.md")
                msg = str(ctx.exception)
                self.assertIn("fix:", msg)
                if expected_loc != "line":
                    self.assertIn(expected_loc, msg)
                self.assertIn(expected_detail, msg)

    def test_rejects_duplicates_self_unknown_and_cyclic_dependencies(self) -> None:
        with self.assertRaises(BacklogError) as dup_ctx:
            parse_backlog("- [ ] docs/specs/a.md\n- [x] docs\\specs\\a.md\n")
        self.assertIn("line 1", str(dup_ctx.exception))
        self.assertIn("docs/BACKLOG.md:2", str(dup_ctx.exception))
        self.assertIn("fix:", str(dup_ctx.exception))

        with self.assertRaises(BacklogError) as self_ctx:
            parse_backlog("- [ ] docs/specs/a.md (depends: docs/specs/a.md)\n")
        self.assertIn("docs/BACKLOG.md:1", str(self_ctx.exception))
        self.assertIn("itself", str(self_ctx.exception))
        self.assertIn("fix:", str(self_ctx.exception))

        with self.assertRaises(BacklogError) as unknown_ctx:
            parse_backlog("- [ ] docs/specs/a.md (depends: docs/specs/missing.md)\n")
        self.assertIn("docs/BACKLOG.md:1", str(unknown_ctx.exception))
        self.assertIn("docs/specs/missing.md", str(unknown_ctx.exception))
        self.assertIn("fix:", str(unknown_ctx.exception))

        with self.assertRaises(BacklogError) as cyc2_ctx:
            parse_backlog(
                "- [ ] docs/specs/a.md (depends: docs/specs/b.md)\n"
                "- [ ] docs/specs/b.md (depends: docs/specs/a.md)\n"
            )
        self.assertIn("docs/specs/a.md -> docs/specs/b.md -> docs/specs/a.md", str(cyc2_ctx.exception))
        self.assertIn("fix:", str(cyc2_ctx.exception))

        with self.assertRaises(BacklogError) as cyc3_ctx:
            parse_backlog(
                "- [ ] docs/specs/a.md (depends: docs/specs/b.md)\n"
                "- [ ] docs/specs/b.md (depends: docs/specs/c.md)\n"
                "- [ ] docs/specs/c.md (depends: docs/specs/a.md)\n"
            )
        self.assertIn("cycle detected", str(cyc3_ctx.exception))
        self.assertIn("docs/specs/a.md", str(cyc3_ctx.exception))
        self.assertIn("fix:", str(cyc3_ctx.exception))


class LoadBacklogAndDependencyTests(unittest.TestCase):
    def test_load_backlog_reads_file_and_errors_on_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaises(BacklogError) as missing_ctx:
                load_backlog(root, "docs/BACKLOG.md")
            self.assertIn("fix:", str(missing_ctx.exception))

            backlog_file = root / "docs" / "BACKLOG.md"
            backlog_file.parent.mkdir(parents=True)
            backlog_file.write_text("- [ ] docs/specs/a.md\n", encoding="utf-8")
            items = load_backlog(root)
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0].spec, "docs/specs/a.md")

    def test_is_dependency_satisfied_checks_backlog_mark_or_auto_state_done(self) -> None:
        items = parse_backlog(
            "- [x] docs/specs/checked.md\n"
            "- [ ] docs/specs/done-in-state.md\n"
            "- [ ] docs/specs/stuck-in-state.md\n"
            "- [ ] docs/specs/pending.md\n"
        )
        by_spec = {item.spec: item for item in items}
        auto_state = AutoState(
            tasks={
                "docs/specs/done-in-state.md": AutoTaskRecord(status="done"),
                "docs/specs/stuck-in-state.md": AutoTaskRecord(status="stuck"),
            }
        )

        self.assertTrue(is_dependency_satisfied("docs/specs/checked.md", by_spec, AutoState()))
        self.assertTrue(is_dependency_satisfied("docs/specs/done-in-state.md", by_spec, auto_state))
        self.assertFalse(is_dependency_satisfied("docs/specs/stuck-in-state.md", by_spec, auto_state))
        self.assertFalse(is_dependency_satisfied("docs/specs/pending.md", by_spec, auto_state))
        self.assertFalse(is_dependency_satisfied("docs/specs/unknown.md", by_spec, auto_state))


if __name__ == "__main__":
    unittest.main()
