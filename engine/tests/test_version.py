"""Unit tests for ai_guard.core.version."""

from __future__ import annotations

import unittest

from ai_guard import __version__
from ai_guard.core.version import (
    Clause,
    VersionError,
    parse_range,
    parse_version,
    satisfies,
)


class ParseVersionTests(unittest.TestCase):
    def test_parses_two_and_three_component_versions(self) -> None:
        self.assertEqual(parse_version("0.1.3"), (0, 1, 3))
        self.assertEqual(parse_version("10.20.30"), (10, 20, 30))
        self.assertEqual(parse_version("0.1"), (0, 1, 0))
        self.assertEqual(parse_version(" 0.1.2 "), (0, 1, 2))

    def test_ignores_suffix_after_third_component(self) -> None:
        for raw in (
            "0.1.0.dev0",
            "0.1.0rc1",
            "0.1.0-alpha.1",
            "0.1.0+g1234",
            "0.1.0.post1",
        ):
            with self.subTest(raw=raw):
                self.assertEqual(parse_version(raw), (0, 1, 0))

        parsed = parse_version(__version__)
        self.assertEqual(len(parsed), 3)
        self.assertGreaterEqual(parsed, (0, 1, 0))

    def test_rejects_invalid_versions(self) -> None:
        invalid = (
            "",
            "   ",
            "1",
            "1.2.",
            "1.2.3.",
            "v0.1.0",
            "-0.1.0",
            "0.1dev0",
            "0.1.0 <0.2",
            "0.1.0,<0.2",
            "a.b.c",
        )
        for raw in invalid:
            with self.subTest(raw=raw):
                with self.assertRaises(VersionError) as ctx:
                    parse_version(raw)
                self.assertIsInstance(ctx.exception, ValueError)

    def test_strict_mode_rejects_suffixes(self) -> None:
        for raw in ("0.1.0.dev0", "0.1.0rc1"):
            with self.subTest(raw=raw):
                with self.assertRaises(VersionError):
                    parse_version(raw, allow_suffix=False)


class ParseRangeTests(unittest.TestCase):
    def test_parses_single_and_multi_clause_ranges(self) -> None:
        self.assertEqual(
            parse_range(">=0.1,<0.2"),
            (Clause(">=", (0, 1, 0)), Clause("<", (0, 2, 0))),
        )
        self.assertEqual(
            parse_range("==0.1.3"),
            (Clause("==", (0, 1, 3)),),
        )
        self.assertEqual(
            parse_range(">0.1.0,<=0.2.5"),
            (Clause(">", (0, 1, 0)), Clause("<=", (0, 2, 5))),
        )
        self.assertEqual(
            parse_range(" >= 0.1 , < 0.2 "),
            (Clause(">=", (0, 1, 0)), Clause("<", (0, 2, 0))),
        )

    def test_rejects_invalid_ranges(self) -> None:
        invalid = (
            "",
            "   ",
            ">=0.1,",
            ",>=0.1",
            ">=0.1,,<0.2",
            "0.1.0",
            "!=0.1.0",
            "~=0.1.0",
            "=0.1.0",
            ">=",
            ">==0.1",
            ">=0.1.0 <0.2",
            ">=0.1.0.dev0",
        )
        for raw in invalid:
            with self.subTest(raw=raw):
                with self.assertRaises(VersionError):
                    parse_range(raw)


class SatisfiesTests(unittest.TestCase):
    def test_acceptance_cases(self) -> None:
        self.assertTrue(satisfies("0.1.3", ">=0.1,<0.2"))
        self.assertFalse(satisfies("0.2.0", ">=0.1,<0.2"))
        self.assertTrue(satisfies("0.1.0.dev0", ">=0.1,<0.2"))
        self.assertTrue(satisfies("0.1.0.dev0", "==0.1.0"))
        self.assertTrue(satisfies("0.1.0.dev0", "==0.1"))
        self.assertFalse(satisfies("0.1.0.dev0", ">0.1.0"))

    def test_operator_boundaries_and_numeric_ordering(self) -> None:
        self.assertTrue(satisfies("0.1.0", ">=0.1.0"))
        self.assertFalse(satisfies("0.0.9", ">=0.1.0"))
        self.assertFalse(satisfies("0.1.0", ">0.1.0"))
        self.assertTrue(satisfies("0.1.1", ">0.1.0"))
        self.assertTrue(satisfies("0.2.0", "<=0.2.0"))
        self.assertFalse(satisfies("0.2.1", "<=0.2.0"))
        self.assertFalse(satisfies("0.2.0", "<0.2.0"))
        self.assertTrue(satisfies("0.1.9", "<0.2.0"))
        self.assertTrue(satisfies("0.1.0", "==0.1"))
        self.assertFalse(satisfies("0.1.1", "==0.1"))
        self.assertTrue(satisfies("0.1.10", ">0.1.2"))

    def test_accepts_pre_parsed_inputs(self) -> None:
        clauses = parse_range(">=0.1,<0.2")
        self.assertTrue(satisfies((0, 1, 3), clauses))
        self.assertFalse(satisfies((0, 2, 0), clauses))


if __name__ == "__main__":
    unittest.main()
