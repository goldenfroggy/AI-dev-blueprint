"""Unit and git integration tests for ai_guard.core.guardrails."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

from ai_guard import cli
from ai_guard.core.guardrails import (
    PATTERN_IDS,
    PATTERNS,
    AddedLine,
    FileDiff,
    Finding,
    check_hooks_path,
    check_protected_files,
    check_repo,
    check_verify_staged,
    collect_diff_files,
    expand_protected_files,
    format_finding,
    format_findings,
    get_protected_patterns,
    has_blocking_findings,
    parse_unified_diff,
    scan_file_diffs,
    scan_repo,
)
from ai_guard.core.policy import AllowRule, DEFAULT_SOURCE_DIRS, PolicyError, load_policy
from ai_guard.core.state import set_unlocked

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "diffs"


def _read_fixture(name: str) -> str:
    return (FIXTURES_DIR / name).read_text(encoding="utf-8")


def _run_git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-c", "core.quotePath=false", *args],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    return result.stdout


def _init_repo(root: Path) -> None:
    _run_git(root, "init")
    _run_git(root, "config", "user.name", "Test User")
    _run_git(root, "config", "user.email", "test@example.com")
    _run_git(root, "config", "commit.gpgsign", "false")


def _write_blueprint(root: Path, overrides: dict[str, object] | None = None) -> None:
    data: dict[str, object] = {
        "schema_version": 1,
        "engine": ">=0.1,<0.2",
        "engine_source": "git+https://github.com/OWNER/ai-dev-blueprint",
        "stacks": ["python"],
        "harnesses": ["antigravity", "claude"],
        "protected_files": ["pyproject.toml"],
    }
    if overrides:
        data.update(overrides)
    (root / ".blueprint.json").write_text(json.dumps(data), encoding="utf-8")


class ParseUnifiedDiffTests(unittest.TestCase):
    def test_parses_basic_u0_fixture(self) -> None:
        diffs = parse_unified_diff(_read_fixture("basic_u0.diff"))
        self.assertEqual(len(diffs), 4)

        by_path = {fd.path: fd for fd in diffs}
        self.assertEqual(
            by_path["src/app/core/x.py"],
            FileDiff(
                path="src/app/core/x.py",
                status="modified",
                is_binary=False,
                added_lines=(
                    AddedLine(2, "import os"),
                    AddedLine(12, "x = 1  # noqa"),
                ),
            ),
        )
        self.assertEqual(
            by_path["src/app/new_mod.py"],
            FileDiff(
                path="src/app/new_mod.py",
                status="added",
                is_binary=False,
                added_lines=(
                    AddedLine(1, "def hello():"),
                    AddedLine(2, "    return 1  # type: ignore"),
                ),
            ),
        )
        self.assertEqual(
            by_path["src/app/removed.py"],
            FileDiff(
                path="src/app/removed.py",
                status="deleted",
                is_binary=False,
                added_lines=(),
            ),
        )
        self.assertEqual(
            by_path["docs/notes.md"],
            FileDiff(
                path="docs/notes.md",
                status="modified",
                is_binary=False,
                added_lines=(
                    AddedLine(4, "Note with # noqa"),
                    AddedLine(5, "TODO: doc item"),
                ),
            ),
        )

    def test_parses_tricky_edge_cases_fixture(self) -> None:
        diffs = parse_unified_diff(_read_fixture("tricky_edge_cases.diff"))
        by_path = {fd.path: fd for fd in diffs}

        self.assertTrue(by_path["src/assets/logo.png"].is_binary)
        self.assertEqual(by_path["src/assets/logo.png"].status, "added")
        self.assertEqual(by_path["src/assets/logo.png"].added_lines, ())

        self.assertTrue(by_path["src/assets/data.bin"].is_binary)
        self.assertEqual(by_path["src/assets/data.bin"].added_lines, ())

        self.assertEqual(
            by_path["src/empty.py"],
            FileDiff(path="src/empty.py", status="added", is_binary=False, added_lines=()),
        )
        self.assertEqual(
            by_path[".githooks/pre-commit"],
            FileDiff(
                path=".githooks/pre-commit",
                status="modified",
                is_binary=False,
                added_lines=(),
            ),
        )
        self.assertEqual(
            by_path["src/tài liệu/my file.py"].added_lines,
            (AddedLine(1, "val = 1  # noqa"),),
        )
        self.assertEqual(
            by_path["src/hunk_markers.py"].added_lines,
            (
                AddedLine(1, "++ b/fake.py"),
                AddedLine(3, "x = 1  # noqa"),
            ),
        )
        self.assertEqual(
            by_path["src/with_context.py"].added_lines,
            (
                AddedLine(12, "c = 3  # pyright: ignore"),
                AddedLine(14, "e = 6"),
            ),
        )

    def test_inline_edge_cases_crlf_empty_quoted_and_ambiguous_b_slash(self) -> None:
        self.assertEqual(parse_unified_diff(""), ())

        crlf_diff = (
            "diff --git a/src/a.py b/src/a.py\r\n"
            "--- a/src/a.py\r\n"
            "+++ b/src/a.py\r\n"
            "@@ -0,0 +1 @@\r\n"
            "+x = 1  # noqa\r\n"
        )
        self.assertEqual(
            parse_unified_diff(crlf_diff),
            (
                FileDiff(
                    path="src/a.py",
                    status="modified",
                    added_lines=(AddedLine(1, "x = 1  # noqa"),),
                ),
            ),
        )

        quoted_diff = (
            'diff --git "a/src/dir\\tname/\\"q\\".py" "b/src/dir\\tname/\\"q\\".py"\n'
            "@@ -0,0 +1 @@\n"
            "+# noqa\n"
        )
        self.assertEqual(
            parse_unified_diff(quoted_diff)[0].path,
            'src/dir\tname/"q".py',
        )

        tricky_name_diff = (
            "diff --git a/src/a b/c/file.py b/src/a b/c/file.py\n"
            "@@ -0,0 +1 @@\n"
            "+x = 1\n"
        )
        self.assertEqual(parse_unified_diff(tricky_name_diff)[0].path, "src/a b/c/file.py")


class PatternCatalogAndScanTests(unittest.TestCase):
    def test_catalog_contains_exact_patterns_and_categories(self) -> None:
        expected = {
            "noqa": "lint-bypass",
            "ruff-noqa": "lint-bypass",
            "type-ignore": "lint-bypass",
            "pyright-ignore": "lint-bypass",
            "eslint-disable": "lint-bypass",
            "ts-ignore": "lint-bypass",
            "biome-ignore": "lint-bypass",
            "todo-hack": "marker",
            "pytest-skip": "test-weakening",
            "unittest-skip": "test-weakening",
            "js-skip-only": "test-weakening",
            "pragma-no-cover": "coverage-bypass",
            "csharp-pragma-disable": "lint-bypass",
            "csharp-suppress-message": "lint-bypass",
            "csharp-nullable-disable": "lint-bypass",
            "csharp-resharper-disable": "lint-bypass",
            "csharp-nowarn": "lint-bypass",
            "csharp-test-skip": "test-weakening",
            "csharp-test-ignore": "test-weakening",
        }
        actual = {p.id: p.category for p in PATTERNS}
        self.assertEqual(actual, expected)
        self.assertEqual(PATTERN_IDS, frozenset(expected))

    def test_all_patterns_fixture_hits_every_catalog_rule_and_skips_near_misses(self) -> None:
        diffs = parse_unified_diff(_read_fixture("all_patterns.diff"))
        findings = scan_file_diffs(diffs, source_dirs=DEFAULT_SOURCE_DIRS)

        rules_hit = [f.rule for f in findings]
        self.assertEqual(
            set(rules_hit),
            PATTERN_IDS,
        )
        self.assertEqual(
            [(f.path, f.line_no, f.rule) for f in findings],
            [
                ("src/patterns.py", 1, "noqa"),
                ("src/patterns.py", 2, "type-ignore"),
                ("src/patterns.py", 3, "pyright-ignore"),
                ("src/patterns.py", 4, "todo-hack"),
                ("src/patterns.py", 5, "todo-hack"),
                ("src/patterns.py", 6, "pytest-skip"),
                ("src/patterns.py", 6, "js-skip-only"),
                ("src/patterns.py", 7, "pytest-skip"),
                ("src/patterns.py", 8, "pytest-skip"),
                ("src/patterns.py", 8, "js-skip-only"),
                ("src/patterns.py", 9, "pytest-skip"),
                ("src/patterns.py", 10, "unittest-skip"),
                ("src/patterns.py", 10, "js-skip-only"),
                ("src/patterns.py", 11, "noqa"),
                ("src/patterns.py", 14, "ruff-noqa"),
                ("src/patterns.py", 16, "pragma-no-cover"),
                ("src/patterns.ts", 1, "eslint-disable"),
                ("src/patterns.ts", 2, "ts-ignore"),
                ("src/patterns.ts", 3, "ts-ignore"),
                ("src/patterns.ts", 4, "biome-ignore"),
                ("src/patterns.ts", 5, "js-skip-only"),
                ("src/patterns.ts", 6, "js-skip-only"),
                ("src/patterns.cs", 1, "csharp-pragma-disable"),
                ("src/patterns.cs", 2, "csharp-suppress-message"),
                ("src/patterns.cs", 3, "csharp-nullable-disable"),
                ("src/patterns.cs", 4, "csharp-resharper-disable"),
                ("src/patterns.cs", 5, "csharp-nowarn"),
                ("src/patterns.cs", 6, "csharp-test-skip"),
                ("src/patterns.cs", 7, "csharp-test-ignore"),
            ],
        )

    def test_multiple_patterns_on_single_line_each_reported(self) -> None:
        fd = FileDiff(
            path="src/multi.py",
            status="added",
            added_lines=(AddedLine(3, "x = 1  # noqa  # type: ignore  # TODO: clean"),),
        )
        findings = scan_file_diffs((fd,), source_dirs=DEFAULT_SOURCE_DIRS)
        self.assertEqual([f.rule for f in findings], ["noqa", "type-ignore", "todo-hack"])

    def test_removed_lines_and_outside_source_dirs_ignored(self) -> None:
        diffs = parse_unified_diff(_read_fixture("basic_u0.diff"))
        findings = scan_file_diffs(diffs, source_dirs=DEFAULT_SOURCE_DIRS)
        self.assertEqual(
            [(f.path, f.line_no, f.rule) for f in findings],
            [
                ("src/app/core/x.py", 12, "noqa"),
                ("src/app/new_mod.py", 2, "type-ignore"),
            ],
        )

    def test_allow_rules_suppress_matching_path_and_pattern_only(self) -> None:
        diffs = (
            FileDiff(
                path="src/legacy/sdk.py",
                status="modified",
                added_lines=(
                    AddedLine(5, "x = 1  # type: ignore"),
                    AddedLine(6, "y = 2  # noqa"),
                ),
            ),
            FileDiff(
                path="src/core/app.py",
                status="modified",
                added_lines=(AddedLine(9, "z = 3  # type: ignore"),),
            ),
        )
        allow = (
            AllowRule(
                path="src/legacy/**",
                pattern="type-ignore",
                reason="untyped vendor SDK",
            ),
        )

        findings = scan_file_diffs(
            diffs,
            source_dirs=DEFAULT_SOURCE_DIRS,
            allow_rules=allow,
        )
        self.assertEqual(len(findings), 3)
        self.assertTrue(findings[0].allowed)
        self.assertEqual(findings[0].allow_reason, "untyped vendor SDK")
        self.assertFalse(findings[1].allowed)
        self.assertFalse(findings[2].allowed)
        self.assertTrue(has_blocking_findings(findings))

        only_allowed = scan_file_diffs(
            (
                FileDiff(
                    path="src/legacy/sdk.py",
                    status="modified",
                    added_lines=(AddedLine(5, "x = 1  # type: ignore"),),
                ),
            ),
            source_dirs=DEFAULT_SOURCE_DIRS,
            allow_rules=allow,
        )
        self.assertFalse(has_blocking_findings(only_allowed))

    def test_unknown_allow_pattern_raises_policy_error(self) -> None:
        with self.assertRaises(PolicyError) as ctx:
            scan_file_diffs(
                (),
                source_dirs=DEFAULT_SOURCE_DIRS,
                allow_rules=(AllowRule("src/**", "bad-rule", "nope"),),
            )
        self.assertIn("bad-rule", str(ctx.exception))

    def test_typescript_suppression_and_test_weakening_patterns(self) -> None:
        diffs = (
            FileDiff(
                path="src/index.ts",
                status="added",
                added_lines=(
                    AddedLine(1, "// @ts-ignore"),
                    AddedLine(2, "// @ts-expect-error"),
                    AddedLine(3, "// @ts-nocheck"),
                    AddedLine(4, "// biome-ignore lint/suspicious/noExplicitAny: x"),
                    AddedLine(5, "// biome-ignore-all lint/style: file"),
                    AddedLine(6, 'const note = "ts-nocheck without at";'),
                ),
            ),
            FileDiff(
                path="tests/smoke.test.ts",
                status="added",
                added_lines=(
                    AddedLine(1, 'it.only("focus", () => {});'),
                    AddedLine(2, 'describe.skip("skipped", () => {});'),
                ),
            ),
        )

        findings = scan_file_diffs(diffs, source_dirs=DEFAULT_SOURCE_DIRS)
        self.assertEqual(
            [(f.path, f.line_no, f.rule) for f in findings],
            [
                ("src/index.ts", 1, "ts-ignore"),
                ("src/index.ts", 2, "ts-ignore"),
                ("src/index.ts", 3, "ts-ignore"),
                ("src/index.ts", 4, "biome-ignore"),
                ("src/index.ts", 5, "biome-ignore"),
                ("tests/smoke.test.ts", 1, "js-skip-only"),
                ("tests/smoke.test.ts", 2, "js-skip-only"),
            ],
        )
        self.assertTrue(all(f.hint for f in findings))
        self.assertIn("fix:", format_findings(findings))

    def test_pragma_no_cover_blocked_ignored_outside_source_and_allowable(self) -> None:
        diffs = (
            FileDiff(
                path="src/mod.py",
                status="modified",
                added_lines=(AddedLine(4, "    return 0  # pragma:  no cover"),),
            ),
            FileDiff(
                path="docs/guide.md",
                status="modified",
                added_lines=(AddedLine(2, "example # pragma: no cover"),),
            ),
        )
        findings = scan_file_diffs(diffs, source_dirs=DEFAULT_SOURCE_DIRS)
        self.assertEqual([(f.path, f.line_no, f.rule) for f in findings], [("src/mod.py", 4, "pragma-no-cover")])
        self.assertIn("exclude_lines", findings[0].hint or "")
        self.assertIn("fix:", format_findings(findings))
        self.assertTrue(has_blocking_findings(findings))

        allowed = scan_file_diffs(
            diffs,
            source_dirs=DEFAULT_SOURCE_DIRS,
            allow_rules=(
                AllowRule(
                    path="src/mod.py",
                    pattern="pragma-no-cover",
                    reason="platform guard",
                ),
            ),
        )
        self.assertFalse(has_blocking_findings(allowed))
        self.assertTrue(allowed[0].allowed)

    def test_csharp_suppression_and_test_weakening_patterns(self) -> None:
        diffs = (
            FileDiff(
                path="src/Demo.Core/Service.cs",
                status="added",
                added_lines=(
                    AddedLine(1, "# pragma warning disable CS8600"),
                    AddedLine(2, '[assembly: SuppressMessage("Style", "IDE0059")]'),
                    AddedLine(3, '[System.Diagnostics.CodeAnalysis.SuppressMessageAttribute("Design", "CA1031")]'),
                    AddedLine(4, "#nullable disable"),
                    AddedLine(5, "// ReSharper disable UnusedMember.Global"),
                    AddedLine(6, "#pragma warning restore CS8600"),
                    AddedLine(7, "#nullable enable"),
                    AddedLine(8, "#nullable restore"),
                    AddedLine(9, "// ReSharper restore all"),
                    AddedLine(10, "[JsonIgnore]"),
                    AddedLine(11, "[XmlIgnore]"),
                    AddedLine(12, "[IgnoreDataMember]"),
                    AddedLine(13, "[System.Text.Json.Serialization.JsonIgnore]"),
                    AddedLine(14, "var head = items.Skip(1);"),
                ),
            ),
            FileDiff(
                path="src/Demo.Core/Demo.Core.csproj",
                status="modified",
                added_lines=(
                    AddedLine(1, "<NoWarn>$(NoWarn);CS8600</NoWarn>"),
                    AddedLine(2, "</NoWarn>"),
                    AddedLine(3, "<NoWarning>false</NoWarning>"),
                ),
            ),
            FileDiff(
                path="tests/Demo.Tests/UnitTests.cs",
                status="added",
                added_lines=(
                    AddedLine(1, '[Fact(Skip = "flaky")]'),
                    AddedLine(2, '[Xunit.Theory(DisplayName = "x", Skip = "broken")]'),
                    AddedLine(3, '    Skip = "multiline"'),
                    AddedLine(4, "[Ignore]"),
                    AddedLine(5, '[Ignore("pending")]'),
                    AddedLine(6, '[IgnoreAttribute("pending")]'),
                    AddedLine(7, '[Test, Ignore("pending")]'),
                    AddedLine(8, '[NUnit.Framework.Ignore("pending")]'),
                    AddedLine(9, "[Ignore, Test]"),
                    AddedLine(10, "[Fact]"),
                    AddedLine(11, '[Fact(DisplayName = "Skip test")]'),
                ),
            ),
            FileDiff(
                path="docs/guide.md",
                status="modified",
                added_lines=(AddedLine(1, "#pragma warning disable CS0168"),),
            ),
        )

        findings = scan_file_diffs(diffs, source_dirs=DEFAULT_SOURCE_DIRS)
        self.assertEqual(
            [(f.path, f.line_no, f.rule) for f in findings],
            [
                ("src/Demo.Core/Service.cs", 1, "csharp-pragma-disable"),
                ("src/Demo.Core/Service.cs", 2, "csharp-suppress-message"),
                ("src/Demo.Core/Service.cs", 3, "csharp-suppress-message"),
                ("src/Demo.Core/Service.cs", 4, "csharp-nullable-disable"),
                ("src/Demo.Core/Service.cs", 5, "csharp-resharper-disable"),
                ("src/Demo.Core/Demo.Core.csproj", 1, "csharp-nowarn"),
                ("tests/Demo.Tests/UnitTests.cs", 1, "csharp-test-skip"),
                ("tests/Demo.Tests/UnitTests.cs", 2, "csharp-test-skip"),
                ("tests/Demo.Tests/UnitTests.cs", 3, "csharp-test-skip"),
                ("tests/Demo.Tests/UnitTests.cs", 4, "csharp-test-ignore"),
                ("tests/Demo.Tests/UnitTests.cs", 5, "csharp-test-ignore"),
                ("tests/Demo.Tests/UnitTests.cs", 6, "csharp-test-ignore"),
                ("tests/Demo.Tests/UnitTests.cs", 7, "csharp-test-ignore"),
                ("tests/Demo.Tests/UnitTests.cs", 8, "csharp-test-ignore"),
                ("tests/Demo.Tests/UnitTests.cs", 9, "csharp-test-ignore"),
            ],
        )
        self.assertTrue(all(f.hint for f in findings))
        self.assertIn("fix:", format_findings(findings))

        allowed = scan_file_diffs(
            (
                FileDiff(
                    path="src/Demo.Core/Service.cs",
                    status="modified",
                    added_lines=(AddedLine(1, "#pragma warning disable CS8600"),),
                ),
            ),
            source_dirs=DEFAULT_SOURCE_DIRS,
            allow_rules=(
                AllowRule(
                    path="src/Demo.Core/**",
                    pattern="csharp-pragma-disable",
                    reason="interop boundary",
                ),
            ),
        )
        self.assertFalse(has_blocking_findings(allowed))
        self.assertTrue(allowed[0].allowed)


class FormatFindingsTests(unittest.TestCase):
    def test_format_matches_spec_examples(self) -> None:
        f1 = Finding(
            rule="noqa",
            message="x = 1  # noqa",
            path="src/app/core/x.py",
            line_no=12,
        )
        f2 = Finding(
            rule="protected",
            message="modified while locked",
            path="pyproject.toml",
        )
        self.assertEqual(
            format_finding(f1),
            "src/app/core/x.py:12: [noqa] x = 1  # noqa",
        )
        self.assertEqual(
            format_finding(f2),
            "pyproject.toml: [protected] modified while locked",
        )
        self.assertEqual(
            format_findings((f1, f2)),
            "src/app/core/x.py:12: [noqa] x = 1  # noqa\n"
            "pyproject.toml: [protected] modified while locked\n"
            "2 findings (0 allowed)",
        )

    def test_format_singular_and_allowed(self) -> None:
        allowed = Finding(
            rule="type-ignore",
            message="x = 1  # type: ignore",
            path="src/legacy/a.py",
            line_no=4,
            allowed=True,
            allow_reason="vendor SDK",
        )
        self.assertEqual(
            format_findings((allowed,)),
            "src/legacy/a.py:4: [type-ignore] (allowed: vendor SDK) x = 1  # type: ignore\n"
            "1 finding (1 allowed)",
        )
        self.assertEqual(format_findings(()), "0 findings (0 allowed)")

    def test_format_finding_renders_fix_hint_only_for_blocking_findings(self) -> None:
        blocking = Finding(
            rule="noqa",
            message="x = 1  # noqa",
            path="src/a.py",
            line_no=1,
            hint="Remove the suppression.",
        )
        allowed = Finding(
            rule="noqa",
            message="x = 1  # noqa",
            path="src/a.py",
            line_no=1,
            allowed=True,
            allow_reason="legacy",
            hint="Remove the suppression.",
        )
        notice = Finding(
            rule="protected",
            message="modified",
            path="pyproject.toml",
            notice=True,
            hint="Should not render",
        )
        self.assertEqual(
            format_finding(blocking),
            "src/a.py:1: [noqa] x = 1  # noqa\n  fix: Remove the suppression.",
        )
        self.assertNotIn("fix:", format_finding(allowed))
        self.assertNotIn("fix:", format_finding(notice))

        scanned = scan_file_diffs(
            (
                FileDiff(
                    path="src/a.py",
                    status="added",
                    added_lines=(AddedLine(1, "x = 1  # noqa"),),
                ),
            ),
            source_dirs=DEFAULT_SOURCE_DIRS,
        )
        self.assertIsNotNone(scanned[0].hint)
        self.assertIn("fix:", format_findings(scanned))


class GitIntegrationTests(unittest.TestCase):
    def test_working_mode_with_head_scans_modified_and_untracked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root)
            _write_blueprint(root)
            (root / ".gitignore").write_text("*.ignored.py\n", encoding="utf-8")
            (root / "src" / "tài liệu").mkdir(parents=True)
            (root / "docs").mkdir()
            (root / "src" / "tracked.py").write_text("a = 1\n", encoding="utf-8")
            _run_git(root, "add", ".")
            _run_git(root, "commit", "-m", "initial")

            (root / "src" / "tracked.py").write_text("a = 1  # noqa\n", encoding="utf-8")
            (root / "src" / "tài liệu" / "new file.py").write_bytes(
                b"b = 2  # type: ignore\r\n"
            )
            (root / "src" / "bin.dat").write_bytes(b"\x00\x01# noqa\x02")
            (root / "src" / "skip.ignored.py").write_text("c = 3  # noqa\n", encoding="utf-8")
            (root / "docs" / "a.md").write_text("# noqa\n", encoding="utf-8")

            policy = load_policy(root)
            findings = scan_repo(root, policy, mode="working")
            self.assertEqual(
                [(f.path, f.line_no, f.rule) for f in findings],
                [
                    ("src/tracked.py", 1, "noqa"),
                    ("src/tài liệu/new file.py", 1, "type-ignore"),
                ],
            )

    def test_working_and_staged_without_head(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root)
            _write_blueprint(root)
            (root / "src").mkdir()
            (root / "src" / "staged.py").write_text("a = 1  # noqa\n", encoding="utf-8")
            _run_git(root, "add", "src/staged.py")
            (root / "src" / "untracked.py").write_text(
                "b = 2  # TODO: fix\n", encoding="utf-8"
            )

            policy = load_policy(root)
            staged = scan_repo(root, policy, mode="staged")
            self.assertEqual(
                [(f.path, f.line_no, f.rule) for f in staged],
                [("src/staged.py", 1, "noqa")],
            )

            working = scan_repo(root, policy, mode="working")
            self.assertEqual(
                [(f.path, f.line_no, f.rule) for f in working],
                [
                    ("src/staged.py", 1, "noqa"),
                    ("src/untracked.py", 1, "todo-hack"),
                ],
            )

    def test_staged_and_range_modes_and_rename(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root)
            _write_blueprint(root)
            (root / "src").mkdir()
            (root / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
            _run_git(root, "add", ".")
            _run_git(root, "commit", "-m", "base")
            base_sha = _run_git(root, "rev-parse", "HEAD").strip()

            (root / "src" / "app.py").write_text("x = 1  # noqa\n", encoding="utf-8")
            _run_git(root, "add", "src/app.py")
            _run_git(root, "commit", "-m", "feature")
            head_sha = _run_git(root, "rev-parse", "HEAD").strip()

            # Unstaged edit and untracked file should not leak into staged or range.
            (root / "src" / "app.py").write_text(
                "x = 1  # noqa\ny = 2  # pyright: ignore\n", encoding="utf-8"
            )
            (root / "src" / "extra.py").write_text("z = 3  # noqa\n", encoding="utf-8")
            (root / "src" / "staged_only.py").write_text(
                "s = 4  # unittest.skip\n", encoding="utf-8"
            )
            _run_git(root, "add", "src/staged_only.py")

            policy = load_policy(root)
            staged = scan_repo(root, policy, mode="staged")
            self.assertEqual(
                [(f.path, f.line_no, f.rule) for f in staged],
                [("src/staged_only.py", 1, "unittest-skip")],
            )

            ranged = scan_repo(
                root, policy, mode="range", diff_range=f"{base_sha}...{head_sha}"
            )
            self.assertEqual(
                [(f.path, f.line_no, f.rule) for f in ranged],
                [("src/app.py", 1, "noqa")],
            )

            # Rename of a committed file reported as delete + add under --no-renames.
            _run_git(root, "mv", "src/app.py", "src/moved.py")
            diffs = collect_diff_files(root, mode="staged")
            statuses = {fd.path: fd.status for fd in diffs}
            self.assertEqual(statuses["src/app.py"], "deleted")
            self.assertEqual(statuses["src/moved.py"], "added")

    def test_cli_exits_three_on_unknown_guardrail_allow_pattern(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root)
            _write_blueprint(
                root,
                {
                    "guardrail_allow": [
                        {"path": "src/**", "pattern": "does-not-exist", "reason": "bad"}
                    ]
                },
            )
            prev = Path.cwd()
            stdout = io.StringIO()
            stderr = io.StringIO()
            os.chdir(root)
            try:
                with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                    code = cli.main(["status"])
            finally:
                os.chdir(prev)

        self.assertEqual(code, cli.EXIT_CONFIG)
        self.assertIn("does-not-exist", stderr.getvalue())


def _run_cli(cwd: Path, argv: list[str]) -> tuple[int, str, str]:
    prev = Path.cwd()
    stdout = io.StringIO()
    stderr = io.StringIO()
    os.chdir(cwd)
    try:
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = cli.main(argv)
    finally:
        os.chdir(prev)
    return code, stdout.getvalue(), stderr.getvalue()


class ProtectedAndFloorGuardsTests(unittest.TestCase):
    def test_expand_protected_files_handles_globs_extra_dirs_and_unmatched(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root)
            _write_blueprint(
                root,
                {
                    "protected_files": [
                        "pyproject.toml",
                        ".github/workflows/*",
                        "docs/prompts/**",
                        "missing.cfg",
                        "docs/prompts/dir_only",
                    ]
                },
            )
            (root / "pyproject.toml").write_text("[project]\n", encoding="utf-8")
            (root / ".github" / "workflows").mkdir(parents=True)
            (root / ".github" / "workflows" / "ci.yml").write_text("name: ci\n", encoding="utf-8")
            (root / "docs" / "prompts" / "sub").mkdir(parents=True)
            (root / "docs" / "prompts" / "sub" / "p.md").write_text("hi\n", encoding="utf-8")
            # Directory matching exact non-glob pattern must not be returned as a file.
            (root / "docs" / "prompts" / "dir_only").mkdir()
            (root / ".claude").mkdir()
            (root / ".claude" / "settings.json").write_text("{}\n", encoding="utf-8")

            policy = load_policy(root)
            patterns = get_protected_patterns(policy)
            matched, unmatched = expand_protected_files(
                root,
                patterns,
                extra_files=(".claude/settings.json", ".claude/missing.json"),
            )

            self.assertEqual(
                matched,
                (
                    ".blueprint.json",
                    ".claude/settings.json",
                    ".github/workflows/ci.yml",
                    "docs/prompts/sub/p.md",
                    "pyproject.toml",
                ),
            )
            self.assertEqual(unmatched, ("missing.cfg", "docs/prompts/dir_only"))

    def test_protected_files_detected_across_modes_and_unlock_states(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root)
            _run_git(root, "config", "core.hooksPath", ".githooks")
            _write_blueprint(
                root,
                {
                    "protected_files": [
                        "pyproject.toml",
                        ".github/workflows/*",
                        "AGENTS.md",
                    ]
                },
            )
            (root / "pyproject.toml").write_text("v = 1\n", encoding="utf-8")
            (root / "AGENTS.md").write_text("# agents\n", encoding="utf-8")
            (root / ".github" / "workflows").mkdir(parents=True)
            (root / ".github" / "workflows" / "ci.yml").write_text("name: ci\n", encoding="utf-8")

            # Initial commit (no HEAD) with staged protected files passes protected check.
            _run_git(root, "add", ".")
            policy = load_policy(root)
            initial_findings = check_repo(root, policy, mode="staged")
            self.assertEqual(initial_findings, ())
            self.assertFalse(has_blocking_findings(initial_findings))

            _run_git(root, "commit", "-m", "initial")
            base_sha = _run_git(root, "rev-parse", "HEAD").strip()

            # Modify, delete, and add untracked file matching protected glob while locked.
            (root / "pyproject.toml").write_text("v = 2\n", encoding="utf-8")
            (root / "AGENTS.md").unlink()
            (root / ".github" / "workflows" / "extra.yml").write_text("name: x\n", encoding="utf-8")

            working_locked = check_repo(root, policy, mode="working")
            self.assertTrue(has_blocking_findings(working_locked))
            self.assertEqual(
                {(f.path, f.rule, f.message) for f in working_locked},
                {
                    ("pyproject.toml", "protected", "modified while locked"),
                    ("AGENTS.md", "protected", "deleted while locked"),
                    (".github/workflows/extra.yml", "protected", "added while locked"),
                },
            )

            # Stage changes while locked -> check --staged fails.
            _run_git(root, "add", "-A")
            staged_locked = check_repo(root, policy, mode="staged")
            self.assertTrue(has_blocking_findings(staged_locked))
            code, stdout, _stderr = _run_cli(root, ["check", "--staged"])
            self.assertEqual(code, cli.EXIT_FAIL)
            self.assertIn("[protected] modified while locked", stdout)

            # Unlock -> check --working and check --staged pass.
            set_unlocked(root, True)
            self.assertEqual(check_repo(root, policy, mode="working"), ())
            self.assertEqual(check_repo(root, policy, mode="staged"), ())

            # Re-locking before commit rejects staged protected changes.
            set_unlocked(root, False)
            self.assertTrue(has_blocking_findings(check_repo(root, policy, mode="staged")))

            # Unlock, commit, and verify --range emits non-blocking notice.
            set_unlocked(root, True)
            _run_git(root, "commit", "-m", "update protected")
            head_sha = _run_git(root, "rev-parse", "HEAD").strip()
            set_unlocked(root, False)

            range_findings = check_repo(
                root, policy, mode="range", diff_range=f"{base_sha}...{head_sha}"
            )
            self.assertFalse(has_blocking_findings(range_findings))
            self.assertEqual(len(range_findings), 3)
            self.assertTrue(all(f.notice and f.rule == "protected" for f in range_findings))
            code, stdout, _stderr = _run_cli(
                root, ["check", "--range", f"{base_sha}...{head_sha}"]
            )
            self.assertEqual(code, cli.EXIT_OK)
            self.assertIn("[protected] (notice)", stdout)
            self.assertIn("0 findings (0 allowed, 3 notices)", stdout)

    def test_rename_of_protected_file_detected(self) -> None:
        diffs = (
            FileDiff(path="pyproject.toml", status="deleted"),
            FileDiff(path="pyproject.bak", status="added"),
        )
        findings = check_protected_files(
            diffs,
            ("pyproject.toml",),
            mode="staged",
            unlocked=False,
            repo_has_head=True,
        )
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0].path, "pyproject.toml")
        self.assertEqual(findings[0].message, "deleted while locked")

    def test_verify_staging_guard_only_runs_in_staged_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root)
            _run_git(root, "config", "core.hooksPath", ".githooks")
            _write_blueprint(root, {"protected_files": []})
            (root / "src").mkdir()
            (root / "src" / "ok.py").write_text("x = 1\n", encoding="utf-8")
            _run_git(root, "add", ".")
            _run_git(root, "commit", "-m", "initial")

            (root / ".verify" / "sub").mkdir(parents=True)
            (root / ".verify" / "REPORT.md").write_text("ok\n", encoding="utf-8")
            (root / ".verify" / "sub" / "empty.txt").write_text("", encoding="utf-8")

            policy = load_policy(root)
            # Untracked .verify/ files do not fail --working.
            self.assertEqual(check_repo(root, policy, mode="working"), ())

            # Force-staging .verify/ files fails --staged.
            _run_git(root, "add", "-f", ".verify/REPORT.md", ".verify/sub/empty.txt")
            staged = check_repo(root, policy, mode="staged")
            self.assertTrue(has_blocking_findings(staged))
            self.assertEqual(
                {(f.path, f.rule) for f in staged},
                {
                    (".verify/REPORT.md", "verify-staged"),
                    (".verify/sub/empty.txt", "verify-staged"),
                },
            )
            code, stdout, _stderr = _run_cli(root, ["check", "--staged"])
            self.assertEqual(code, cli.EXIT_FAIL)
            self.assertIn("[verify-staged]", stdout)

            # Deleted .verify/ cleanup staged is allowed.
            self.assertEqual(
                check_verify_staged((FileDiff(path=".verify/REPORT.md", status="deleted"),)),
                (),
            )

    def test_hooks_path_guard_across_modes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root)
            _write_blueprint(root, {"protected_files": []})
            (root / "README.md").write_text("hi\n", encoding="utf-8")
            _run_git(root, "add", ".")
            _run_git(root, "commit", "-m", "initial")
            sha = _run_git(root, "rev-parse", "HEAD").strip()

            policy = load_policy(root)
            # Unset core.hooksPath fails working and staged, skips range.
            self.assertEqual(
                [f.rule for f in check_hooks_path(root)],
                ["hooks-path"],
            )
            code, stdout, _stderr = _run_cli(root, ["check", "--working"])
            self.assertEqual(code, cli.EXIT_FAIL)
            self.assertIn("[hooks-path]", stdout)
            self.assertEqual(
                [f.rule for f in check_repo(root, policy, mode="staged")],
                ["hooks-path"],
            )
            self.assertEqual(
                check_repo(root, policy, mode="range", diff_range=f"{sha}...{sha}"),
                (),
            )

            # Wrong value fails.
            _run_git(root, "config", "core.hooksPath", ".hooks")
            wrong = check_hooks_path(root)
            self.assertEqual(len(wrong), 1)
            self.assertIn(".hooks", wrong[0].message)

            # Expected value passes.
            _run_git(root, "config", "core.hooksPath", ".githooks")
            self.assertEqual(check_hooks_path(root), ())
            code, _stdout, _stderr = _run_cli(root, ["check", "--working"])
            self.assertEqual(code, cli.EXIT_OK)

    def test_check_range_invalid_ref_returns_exit_three(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root)
            _write_blueprint(root, {"protected_files": []})
            code, _stdout, stderr = _run_cli(
                root, ["check", "--range", "nonexistent_ref...HEAD"]
            )
        self.assertEqual(code, cli.EXIT_CONFIG)
        self.assertTrue(stderr.strip())


if __name__ == "__main__":
    unittest.main()
