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
    collect_diff_files,
    format_finding,
    format_findings,
    has_blocking_findings,
    parse_unified_diff,
    scan_file_diffs,
    scan_repo,
)
from ai_guard.core.policy import AllowRule, DEFAULT_SOURCE_DIRS, PolicyError, load_policy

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
    def test_catalog_contains_exact_ten_patterns_and_categories(self) -> None:
        expected = {
            "noqa": "lint-bypass",
            "type-ignore": "lint-bypass",
            "pyright-ignore": "lint-bypass",
            "eslint-disable": "lint-bypass",
            "ts-ignore": "lint-bypass",
            "biome-ignore": "lint-bypass",
            "todo-hack": "marker",
            "pytest-skip": "test-weakening",
            "unittest-skip": "test-weakening",
            "js-skip-only": "test-weakening",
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
                ("src/patterns.ts", 1, "eslint-disable"),
                ("src/patterns.ts", 2, "ts-ignore"),
                ("src/patterns.ts", 3, "ts-ignore"),
                ("src/patterns.ts", 4, "biome-ignore"),
                ("src/patterns.ts", 5, "js-skip-only"),
                ("src/patterns.ts", 6, "js-skip-only"),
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


if __name__ == "__main__":
    unittest.main()
