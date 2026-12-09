"""Unit tests for ai_guard.core.policy."""

from __future__ import annotations

import os
import stat
import tempfile
import unittest
from pathlib import Path

from ai_guard.core.policy import (
    DEFAULT_AUTONOMY_BACKLOG,
    DEFAULT_AUTONOMY_BASE,
    DEFAULT_AUTONOMY_BRANCH_PREFIX,
    DEFAULT_AUTONOMY_MERGE,
    DEFAULT_AUTONOMY_REVIEW_GATES,
    DEFAULT_CI_REVIEW_API_KEY_ENV,
    DEFAULT_CI_REVIEW_MAX_DIFF_BYTES,
    DEFAULT_CI_REVIEW_MAX_OUTPUT_TOKENS,
    DEFAULT_CI_REVIEW_MAX_REVIEWS_PER_PR,
    DEFAULT_CI_REVIEW_TIMEOUT_SECONDS,
    DEFAULT_COVERAGE_MIN_PERCENT,
    DEFAULT_COVERAGE_SOURCE,
    DEFAULT_MEDIA_PATHS,
    DEFAULT_SOURCE_DIRS,
    DEFAULT_TIER1_MAX_LINES,
    DEFAULT_VULTURE_MIN_CONFIDENCE,
    DEFAULT_VULTURE_PATHS,
    POLICY_FILENAME,
    SUPPORTED_SCHEMAS,
    AllowRule,
    AutonomyBudgetsConfig,
    AutonomyCiReviewConfig,
    AutonomyConfig,
    AutonomyNotificationsConfig,
    CiReviewerSpec,
    CleanCodeConfig,
    CoverageGateConfig,
    MediaConfig,
    Policy,
    PolicyError,
    ReviewerCommandConfig,
    VultureGateConfig,
    load_policy,
    parse_policy,
)
from ai_guard import __version__
from ai_guard.core.version import Clause, satisfies


def _minimal_payload() -> dict[str, object]:
    return {
        "schema_version": 1,
        "engine": ">=0.1,<0.2",
        "engine_source": "git+https://github.com/OWNER/ai-dev-blueprint",
        "stacks": ["python"],
        "harnesses": ["antigravity", "claude"],
        "protected_files": ["pyproject.toml", ".githooks/*"],
    }


class ParsePolicyTests(unittest.TestCase):
    def test_parses_full_valid_policy(self) -> None:
        raw = {
            "schema_version": 1,
            "engine": ">=0.1,<0.2",
            "engine_source": "git+https://github.com/OWNER/ai-dev-blueprint",
            "stacks": ["python"],
            "harnesses": ["antigravity", "claude"],
            "source_dirs": ["src/**", "tests/**"],
            "protected_files": [".githooks/*", ".blueprint.json", "pyproject.toml"],
            "guardrail_allow": [
                {
                    "path": "src/legacy/**",
                    "pattern": "type-ignore",
                    "reason": "untyped vendor SDK",
                }
            ],
            "deny_extra": [r"rm\s+-rf"],
            "tier1_max_lines": 40,
        }

        policy = parse_policy(raw)

        self.assertIsInstance(policy, Policy)
        self.assertEqual(SUPPORTED_SCHEMAS, frozenset({1}))
        self.assertEqual(policy.schema_version, 1)
        self.assertEqual(policy.engine, ">=0.1,<0.2")
        self.assertEqual(
            policy.engine_range,
            (Clause(">=", (0, 1, 0)), Clause("<", (0, 2, 0))),
        )
        self.assertEqual(
            policy.engine_source,
            "git+https://github.com/OWNER/ai-dev-blueprint",
        )
        self.assertEqual(policy.stacks, ("python",))
        self.assertEqual(policy.harnesses, ("antigravity", "claude"))
        self.assertEqual(policy.source_dirs, ("src/**", "tests/**"))
        self.assertEqual(
            policy.protected_files,
            (".githooks/*", ".blueprint.json", "pyproject.toml"),
        )
        self.assertEqual(
            policy.guardrail_allow,
            (
                AllowRule(
                    path="src/legacy/**",
                    pattern="type-ignore",
                    reason="untyped vendor SDK",
                ),
            ),
        )
        self.assertEqual(policy.deny_extra, (r"rm\s+-rf",))
        self.assertEqual(policy.tier1_max_lines, 40)

    def test_applies_defaults_and_implicit_blueprint_json(self) -> None:
        policy = parse_policy(_minimal_payload())

        self.assertEqual(policy.source_dirs, DEFAULT_SOURCE_DIRS)
        self.assertEqual(policy.source_dirs, ("src/**", "tests/**"))
        self.assertEqual(policy.guardrail_allow, ())
        self.assertEqual(policy.deny_extra, ())
        self.assertEqual(policy.tier1_max_lines, DEFAULT_TIER1_MAX_LINES)
        self.assertEqual(policy.tier1_max_lines, 30)
        self.assertEqual(
            policy.protected_files,
            ("pyproject.toml", ".githooks/*", ".blueprint.json"),
        )

    def test_does_not_duplicate_blueprint_json_in_protected_files(self) -> None:
        raw = _minimal_payload()
        raw["protected_files"] = [".blueprint.json", "pyproject.toml"]

        policy = parse_policy(raw)

        self.assertEqual(policy.protected_files.count(".blueprint.json"), 1)

    def test_normalizes_backslashes_in_glob_paths(self) -> None:
        raw = _minimal_payload()
        raw["source_dirs"] = [r"src\**", r"tests\unit\**"]
        raw["protected_files"] = [r".githooks\*", r"docs\prompts\*"]
        raw["guardrail_allow"] = [
            {
                "path": r"src\legacy\**",
                "pattern": "noqa",
                "reason": "legacy",
            }
        ]

        policy = parse_policy(raw)

        self.assertEqual(policy.source_dirs, ("src/**", "tests/unit/**"))
        self.assertEqual(
            policy.protected_files,
            (".githooks/*", "docs/prompts/*", ".blueprint.json"),
        )
        self.assertEqual(policy.guardrail_allow[0].path, "src/legacy/**")

    def test_rejects_non_object_root(self) -> None:
        for root in ([], "str", 123, None):
            with self.subTest(root=root):
                with self.assertRaises(PolicyError) as ctx:
                    parse_policy(root)
                self.assertIsInstance(ctx.exception, ValueError)

    def test_rejects_schema_version_errors(self) -> None:
        cases: list[dict[str, object]] = [
            {k: v for k, v in _minimal_payload().items() if k != "schema_version"},
            {**_minimal_payload(), "schema_version": 2},
            {**_minimal_payload(), "schema_version": 0},
            {**_minimal_payload(), "schema_version": "1"},
            {**_minimal_payload(), "schema_version": True},
        ]
        for raw in cases:
            with self.subTest(schema_version=raw.get("schema_version")):
                with self.assertRaises(PolicyError) as ctx:
                    parse_policy(raw)
                self.assertIn("schema_version", str(ctx.exception))

    def test_checks_schema_version_before_unknown_keys(self) -> None:
        raw = {**_minimal_payload(), "schema_version": 2, "future_key": 123}
        with self.assertRaises(PolicyError) as ctx:
            parse_policy(raw)
        message = str(ctx.exception)
        self.assertIn("schema_version", message)
        self.assertNotIn("future_key", message)

    def test_rejects_unknown_key(self) -> None:
        raw = {**_minimal_payload(), "stack": ["python"]}
        with self.assertRaises(PolicyError) as ctx:
            parse_policy(raw)
        self.assertIn("stack", str(ctx.exception))

    def test_rejects_missing_required_keys(self) -> None:
        required = ("engine", "engine_source", "stacks", "harnesses", "protected_files")
        for key in required:
            with self.subTest(missing=key):
                raw = {k: v for k, v in _minimal_payload().items() if k != key}
                with self.assertRaises(PolicyError) as ctx:
                    parse_policy(raw)
                self.assertIn(key, str(ctx.exception))

    def test_rejects_invalid_engine_range(self) -> None:
        for bad_range in ("", "not-a-range", ">=0.1.0.dev0"):
            with self.subTest(engine=bad_range):
                raw = {**_minimal_payload(), "engine": bad_range}
                with self.assertRaises(PolicyError):
                    parse_policy(raw)

    def test_rejects_invalid_field_types_and_values(self) -> None:
        bad_payloads: list[tuple[str, dict[str, object]]] = [
            ("engine_source_int", {**_minimal_payload(), "engine_source": 123}),
            ("engine_source_empty", {**_minimal_payload(), "engine_source": "   "}),
            ("stacks_str", {**_minimal_payload(), "stacks": "python"}),
            ("stacks_item_int", {**_minimal_payload(), "stacks": [1]}),
            ("stacks_item_empty", {**_minimal_payload(), "stacks": [""]}),
            ("harnesses_str", {**_minimal_payload(), "harnesses": "claude"}),
            ("source_dirs_dict", {**_minimal_payload(), "source_dirs": {}}),
            ("protected_files_int", {**_minimal_payload(), "protected_files": [1]}),
            ("deny_extra_str", {**_minimal_payload(), "deny_extra": "rm"}),
            ("deny_extra_bad_regex", {**_minimal_payload(), "deny_extra": ["[unclosed"]}),
            ("tier1_bool", {**_minimal_payload(), "tier1_max_lines": True}),
            ("tier1_str", {**_minimal_payload(), "tier1_max_lines": "30"}),
            ("tier1_zero", {**_minimal_payload(), "tier1_max_lines": 0}),
            ("tier1_neg", {**_minimal_payload(), "tier1_max_lines": -5}),
            ("allow_not_list", {**_minimal_payload(), "guardrail_allow": {}}),
            ("allow_entry_not_dict", {**_minimal_payload(), "guardrail_allow": ["bad"]}),
            (
                "allow_missing_reason",
                {
                    **_minimal_payload(),
                    "guardrail_allow": [{"path": "src/**", "pattern": "noqa"}],
                },
            ),
            (
                "allow_extra_key",
                {
                    **_minimal_payload(),
                    "guardrail_allow": [
                        {
                            "path": "src/**",
                            "pattern": "noqa",
                            "reason": "ok",
                            "extra": "x",
                        }
                    ],
                },
            ),
            (
                "allow_empty_value",
                {
                    **_minimal_payload(),
                    "guardrail_allow": [
                        {"path": "src/**", "pattern": " ", "reason": "ok"}
                    ],
                },
            ),
            (
                "allow_non_str",
                {
                    **_minimal_payload(),
                    "guardrail_allow": [
                        {"path": "src/**", "pattern": 123, "reason": "ok"}
                    ],
                },
            ),
        ]

        for label, raw in bad_payloads:
            with self.subTest(label=label):
                with self.assertRaises(PolicyError):
                    parse_policy(raw)

    def test_rejects_unknown_guardrail_allow_pattern(self) -> None:
        raw = {
            **_minimal_payload(),
            "guardrail_allow": [
                {"path": "src/**", "pattern": "not-a-real-pattern", "reason": "test"}
            ],
        }
        with self.assertRaises(PolicyError) as ctx:
            parse_policy(raw)
        self.assertIn("not-a-real-pattern", str(ctx.exception))

    def test_validates_stacks_against_registry(self) -> None:
        empty_stacks = parse_policy({**_minimal_payload(), "stacks": []})
        self.assertEqual(empty_stacks.stacks, ())

        ts_only = parse_policy({**_minimal_payload(), "stacks": ["typescript"]})
        self.assertEqual(ts_only.stacks, ("typescript",))

        multi = parse_policy({**_minimal_payload(), "stacks": ["python", "typescript"]})
        self.assertEqual(multi.stacks, ("python", "typescript"))

        media_only = parse_policy({**_minimal_payload(), "stacks": ["media"]})
        self.assertEqual(media_only.stacks, ("media",))
        self.assertEqual(media_only.media, MediaConfig())

        csharp_only = parse_policy({**_minimal_payload(), "stacks": ["csharp"]})
        self.assertEqual(csharp_only.stacks, ("csharp",))

        multi_csharp = parse_policy(
            {
                **_minimal_payload(),
                "stacks": ["python", "typescript", "csharp"],
                "guardrail_allow": [
                    {
                        "path": "src/Demo.Core/**",
                        "pattern": "csharp-pragma-disable",
                        "reason": "interop",
                    }
                ],
            }
        )
        self.assertEqual(multi_csharp.stacks, ("python", "typescript", "csharp"))
        self.assertEqual(multi_csharp.guardrail_allow[0].pattern, "csharp-pragma-disable")

        with self.assertRaises(PolicyError) as ctx:
            parse_policy({**_minimal_payload(), "stacks": ["rust"]})
        self.assertIn("rust", str(ctx.exception))

    def test_parses_optional_media_config_and_rejects_invalid_values(self) -> None:
        default_policy = parse_policy(_minimal_payload())
        self.assertEqual(default_policy.media.paths, DEFAULT_MEDIA_PATHS)
        self.assertFalse(default_policy.media.require_video)
        self.assertFalse(default_policy.media.require_audio)

        full_raw = {
            **_minimal_payload(),
            "stacks": ["python", "media"],
            "media": {
                "paths": [r".verify\media\**", r"out\*.mp4"],
                "require_video": True,
                "require_audio": True,
                "min_duration": 1.5,
                "max_duration": 60,
                "min_width": 1280,
                "min_height": 720,
                "allowed_video_codecs": ["h264", "vp9"],
                "allowed_audio_codecs": ["aac"],
            },
        }
        full_policy = parse_policy(full_raw)
        self.assertEqual(
            full_policy.media,
            MediaConfig(
                paths=(".verify/media/**", "out/*.mp4"),
                require_video=True,
                require_audio=True,
                min_duration=1.5,
                max_duration=60.0,
                min_width=1280,
                min_height=720,
                allowed_video_codecs=("h264", "vp9"),
                allowed_audio_codecs=("aac",),
            ),
        )

        bad_cases: list[tuple[object, str]] = [
            ("not-a-dict", "media"),
            ({"unknown_key": 1}, "unknown_key"),
            ({"paths": []}, "media.paths"),
            ({"paths": [""]}, "media.paths"),
            ({"require_video": "yes"}, "media.require_video"),
            ({"require_audio": 1}, "media.require_audio"),
            ({"min_duration": True}, "media.min_duration"),
            ({"min_duration": 0}, "media.min_duration"),
            ({"max_duration": -1.5}, "media.max_duration"),
            ({"min_duration": float("inf")}, "media.min_duration"),
            ({"min_duration": 10, "max_duration": 5}, "media.min_duration"),
            ({"min_width": True}, "media.min_width"),
            ({"min_width": 0}, "media.min_width"),
            ({"min_height": -2}, "media.min_height"),
            ({"allowed_video_codecs": "h264"}, "media.allowed_video_codecs"),
            ({"allowed_audio_codecs": [""]}, "media.allowed_audio_codecs"),
        ]
        for bad_media, expected_field in bad_cases:
            with self.subTest(media=bad_media):
                with self.assertRaises(PolicyError) as ctx:
                    parse_policy({**_minimal_payload(), "media": bad_media})
                self.assertIn(expected_field, str(ctx.exception))

    def test_validates_harnesses_against_registry(self) -> None:
        empty_harnesses = parse_policy({**_minimal_payload(), "harnesses": []})
        self.assertEqual(empty_harnesses.harnesses, ())

        all_known = parse_policy(
            {
                **_minimal_payload(),
                "harnesses": [
                    "generic",
                    "claude",
                    "antigravity",
                    "gemini_cli",
                    "codex",
                    "cursor",
                    "opencode",
                ],
            }
        )
        self.assertEqual(
            all_known.harnesses,
            ("generic", "claude", "antigravity", "gemini_cli", "codex", "cursor", "opencode"),
        )

        with self.assertRaises(PolicyError) as ctx:
            parse_policy({**_minimal_payload(), "harnesses": ["unknown_harness"]})
        self.assertIn("unknown_harness", str(ctx.exception))

    def test_parses_optional_clean_code_config_and_protects_whitelist(self) -> None:
        default_policy = parse_policy(_minimal_payload())
        self.assertEqual(default_policy.clean_code, CleanCodeConfig())
        self.assertFalse(default_policy.clean_code.coverage.enabled)
        self.assertEqual(
            default_policy.clean_code.coverage.min_percent,
            DEFAULT_COVERAGE_MIN_PERCENT,
        )
        self.assertEqual(
            default_policy.clean_code.coverage.source,
            DEFAULT_COVERAGE_SOURCE,
        )
        self.assertFalse(default_policy.clean_code.vulture.enabled)
        self.assertEqual(
            default_policy.clean_code.vulture.paths,
            DEFAULT_VULTURE_PATHS,
        )
        self.assertEqual(
            default_policy.clean_code.vulture.min_confidence,
            DEFAULT_VULTURE_MIN_CONFIDENCE,
        )
        self.assertIsNone(default_policy.clean_code.vulture.whitelist)

        empty_cc = parse_policy({**_minimal_payload(), "clean_code": {}})
        self.assertEqual(empty_cc.clean_code, CleanCodeConfig())

        full_raw = {
            **_minimal_payload(),
            "clean_code": {
                "coverage": {
                    "enabled": True,
                    "min_percent": 85.5,
                    "source": [r"src\pkg", "src/other"],
                },
                "vulture": {
                    "enabled": True,
                    "paths": [r"src\pkg"],
                    "min_confidence": 90,
                    "whitelist": r"tools\vulture_whitelist.py",
                },
            },
        }
        full_policy = parse_policy(full_raw)
        self.assertEqual(
            full_policy.clean_code,
            CleanCodeConfig(
                coverage=CoverageGateConfig(
                    enabled=True,
                    min_percent=85.5,
                    source=("src/pkg", "src/other"),
                ),
                vulture=VultureGateConfig(
                    enabled=True,
                    paths=("src/pkg",),
                    min_confidence=90,
                    whitelist="tools/vulture_whitelist.py",
                ),
            ),
        )
        self.assertIn("tools/vulture_whitelist.py", full_policy.protected_files)

        dedup_raw = {
            **_minimal_payload(),
            "protected_files": ["pyproject.toml", "vulture.whitelist"],
            "clean_code": {"vulture": {"whitelist": "vulture.whitelist"}},
        }
        dedup_policy = parse_policy(dedup_raw)
        self.assertEqual(dedup_policy.protected_files.count("vulture.whitelist"), 1)

    def test_rejects_invalid_clean_code_config(self) -> None:
        bad_cases: list[tuple[object, str]] = [
            ("not-a-dict", "clean_code"),
            ({"unknown": {}}, "unknown"),
            ({"coverage": "bad"}, "clean_code.coverage"),
            ({"coverage": {"extra": 1}}, "extra"),
            ({"coverage": {"enabled": "yes"}}, "clean_code.coverage.enabled"),
            ({"coverage": {"min_percent": True}}, "clean_code.coverage.min_percent"),
            ({"coverage": {"min_percent": 0}}, "clean_code.coverage.min_percent"),
            ({"coverage": {"min_percent": -5}}, "clean_code.coverage.min_percent"),
            ({"coverage": {"min_percent": 100.1}}, "clean_code.coverage.min_percent"),
            ({"coverage": {"min_percent": float("nan")}}, "clean_code.coverage.min_percent"),
            ({"coverage": {"min_percent": float("inf")}}, "clean_code.coverage.min_percent"),
            ({"coverage": {"source": []}}, "clean_code.coverage.source"),
            ({"coverage": {"source": [""]}}, "clean_code.coverage.source"),
            ({"coverage": {"source": ["/abs"]}}, "clean_code.coverage.source"),
            ({"coverage": {"source": [r"C:\src"]}}, "clean_code.coverage.source"),
            ({"coverage": {"source": ["../src"]}}, "clean_code.coverage.source"),
            ({"coverage": {"source": ["./"]}}, "clean_code.coverage.source"),
            ({"vulture": []}, "clean_code.vulture"),
            ({"vulture": {"extra": 1}}, "extra"),
            ({"vulture": {"enabled": 1}}, "clean_code.vulture.enabled"),
            ({"vulture": {"paths": []}}, "clean_code.vulture.paths"),
            ({"vulture": {"paths": ["/etc"]}}, "clean_code.vulture.paths"),
            ({"vulture": {"paths": ["a/../.."]}}, "clean_code.vulture.paths"),
            ({"vulture": {"min_confidence": True}}, "clean_code.vulture.min_confidence"),
            ({"vulture": {"min_confidence": -1}}, "clean_code.vulture.min_confidence"),
            ({"vulture": {"min_confidence": 101}}, "clean_code.vulture.min_confidence"),
            ({"vulture": {"min_confidence": 80.5}}, "clean_code.vulture.min_confidence"),
            ({"vulture": {"whitelist": ""}}, "clean_code.vulture.whitelist"),
            ({"vulture": {"whitelist": "/tmp/wl.py"}}, "clean_code.vulture.whitelist"),
            ({"vulture": {"whitelist": r"D:\wl.py"}}, "clean_code.vulture.whitelist"),
            ({"vulture": {"whitelist": "../wl.py"}}, "clean_code.vulture.whitelist"),
        ]
        for bad_cc, expected_field in bad_cases:
            with self.subTest(clean_code=bad_cc):
                with self.assertRaises(PolicyError) as ctx:
                    parse_policy({**_minimal_payload(), "clean_code": bad_cc})
                self.assertIn(expected_field, str(ctx.exception))

    def test_parses_optional_autonomy_config_and_keeps_backlog_unprotected(self) -> None:
        default_policy = parse_policy(_minimal_payload())
        self.assertEqual(default_policy.autonomy, AutonomyConfig())
        self.assertFalse(default_policy.autonomy.enabled)
        self.assertEqual(default_policy.autonomy.base, DEFAULT_AUTONOMY_BASE)
        self.assertEqual(default_policy.autonomy.branch_prefix, DEFAULT_AUTONOMY_BRANCH_PREFIX)
        self.assertEqual(default_policy.autonomy.backlog, DEFAULT_AUTONOMY_BACKLOG)
        self.assertEqual(default_policy.autonomy.merge, DEFAULT_AUTONOMY_MERGE)
        self.assertEqual(default_policy.autonomy.review_gates, DEFAULT_AUTONOMY_REVIEW_GATES)
        self.assertIsNone(default_policy.autonomy.executor)
        self.assertEqual(default_policy.autonomy.reviewers, ())
        self.assertEqual(default_policy.autonomy.budgets, AutonomyBudgetsConfig())
        self.assertEqual(default_policy.autonomy.notifications, AutonomyNotificationsConfig())
        self.assertEqual(default_policy.autonomy.ci_review, AutonomyCiReviewConfig())
        self.assertEqual(
            default_policy.autonomy.ci_review.max_diff_bytes,
            DEFAULT_CI_REVIEW_MAX_DIFF_BYTES,
        )
        self.assertEqual(
            default_policy.autonomy.ci_review.max_output_tokens,
            DEFAULT_CI_REVIEW_MAX_OUTPUT_TOKENS,
        )
        self.assertEqual(
            default_policy.autonomy.ci_review.timeout_seconds,
            DEFAULT_CI_REVIEW_TIMEOUT_SECONDS,
        )
        self.assertEqual(
            default_policy.autonomy.ci_review.max_reviews_per_pr,
            DEFAULT_CI_REVIEW_MAX_REVIEWS_PER_PR,
        )

        empty_auto = parse_policy({**_minimal_payload(), "autonomy": {}})
        self.assertEqual(empty_auto.autonomy, AutonomyConfig())

        empty_ci_rev = parse_policy({**_minimal_payload(), "autonomy": {"ci_review": {}}})
        self.assertEqual(empty_ci_rev.autonomy.ci_review, AutonomyCiReviewConfig())

        full_raw = {
            **_minimal_payload(),
            "autonomy": {
                "enabled": True,
                "base": "develop",
                "branch_prefix": "bot/tasks/",
                "backlog": r"docs\queue\BACKLOG.md",
                "merge": "auto",
                "review_gates": ["ci", "local"],
                "executor": "anthropic/claude-sonnet-4",
                "reviewers": {
                    "openai/gpt-5": ["codex", "exec", "-"],
                    "google/gemini-2.5-pro": ["gemini", "-p"],
                },
                "budgets": {
                    "max_task_iterations": 8,
                    "max_task_minutes": 30,
                    "max_task_consecutive_failures": 2,
                    "max_run_tasks": 5,
                    "max_run_minutes": 90,
                    "max_run_consecutive_failures": 1,
                    "reviewer_timeout_seconds": 120,
                },
                "notifications": {
                    "pr_comment": False,
                    "issue_on_stuck": True,
                },
                "ci_review": {
                    "reviewers": {
                        "anthropic/claude-sonnet-4-5": {
                            "provider": "anthropic",
                            "model": "claude-sonnet-4-5",
                            "base_url": None,
                        },
                        "openai/gpt-5": {
                            "provider": "openai_compat",
                            "model": "gpt-5",
                            "base_url": "https://proxy.example.com/v1/chat/completions",
                            "api_key_env": "OPENAI_API_KEY",
                        },
                        "google/gemini-2.5-pro": {
                            "provider": "google",
                            "model": "gemini-2.5-pro",
                        },
                    },
                    "max_diff_bytes": 50000,
                    "max_output_tokens": 1024,
                    "timeout_seconds": 60,
                    "max_reviews_per_pr": 3,
                },
            },
        }
        full_policy = parse_policy(full_raw)
        self.assertEqual(
            full_policy.autonomy,
            AutonomyConfig(
                enabled=True,
                base="develop",
                branch_prefix="bot/tasks/",
                backlog="docs/queue/BACKLOG.md",
                merge="auto",
                review_gates=("ci", "local"),
                executor="anthropic/claude-sonnet-4",
                reviewers=(
                    ReviewerCommandConfig("openai/gpt-5", ("codex", "exec", "-")),
                    ReviewerCommandConfig("google/gemini-2.5-pro", ("gemini", "-p")),
                ),
                budgets=AutonomyBudgetsConfig(
                    max_task_iterations=8,
                    max_task_minutes=30,
                    max_task_consecutive_failures=2,
                    max_run_tasks=5,
                    max_run_minutes=90,
                    max_run_consecutive_failures=1,
                    reviewer_timeout_seconds=120,
                ),
                notifications=AutonomyNotificationsConfig(
                    pr_comment=False,
                    issue_on_stuck=True,
                ),
                ci_review=AutonomyCiReviewConfig(
                    reviewers=(
                        CiReviewerSpec(
                            id="anthropic/claude-sonnet-4-5",
                            provider="anthropic",
                            model="claude-sonnet-4-5",
                            base_url=None,
                            api_key_env=DEFAULT_CI_REVIEW_API_KEY_ENV,
                        ),
                        CiReviewerSpec(
                            id="openai/gpt-5",
                            provider="openai_compat",
                            model="gpt-5",
                            base_url="https://proxy.example.com/v1/chat/completions",
                            api_key_env="OPENAI_API_KEY",
                        ),
                        CiReviewerSpec(
                            id="google/gemini-2.5-pro",
                            provider="google",
                            model="gemini-2.5-pro",
                            base_url=None,
                            api_key_env=DEFAULT_CI_REVIEW_API_KEY_ENV,
                        ),
                    ),
                    max_diff_bytes=50000,
                    max_output_tokens=1024,
                    timeout_seconds=60,
                    max_reviews_per_pr=3,
                ),
            ),
        )
        self.assertNotIn("docs/queue/BACKLOG.md", full_policy.protected_files)
        self.assertNotIn("docs/BACKLOG.md", default_policy.protected_files)
        self.assertTrue(satisfies(__version__, ">=0.1.6,<0.2"))
        self.assertTrue(satisfies(__version__, ">=0.1.5,<0.2"))
        self.assertFalse(satisfies("0.1.5", ">=0.1.6,<0.2"))

    def test_rejects_invalid_autonomy_config(self) -> None:
        bad_cases: list[tuple[object, str]] = [
            ("not-a-dict", "autonomy"),
            ({"unknown_key": 1}, "unknown_key"),
            ({"enabled": "yes"}, "autonomy.enabled"),
            ({"enabled": 1}, "autonomy.enabled"),
            ({"base": ""}, "autonomy.base"),
            ({"base": "main branch"}, "autonomy.base"),
            ({"base": "feat..main"}, "autonomy.base"),
            ({"base": "/main"}, "autonomy.base"),
            ({"base": "main/"}, "autonomy.base"),
            ({"base": "-main"}, "autonomy.base"),
            ({"base": "main.lock"}, "autonomy.base"),
            ({"base": "a^b"}, "autonomy.base"),
            ({"branch_prefix": "ai"}, "autonomy.branch_prefix"),
            ({"branch_prefix": "/ai/"}, "autonomy.branch_prefix"),
            ({"branch_prefix": "main/"}, "autonomy.branch_prefix"),
            ({"base": "ai/feat", "branch_prefix": "ai/"}, "autonomy.branch_prefix"),
            ({"branch_prefix": "ai /"}, "autonomy.branch_prefix"),
            ({"backlog": ""}, "autonomy.backlog"),
            ({"backlog": "/docs/BACKLOG.md"}, "autonomy.backlog"),
            ({"backlog": r"C:\BACKLOG.md"}, "autonomy.backlog"),
            ({"backlog": "../BACKLOG.md"}, "autonomy.backlog"),
            ({"merge": "fast"}, "autonomy.merge"),
            ({"merge": True}, "autonomy.merge"),
            ({"review_gates": []}, "autonomy.review_gates"),
            ({"review_gates": "local"}, "autonomy.review_gates"),
            ({"review_gates": ["remote"]}, "autonomy.review_gates"),
            ({"review_gates": ["local", "local"]}, "autonomy.review_gates"),
            ({"executor": "claude"}, "autonomy.executor"),
            ({"executor": "a/b/c"}, "autonomy.executor"),
            ({"executor": "/claude"}, "autonomy.executor"),
            ({"executor": "anthropic/"}, "autonomy.executor"),
            ({"executor": "anthropic/claude 4"}, "autonomy.executor"),
            ({"reviewers": []}, "autonomy.reviewers"),
            ({"reviewers": {"bad": ["cmd"]}}, "autonomy.reviewers['bad']"),
            ({"reviewers": {"openai/gpt-5": []}}, "autonomy.reviewers.openai/gpt-5"),
            ({"reviewers": {"openai/gpt-5": "cmd"}}, "autonomy.reviewers.openai/gpt-5"),
            ({"reviewers": {"openai/gpt-5": [""]}}, "autonomy.reviewers.openai/gpt-5"),
            ({"budgets": []}, "autonomy.budgets"),
            ({"budgets": {"extra": 1}}, "extra"),
            ({"budgets": {"max_task_iterations": True}}, "autonomy.budgets.max_task_iterations"),
            ({"budgets": {"max_task_minutes": 0}}, "autonomy.budgets.max_task_minutes"),
            ({"budgets": {"max_run_tasks": -1}}, "autonomy.budgets.max_run_tasks"),
            ({"budgets": {"reviewer_timeout_seconds": 1.5}}, "autonomy.budgets.reviewer_timeout_seconds"),
            ({"notifications": []}, "autonomy.notifications"),
            ({"notifications": {"extra": True}}, "extra"),
            ({"notifications": {"pr_comment": "yes"}}, "autonomy.notifications.pr_comment"),
            ({"notifications": {"issue_on_stuck": 0}}, "autonomy.notifications.issue_on_stuck"),
            ({"ci_review": []}, "autonomy.ci_review"),
            ({"ci_review": {"extra": 1}}, "extra"),
            ({"ci_review": {"reviewers": []}}, "autonomy.ci_review.reviewers"),
            (
                {"ci_review": {"reviewers": {"bad": {"provider": "anthropic", "model": "x"}}}},
                "autonomy.ci_review.reviewers['bad']",
            ),
            (
                {"ci_review": {"reviewers": {"openai/gpt-5": []}}},
                "autonomy.ci_review.reviewers.openai/gpt-5",
            ),
            (
                {
                    "ci_review": {
                        "reviewers": {
                            "openai/gpt-5": {
                                "provider": "openai_compat",
                                "model": "gpt-5",
                                "extra": 1,
                            }
                        }
                    }
                },
                "extra",
            ),
            (
                {
                    "ci_review": {
                        "reviewers": {"openai/gpt-5": {"provider": "unknown", "model": "gpt-5"}}
                    }
                },
                "autonomy.ci_review.reviewers.openai/gpt-5.provider",
            ),
            (
                {
                    "ci_review": {
                        "reviewers": {"openai/gpt-5": {"provider": "openai_compat", "model": ""}}
                    }
                },
                "autonomy.ci_review.reviewers.openai/gpt-5.model",
            ),
            (
                {
                    "ci_review": {
                        "reviewers": {
                            "openai/gpt-5": {"provider": "openai_compat", "model": "gpt 5"}
                        }
                    }
                },
                "autonomy.ci_review.reviewers.openai/gpt-5.model",
            ),
            (
                {
                    "ci_review": {
                        "reviewers": {
                            "openai/gpt-5": {
                                "provider": "openai_compat",
                                "model": "gpt-5",
                                "base_url": "http://api.openai.com",
                            }
                        }
                    }
                },
                "autonomy.ci_review.reviewers.openai/gpt-5.base_url",
            ),
            (
                {
                    "ci_review": {
                        "reviewers": {
                            "openai/gpt-5": {
                                "provider": "openai_compat",
                                "model": "gpt-5",
                                "base_url": "https://",
                            }
                        }
                    }
                },
                "autonomy.ci_review.reviewers.openai/gpt-5.base_url",
            ),
            (
                {
                    "ci_review": {
                        "reviewers": {
                            "openai/gpt-5": {
                                "provider": "openai_compat",
                                "model": "gpt-5",
                                "base_url": "https://api.example.com /v1",
                            }
                        }
                    }
                },
                "autonomy.ci_review.reviewers.openai/gpt-5.base_url",
            ),
            (
                {
                    "ci_review": {
                        "reviewers": {
                            "openai/gpt-5": {
                                "provider": "openai_compat",
                                "model": "gpt-5",
                                "api_key_env": "bad_env",
                            }
                        }
                    }
                },
                "autonomy.ci_review.reviewers.openai/gpt-5.api_key_env",
            ),
            (
                {
                    "ci_review": {
                        "reviewers": {
                            "openai/gpt-5": {
                                "provider": "openai_compat",
                                "model": "gpt-5",
                                "api_key_env": None,
                            }
                        }
                    }
                },
                "autonomy.ci_review.reviewers.openai/gpt-5.api_key_env",
            ),
            ({"ci_review": {"max_diff_bytes": True}}, "autonomy.ci_review.max_diff_bytes"),
            ({"ci_review": {"max_diff_bytes": 0}}, "autonomy.ci_review.max_diff_bytes"),
            ({"ci_review": {"max_output_tokens": -1}}, "autonomy.ci_review.max_output_tokens"),
            ({"ci_review": {"timeout_seconds": 1.5}}, "autonomy.ci_review.timeout_seconds"),
            ({"ci_review": {"max_reviews_per_pr": 0}}, "autonomy.ci_review.max_reviews_per_pr"),
        ]
        for bad_auto, expected_field in bad_cases:
            with self.subTest(autonomy=bad_auto):
                with self.assertRaises(PolicyError) as ctx:
                    parse_policy({**_minimal_payload(), "autonomy": bad_auto})
                self.assertIn(expected_field, str(ctx.exception))


class LoadPolicyTests(unittest.TestCase):
    def test_loads_from_repo_dir_and_explicit_file(self) -> None:
        import json

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            policy_path = root / POLICY_FILENAME
            policy_path.write_text(json.dumps(_minimal_payload()), encoding="utf-8")

            from_dir = load_policy(root)
            from_file = load_policy(policy_path)
            self.assertEqual(from_dir, from_file)

    def test_loads_read_only_policy_file(self) -> None:
        import json

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            policy_path = root / POLICY_FILENAME
            policy_path.write_text(json.dumps(_minimal_payload()), encoding="utf-8")
            os.chmod(policy_path, stat.S_IREAD)
            try:
                policy = load_policy(root)
                self.assertEqual(policy.schema_version, 1)
            finally:
                os.chmod(policy_path, stat.S_IREAD | stat.S_IWRITE)

    def test_missing_file_raises_policy_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(PolicyError):
                load_policy(Path(tmp))

    def test_invalid_json_reports_line_and_column(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            policy_path = root / POLICY_FILENAME
            policy_path.write_text('{\n  "schema_version": 1,\n  bad\n}', encoding="utf-8")

            with self.assertRaises(PolicyError) as ctx:
                load_policy(root)
            message = str(ctx.exception)
            self.assertIn("line 3", message)
            self.assertIn("column 3", message)


if __name__ == "__main__":
    unittest.main()
