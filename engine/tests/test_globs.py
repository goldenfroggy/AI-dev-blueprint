"""Unit tests for ai_guard.core.globs."""

from __future__ import annotations

import unittest

from ai_guard.core.globs import glob_to_regex, match_any, match_glob, normalize_path
from ai_guard.core.policy import DEFAULT_SOURCE_DIRS


class NormalizePathTests(unittest.TestCase):
    def test_normalizes_separators_and_dot_slash_prefixes(self) -> None:
        cases = (
            ("src\\a\\b.py", "src/a/b.py"),
            ("./src/a.py", "src/a.py"),
            ("././src\\a.py", "src/a.py"),
            (".\\.\\src\\a.py", "src/a.py"),
            (".blueprint.json", ".blueprint.json"),
            ("./.blueprint.json", ".blueprint.json"),
            (".githooks/pre-commit", ".githooks/pre-commit"),
            ("/src/a.py", "/src/a.py"),
            ("", ""),
        )
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertEqual(normalize_path(raw), expected)


class LiteralAndAnchoringTests(unittest.TestCase):
    def test_exact_match_and_anchoring(self) -> None:
        self.assertTrue(match_glob("a.py", "a.py"))
        for path in ("src/a.py", "a.py.bak", "xa.py", "a.py\n", "/a.py", ""):
            with self.subTest(path=path):
                self.assertFalse(match_glob(path, "a.py"))

    def test_regex_metacharacters_are_escaped_literally(self) -> None:
        self.assertTrue(match_glob(".blueprint.json", ".blueprint.json"))
        self.assertFalse(match_glob("XblueprintXjson", ".blueprint.json"))

        literal_names = (
            "file[1].py",
            "a+b.py",
            "foo(bar).py",
            "cost$1.py",
            "^start.py",
            "{braces}.py",
            "a|b.py",
        )
        for name in literal_names:
            with self.subTest(name=name):
                self.assertTrue(match_glob(name, name))
                self.assertFalse(match_glob("file1.py", "file[1].py"))


class SingleSegmentStarTests(unittest.TestCase):
    def test_extension_glob_within_root(self) -> None:
        for path in ("a.py", ".py"):
            with self.subTest(path=path):
                self.assertTrue(match_glob(path, "*.py"))
        for path in ("src/a.py", "a.pyc", ""):
            with self.subTest(path=path):
                self.assertFalse(match_glob(path, "*.py"))

    def test_directory_wildcard_matches_single_segment_only(self) -> None:
        for path in ("src/a.py", "src/.env"):
            with self.subTest(path=path):
                self.assertTrue(match_glob(path, "src/*"))
        for path in ("src", "src/", "src/a/b.py"):
            with self.subTest(path=path):
                self.assertFalse(match_glob(path, "src/*"))

    def test_middle_wildcard_segment(self) -> None:
        self.assertTrue(match_glob("src/x/b.py", "src/*/b.py"))
        for path in ("src/b.py", "src/x/y/b.py", "src//b.py"):
            with self.subTest(path=path):
                self.assertFalse(match_glob(path, "src/*/b.py"))

    def test_inline_star(self) -> None:
        for path in ("ab", "axb", "a123b"):
            with self.subTest(path=path):
                self.assertTrue(match_glob(path, "a*b"))
        for path in ("a/b", "xa*b"):
            with self.subTest(path=path):
                self.assertFalse(match_glob(path, "a*b"))

    def test_bare_star(self) -> None:
        for path in ("a.py", ".blueprint.json"):
            with self.subTest(path=path):
                self.assertTrue(match_glob(path, "*"))
        for path in ("", "src/a.py"):
            with self.subTest(path=path):
                self.assertFalse(match_glob(path, "*"))


class QuestionMarkTests(unittest.TestCase):
    def test_question_mark_matches_one_non_slash_char(self) -> None:
        for path in ("axb.py", "a1b.py"):
            with self.subTest(path=path):
                self.assertTrue(match_glob(path, "a?b.py"))
        for path in ("ab.py", "axxb.py", "a/b.py"):
            with self.subTest(path=path):
                self.assertFalse(match_glob(path, "a?b.py"))

    def test_multiple_question_marks(self) -> None:
        self.assertTrue(match_glob("src/ab.py", "src/??.py"))
        for path in ("src/a.py", "src/abc.py", "src/a/.py"):
            with self.subTest(path=path):
                self.assertFalse(match_glob(path, "src/??.py"))


class RecursiveDoubleStarTests(unittest.TestCase):
    def test_bare_double_star(self) -> None:
        for path in ("a.py", "src/a.py", "src/a/b/c.py", ".blueprint.json"):
            with self.subTest(path=path):
                self.assertTrue(match_glob(path, "**"))
        for path in ("", "src/"):
            with self.subTest(path=path):
                self.assertFalse(match_glob(path, "**"))

    def test_leading_double_star(self) -> None:
        for path in ("a.py", "src/a.py", "src/pkg/sub/a.py"):
            with self.subTest(path=path):
                self.assertTrue(match_glob(path, "**/*.py"))
        for path in ("src/a.pyc", "a.py/x"):
            with self.subTest(path=path):
                self.assertFalse(match_glob(path, "**/*.py"))

    def test_trailing_double_star(self) -> None:
        for path in ("src/a.py", "src/a/b/c.py", "src/.hidden"):
            with self.subTest(path=path):
                self.assertTrue(match_glob(path, "src/**"))
        for path in ("src", "src/", "src2/a.py", "other/src/a.py"):
            with self.subTest(path=path):
                self.assertFalse(match_glob(path, "src/**"))

    def test_middle_double_star(self) -> None:
        for path in ("a/b", "a/x/b", "a/x/y/b"):
            with self.subTest(path=path):
                self.assertTrue(match_glob(path, "a/**/b"))
        for path in ("ab", "a/xb", "ax/b", "a/b/c", "a//b"):
            with self.subTest(path=path):
                self.assertFalse(match_glob(path, "a/**/b"))

    def test_surrounded_double_stars(self) -> None:
        for path in ("a/x.py", "p/a/x.py", "p/q/a/x/y.py"):
            with self.subTest(path=path):
                self.assertTrue(match_glob(path, "**/a/**"))
        for path in ("a", "p/a", "ba/x.py"):
            with self.subTest(path=path):
                self.assertFalse(match_glob(path, "**/a/**"))

    def test_multiple_double_stars(self) -> None:
        for path in ("a/b/c", "a/x/b/c", "a/b/y/c", "a/x/y/b/z/c"):
            with self.subTest(path=path):
                self.assertTrue(match_glob(path, "a/**/b/**/c"))
        self.assertFalse(match_glob("a/b/d", "a/**/b/**/c"))

    def test_consecutive_double_stars_are_collapsed(self) -> None:
        self.assertEqual(glob_to_regex("a/**/**/b"), glob_to_regex("a/**/b"))
        for path in ("a/b", "a/x/b", "a/x/y/b"):
            with self.subTest(path=path):
                self.assertTrue(match_glob(path, "a/**/**/b"))

    def test_non_standalone_double_star_acts_as_single_segment_star(self) -> None:
        for path in ("ab", "axb"):
            with self.subTest(path=path):
                self.assertTrue(match_glob(path, "a**b"))
        self.assertFalse(match_glob("a/b", "a**b"))


class CaseSensitivityTests(unittest.TestCase):
    def test_matching_is_case_sensitive(self) -> None:
        self.assertTrue(match_glob("src/a.py", "src/*.py"))
        for path in ("SRC/a.py", "src/A.PY", "Src/a.py"):
            with self.subTest(path=path):
                self.assertFalse(match_glob(path, "src/*.py"))


class RealisticPathsAndNormalizationTests(unittest.TestCase):
    def test_unicode_and_spaces(self) -> None:
        path = "src/tài liệu/báo cáo.py"
        self.assertTrue(match_glob(path, "src/**"))
        self.assertTrue(match_glob(path, "src/*/*.py"))

    def test_windows_backslashes(self) -> None:
        self.assertTrue(match_glob("src\\legacy\\vendor.py", "src\\legacy\\**"))

    def test_blueprint_globs(self) -> None:
        self.assertTrue(match_any("src/app/core/x.py", DEFAULT_SOURCE_DIRS))
        self.assertTrue(match_any("tests/test_x.py", DEFAULT_SOURCE_DIRS))
        self.assertFalse(match_any("docs/a.md", DEFAULT_SOURCE_DIRS))
        self.assertTrue(match_glob(".verify/REPORT.md", ".verify/**"))
        self.assertTrue(match_glob(".githooks/pre-commit", ".githooks/**"))
        self.assertTrue(match_glob("docs/prompts/executor.md", "docs/prompts/*"))
        self.assertTrue(
            match_glob(
                "engine/tests/fixtures/diffs/basic.diff",
                "engine/tests/fixtures/diffs/*.diff",
            )
        )


class MatchAnyAndValidationTests(unittest.TestCase):
    def test_match_any_cases(self) -> None:
        self.assertTrue(match_any("src/a.py", ("src/**", "tests/**")))
        self.assertFalse(match_any("docs/a.md", ("src/**", "tests/**")))
        self.assertFalse(match_any("src/a.py", ()))
        self.assertFalse(match_any("", ("**",)))

    def test_empty_pattern_raises_value_error(self) -> None:
        for pattern in ("", "./"):
            with self.subTest(pattern=pattern):
                with self.assertRaises(ValueError):
                    glob_to_regex(pattern)
                with self.assertRaises(ValueError):
                    match_glob("a.py", pattern)


if __name__ == "__main__":
    unittest.main()
