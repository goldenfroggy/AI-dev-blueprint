"""Unit tests for ai_guard.core.ci_review."""

from __future__ import annotations

import email.message
import io
import json
import subprocess
import tempfile
import unittest
import urllib.error
import urllib.request
from collections.abc import Sequence
from pathlib import Path

from ai_guard.core.ci_review import (
    CI_REVIEW_COMMENT_MARKER,
    RemoteProbeError,
    _build_provider_request,
    auto_ci_review,
    check_github_base_protection,
    check_remote_autonomy_pause,
    parse_commit_trailers,
    parse_github_repo_slug,
    verify_autonomous_pr,
)
from ai_guard.core.fingerprint import compute_range_fingerprint
from ai_guard.core.guardrails import has_blocking_findings
from ai_guard.core.policy import Policy, parse_policy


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


def _init_repo(root: Path, *, remote_url: str = "https://github.com/OWNER/REPO.git") -> None:
    _run_git(root, "init")
    _run_git(root, "config", "user.name", "Test User")
    _run_git(root, "config", "user.email", "test@example.com")
    _run_git(root, "config", "commit.gpgsign", "false")
    _run_git(root, "remote", "add", "origin", remote_url)


def _make_policy(
    *,
    enabled: bool = True,
    review_gates: list[str] | None = None,
    ci_review: dict[str, object] | None = None,
    harnesses: list[str] | None = None,
    protected_files: list[str] | None = None,
) -> Policy:
    autonomy: dict[str, object] = {
        "enabled": enabled,
        "base": "main",
        "branch_prefix": "ai/",
        "review_gates": ["ci"] if review_gates is None else review_gates,
        "executor": "anthropic/claude-sonnet-4",
    }
    if ci_review is not None:
        autonomy["ci_review"] = ci_review
    return parse_policy(
        {
            "schema_version": 1,
            "engine": ">=0.1.6,<0.2",
            "engine_source": "git+https://github.com/OWNER/ai-dev-blueprint",
            "stacks": ["python"],
            "harnesses": [] if harnesses is None else harnesses,
            "protected_files": (
                [".blueprint.json", "pyproject.toml", ".github/workflows/*"]
                if protected_files is None
                else protected_files
            ),
            "autonomy": autonomy,
        }
    )


def _setup_autonomous_branch(
    root: Path,
    *,
    touch: list[str] | None = None,
    spec_status: str = "APPROVED",
    executor: str = "anthropic/claude-sonnet-4",
    reviewer: str = "ci-pending",
    extra_files: dict[str, str] | None = None,
    override_fingerprint: str | None = None,
    omit_trailer: str | None = None,
) -> str:
    _init_repo(root)
    (root / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
    (root / ".blueprint.json").write_text("{}\n", encoding="utf-8")
    (root / "docs" / "specs").mkdir(parents=True)
    touch_lines = "\n".join(f"  - {item}" for item in (touch or ["+src/feat.py"]))
    (root / "docs" / "specs" / "feat.md").write_text(
        f"---\nstatus: {spec_status}\ntier: 2\ntouch:\n{touch_lines}\n---\n# Spec: Feat\n",
        encoding="utf-8",
    )
    (root / "src").mkdir(exist_ok=True)
    (root / "src" / "existing.py").write_text("base = 1\n", encoding="utf-8")
    _run_git(root, "add", "-A")
    _run_git(root, "commit", "-m", "initial")
    _run_git(root, "branch", "-M", "main")

    _run_git(root, "checkout", "-b", "ai/t1")
    files_to_write = extra_files if extra_files is not None else {"src/feat.py": "x = 1\n"}
    for rel, content in files_to_write.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _run_git(root, "add", "-A")
    _run_git(root, "commit", "-m", "temp")

    fp = compute_range_fingerprint(root, "main", "HEAD").fingerprint
    actual_fp = override_fingerprint if override_fingerprint is not None else fp
    trailers = [
        ("AI-Task", "t1"),
        ("AI-Spec", "docs/specs/feat.md"),
        ("AI-Executor", executor),
        ("AI-Reviewer", reviewer),
        ("AI-Fingerprint", actual_fp),
    ]
    lines = [
        "auto(t1): Feat",
        "",
        *[f"{k}: {v}" for k, v in trailers if k != omit_trailer],
    ]
    _run_git(root, "commit", "--amend", "-m", "\n".join(lines))
    return fp


class _FakeHttpResponse:
    def __init__(self, payload: dict[str, object]) -> None:
        self._data = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._data

    def __enter__(self) -> _FakeHttpResponse:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None


class VerifyAutonomousPrTests(unittest.TestCase):
    def test_parse_commit_trailers_skips_subject_and_handles_colons(self) -> None:
        msg = (
            "AI-Task: subject-spoof\n\n"
            "AI-Task: 20261209-t1\n"
            "AI-Spec: docs/specs/feat.md\n"
            "AI-Executor: anthropic/claude-sonnet-4\n"
            "AI-Reviewer: openai/gpt-5\n"
            "AI-Fingerprint: abc:123\n"
        )
        parsed = parse_commit_trailers(msg)
        self.assertEqual(parsed["AI-Task"], "20261209-t1")
        self.assertEqual(parsed["AI-Fingerprint"], "abc:123")

    def test_verify_autonomous_pr_happy_path_and_bypass_cases(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            _setup_autonomous_branch(root, reviewer="ci-pending")

            ci_only_policy = _make_policy(enabled=True, review_gates=["ci"])
            self.assertEqual(
                verify_autonomous_pr(root, ci_only_policy, base="main", head_ref="ai/t1"),
                (),
            )
            # Disabled autonomy and human PRs skip checks.
            self.assertEqual(
                verify_autonomous_pr(root, _make_policy(enabled=False), base="main", head_ref="ai/t1"),
                (),
            )
            self.assertEqual(
                verify_autonomous_pr(root, ci_only_policy, base="main", head_ref="feat/human"),
                (),
            )
            # Local gate enabled rejects ci-pending.
            both_policy = _make_policy(enabled=True, review_gates=["local", "ci"])
            local_findings = verify_autonomous_pr(root, both_policy, base="main", head_ref="ai/t1")
            self.assertTrue(has_blocking_findings(local_findings))
            self.assertTrue(any(f.rule == "auto-vendor" and f.hint for f in local_findings))

        # Cross-vendor local reviewer passes both gates.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            _setup_autonomous_branch(root, reviewer="openai/gpt-5")
            both_policy = _make_policy(enabled=True, review_gates=["local", "ci"])
            self.assertEqual(
                verify_autonomous_pr(root, both_policy, base="main", head_ref="ai/t1"),
                (),
            )

    def test_verify_autonomous_pr_blocks_tampering_scope_spec_and_protected(self) -> None:
        policy = _make_policy(
            enabled=True,
            review_gates=["ci"],
            harnesses=["claude"],
        )

        # Missing trailer
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            _setup_autonomous_branch(root, omit_trailer="AI-Task")
            findings = verify_autonomous_pr(root, policy, base="main", head_ref="ai/t1")
            self.assertTrue(any(f.rule == "auto-trailer" and f.hint for f in findings))

        # Same vendor reviewer
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            _setup_autonomous_branch(root, reviewer="anthropic/claude-opus-4")
            findings = verify_autonomous_pr(root, policy, base="main", head_ref="ai/t1")
            self.assertTrue(any(f.rule == "auto-vendor" and f.hint for f in findings))

        # Tampered fingerprint
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            _setup_autonomous_branch(root, override_fingerprint="0" * 64)
            findings = verify_autonomous_pr(root, policy, base="main", head_ref="ai/t1")
            self.assertTrue(any(f.rule == "auto-fingerprint" and f.hint for f in findings))

        # DRAFT spec + modified spec
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            _setup_autonomous_branch(
                root,
                spec_status="DRAFT",
                touch=["+src/feat.py", "docs/specs/feat.md"],
                extra_files={
                    "src/feat.py": "x = 1\n",
                    "docs/specs/feat.md": "---\nstatus: APPROVED\ntier: 2\ntouch:\n  - +src/feat.py\n---\n# Hacked\n",
                },
            )
            findings = verify_autonomous_pr(root, policy, base="main", head_ref="ai/t1")
            self.assertTrue(any(f.rule == "auto-spec" and f.hint for f in findings))

        # Out-of-scope file + create without '+' + protected file + adapter file
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            _setup_autonomous_branch(
                root,
                touch=["src/new_no_plus.py"],
                extra_files={
                    "src/new_no_plus.py": "a = 1\n",
                    "src/other.py": "b = 2\n",
                    "pyproject.toml": "tamper = true\n",
                    ".claude/settings.json": "{}\n",
                },
            )
            findings = verify_autonomous_pr(root, policy, base="main", head_ref="ai/t1")
            rules = {f.rule for f in findings}
            self.assertIn("auto-scope", rules)
            self.assertIn("auto-protected", rules)
            self.assertTrue(all(not f.notice and f.hint for f in findings))

    def test_verify_autonomous_pr_resolves_github_merge_ref_head_parent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            _setup_autonomous_branch(root, reviewer="ci-pending")
            _run_git(root, "checkout", "--detach", "main")
            _run_git(root, "merge", "--no-ff", "ai/t1", "-m", "Merge ai/t1 into main")

            policy = _make_policy(enabled=True, review_gates=["ci"])
            self.assertEqual(
                verify_autonomous_pr(
                    root,
                    policy,
                    base="main",
                    head_ref="ai/t1",
                    env={"GITHUB_REF": "refs/pull/1/merge"},
                ),
                (),
            )
            findings = verify_autonomous_pr(
                root,
                policy,
                base="main",
                head_ref="ai/t1",
                env={},
            )
            self.assertTrue(any(f.rule == "auto-trailer" and f.hint for f in findings))


class AutoCiReviewTests(unittest.TestCase):
    def test_passthrough_when_disabled_no_ci_gate_or_human_pr(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            _init_repo(root)
            calls: list[str] = []

            def _bomb_http(*_a: object, **_k: object) -> object:
                calls.append("http")
                raise AssertionError("HTTP must not be called")

            for pol, head in (
                (_make_policy(enabled=False), "ai/t1"),
                (_make_policy(enabled=True, review_gates=["local"]), "ai/t1"),
                (_make_policy(enabled=True, review_gates=["ci"]), "feat/human"),
            ):
                res = auto_ci_review(
                    root,
                    pol,
                    base="main",
                    head_ref=head,
                    http_opener=_bomb_http,
                )
                self.assertTrue(res.passed)
                self.assertTrue(res.skipped)
            self.assertEqual(calls, [])

    def test_preflight_rate_limit_diff_cap_and_missing_key_spend_zero_http_calls(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            _setup_autonomous_branch(root, override_fingerprint="bad-fp")
            http_calls: list[urllib.request.Request] = []

            def _capture_http(req: urllib.request.Request, **_k: object) -> _FakeHttpResponse:
                http_calls.append(req)
                return _FakeHttpResponse({})

            policy = _make_policy(
                ci_review={
                    "reviewers": {
                        "openai/gpt-5": {
                            "provider": "openai_compat",
                            "model": "gpt-5",
                        }
                    },
                    "max_reviews_per_pr": 2,
                    "max_diff_bytes": 5000,
                }
            )
            pre_fail = auto_ci_review(
                root,
                policy,
                base="main",
                head_ref="ai/t1",
                http_opener=_capture_http,
                env={"AI_REVIEW_API_KEY": "secret-xyz"},
            )
            self.assertFalse(pre_fail.passed)
            self.assertIn("auto-fingerprint", pre_fail.message)
            self.assertEqual(http_calls, [])

        # PR rate limit hit
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            _setup_autonomous_branch(root)
            comments_json = json.dumps(
                [
                    {"body": f"{CI_REVIEW_COMMENT_MARKER}\n1"},
                    {"body": f"{CI_REVIEW_COMMENT_MARKER}\n2"},
                ]
            )
            res = auto_ci_review(
                root,
                policy,
                base="main",
                head_ref="ai/t1",
                pr_number="12",
                http_opener=lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("no http")),
                gh_runner=lambda _args, _cwd: (0, comments_json, ""),
                env={"AI_REVIEW_API_KEY": "secret-xyz"},
            )
            self.assertFalse(res.passed)
            self.assertIn("CI review cap (2/2)", res.message)
            self.assertIn("fix:", res.message)

        # Oversized diff cap
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            _setup_autonomous_branch(root, extra_files={"src/feat.py": "x = 'a'\n" * 50})
            small_cap = _make_policy(
                ci_review={
                    "reviewers": {
                        "openai/gpt-5": {"provider": "openai_compat", "model": "gpt-5"}
                    },
                    "max_diff_bytes": 20,
                }
            )
            res = auto_ci_review(
                root,
                small_cap,
                base="main",
                head_ref="ai/t1",
                http_opener=lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("no http")),
                env={"AI_REVIEW_API_KEY": "secret-xyz"},
            )
            self.assertFalse(res.passed)
            self.assertIn("max_diff_bytes", res.message)
            self.assertIn("fix:", res.message)

        # Missing key / same-vendor reviewer never leaks env or calls HTTP
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            _setup_autonomous_branch(root)
            same_vendor = _make_policy(
                ci_review={
                    "reviewers": {
                        "anthropic/claude-opus-4": {
                            "provider": "anthropic",
                            "model": "claude-opus-4",
                        }
                    }
                }
            )
            sv_res = auto_ci_review(
                root,
                same_vendor,
                base="main",
                head_ref="ai/t1",
                http_opener=lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("no http")),
                env={"AI_REVIEW_API_KEY": "secret-xyz"},
            )
            self.assertFalse(sv_res.passed)
            self.assertIn("cross-vendor", sv_res.message)

            no_key = auto_ci_review(
                root,
                policy,
                base="main",
                head_ref="ai/t1",
                http_opener=lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("no http")),
                env={},
            )
            self.assertFalse(no_key.passed)
            self.assertIn("AI_REVIEW_API_KEY", no_key.message)
            self.assertNotIn("secret-xyz", no_key.message)

    def test_providers_openai_anthropic_google_verdicts_comment_and_retries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            fp = _setup_autonomous_branch(root, executor="meta/llama-4")

            cases = [
                (
                    "openai_compat",
                    "openai/gpt-5",
                    "OPENAI_KEY",
                    lambda text: {"choices": [{"message": {"content": text}}]},
                    "https://api.openai.com/v1/chat/completions",
                    "Authorization",
                ),
                (
                    "anthropic",
                    "anthropic/claude-sonnet-4-5",
                    "ANTHROPIC_KEY",
                    lambda text: {"content": [{"type": "text", "text": text}]},
                    "https://api.anthropic.com/v1/messages",
                    "X-api-key",
                ),
                (
                    "google",
                    "google/gemini-2.5-pro",
                    "GOOGLE_KEY",
                    lambda text: {"candidates": [{"content": {"parts": [{"text": text}]}}]},
                    "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-pro:generateContent",
                    "X-goog-api-key",
                ),
            ]

            for provider, rev_id, env_name, build_resp, expected_url, expected_header in cases:
                with self.subTest(provider=provider):
                    seen_reqs: list[urllib.request.Request] = []
                    gh_calls: list[list[str]] = []

                    def _ok_http(
                        req: urllib.request.Request,
                        _build: object = build_resp,
                        _rev: str = rev_id,
                        _reqs: list[urllib.request.Request] = seen_reqs,
                        **_kwargs: object,
                    ) -> _FakeHttpResponse:
                        _reqs.append(req)
                        verdict_md = (
                            f"---\nverdict: pass\nreviewer: {_rev}\ndiff_sha256: {fp}\n---\n"
                            "## Findings\nAll good.\n"
                        )
                        return _FakeHttpResponse(_build(verdict_md))  # type: ignore[operator]

                    def _fake_gh(
                        args: Sequence[str],
                        _cwd: Path,
                        _calls: list[list[str]] = gh_calls,
                    ) -> tuple[int, str, str]:
                        argv = list(args)
                        _calls.append(argv)
                        if argv[:1] == ["api"]:
                            return 0, "[]", ""
                        if argv[:2] == ["pr", "comment"]:
                            return 1, "", "comment failed"
                        return 0, "", ""

                    pol = _make_policy(
                        ci_review={
                            "reviewers": {
                                rev_id: {
                                    "provider": provider,
                                    "model": rev_id.split("/", 1)[1],
                                    "api_key_env": env_name,
                                }
                            }
                        }
                    )
                    res = auto_ci_review(
                        root,
                        pol,
                        base="main",
                        head_ref="ai/t1",
                        pr_number="9",
                        comment=True,
                        http_opener=_ok_http,
                        gh_runner=_fake_gh,
                        env={env_name: "top-secret-token"},
                    )
                    self.assertTrue(res.passed, res.message)
                    self.assertEqual(res.reviewer, rev_id)
                    self.assertTrue(any("warning:" in w and "fix:" in w for w in res.warnings))
                    self.assertEqual(len(seen_reqs), 1)
                    self.assertEqual(seen_reqs[0].full_url, expected_url)
                    self.assertNotIn("top-secret-token", seen_reqs[0].full_url)
                    self.assertIn(expected_header, seen_reqs[0].headers)
                    self.assertTrue(any(c[:3] == ["pr", "comment", "9"] for c in gh_calls))

            # Retry once on 429 then succeed; fail verdict; 401 fails immediately without leaking key
            sleep_calls: list[float] = []
            attempts = [0]

            def _retry_429_then_fail_verdict(
                req: urllib.request.Request,
                **_k: object,
            ) -> _FakeHttpResponse:
                attempts[0] += 1
                if attempts[0] == 1:
                    hdrs = email.message.Message()
                    hdrs["Retry-After"] = "12"
                    raise urllib.error.HTTPError(req.full_url, 429, "rate limit", hdrs, io.BytesIO(b""))
                return _FakeHttpResponse(
                    {
                        "choices": [
                            {
                                "message": {
                                    "content": (
                                        f"---\nverdict: fail\nreviewer: openai/gpt-5\ndiff_sha256: {fp}\n---\n"
                                        "## Findings\n- Bug found.\n"
                                    )
                                }
                            }
                        ]
                    }
                )

            retry_pol = _make_policy(
                ci_review={
                    "reviewers": {"openai/gpt-5": {"provider": "openai_compat", "model": "gpt-5"}}
                }
            )
            fail_res = auto_ci_review(
                root,
                retry_pol,
                base="main",
                head_ref="ai/t1",
                http_opener=_retry_429_then_fail_verdict,
                sleep_fn=sleep_calls.append,
                env={"AI_REVIEW_API_KEY": "super-secret-value"},
            )
            self.assertFalse(fail_res.passed)
            self.assertEqual(attempts[0], 2)
            self.assertEqual(sleep_calls, [5.0])
            self.assertIn("verdict: fail", fail_res.message)
            self.assertIn("Bug found", fail_res.message)
            self.assertIn("fix:", fail_res.message)

            def _http_401(req: urllib.request.Request, **_k: object) -> object:
                raise urllib.error.HTTPError(
                    req.full_url,
                    401,
                    "invalid key super-secret-value",
                    email.message.Message(),
                    io.BytesIO(b""),
                )

            unauth_res = auto_ci_review(
                root,
                retry_pol,
                base="main",
                head_ref="ai/t1",
                http_opener=_http_401,
                env={"AI_REVIEW_API_KEY": "super-secret-value"},
            )
            self.assertFalse(unauth_res.passed)
            self.assertIn("HTTP 401", unauth_res.message)
            self.assertNotIn("super-secret-value", unauth_res.message)
            self.assertIn("[REDACTED]", unauth_res.message)

    def test_auto_ci_review_resolves_github_merge_ref_and_sets_user_agent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            fp = _setup_autonomous_branch(root, reviewer="ci-pending")
            _run_git(root, "checkout", "--detach", "main")
            _run_git(root, "merge", "--no-ff", "ai/t1", "-m", "Merge ai/t1 into main")

            seen_reqs: list[urllib.request.Request] = []

            def _ok_http(req: urllib.request.Request, **_k: object) -> _FakeHttpResponse:
                seen_reqs.append(req)
                return _FakeHttpResponse(
                    {
                        "choices": [
                            {
                                "message": {
                                    "content": (
                                        f"---\nverdict: pass\nreviewer: openai/gpt-5\ndiff_sha256: {fp}\n---\n"
                                        "## Findings\nAll good.\n"
                                    )
                                }
                            }
                        ]
                    }
                )

            policy = _make_policy(
                ci_review={
                    "reviewers": {
                        "openai/gpt-5": {
                            "provider": "openai_compat",
                            "model": "gpt-5",
                        },
                        "anthropic/claude-sonnet-4": {
                            "provider": "anthropic",
                            "model": "claude-sonnet-4",
                        },
                        "google/gemini-2.5-flash": {
                            "provider": "google",
                            "model": "gemini-2.5-flash",
                        },
                    }
                }
            )
            res = auto_ci_review(
                root,
                policy,
                base="main",
                head_ref="ai/t1",
                http_opener=_ok_http,
                env={
                    "GITHUB_REF": "refs/pull/1/merge",
                    "AI_REVIEW_API_KEY": "sk-test",
                },
            )
            self.assertTrue(res.passed, res.message)
            self.assertEqual(len(seen_reqs), 1)
            self.assertEqual(seen_reqs[0].get_header("User-agent"), "ai-guard-ci-review/1.0")
            for spec in policy.autonomy.ci_review.reviewers:
                req, _url = _build_provider_request(
                    spec, "sk-test", "prompt", max_output_tokens=100
                )
                self.assertEqual(req.get_header("User-agent"), "ai-guard-ci-review/1.0")


class GitHubRemoteProbeTests(unittest.TestCase):
    def test_parse_github_repo_slug(self) -> None:
        self.assertEqual(
            parse_github_repo_slug("https://github.com/Owner/Repo.git"),
            ("Owner", "Repo"),
        )
        self.assertEqual(
            parse_github_repo_slug("https://token@github.com/Owner/Repo"),
            ("Owner", "Repo"),
        )
        self.assertEqual(
            parse_github_repo_slug("git@github.com:Owner/Repo.git"),
            ("Owner", "Repo"),
        )
        self.assertEqual(
            parse_github_repo_slug("ssh://git@github.com/Owner/Repo.git"),
            ("Owner", "Repo"),
        )
        self.assertIsNone(parse_github_repo_slug("https://gitlab.com/Owner/Repo.git"))
        self.assertIsNone(parse_github_repo_slug(""))

    def test_check_github_base_protection_rulesets_classic_and_failures(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            _init_repo(root)
            policy = _make_policy(review_gates=["local", "ci"])

            # Healthy ruleset
            healthy_rules = json.dumps(
                [
                    {"type": "pull_request"},
                    {"type": "non_fast_forward"},
                    {
                        "type": "required_status_checks",
                        "parameters": {
                            "required_status_checks": [
                                {"context": "ai-guard"},
                                {"context": "ai-guard/review"},
                            ]
                        },
                    },
                ]
            )
            ok, detail, fix = check_github_base_protection(
                root,
                policy,
                gh_runner=lambda args, _c: (
                    (0, "ok", "") if args[:2] == ["auth", "status"] else (0, healthy_rules, "")
                ),
            )
            self.assertTrue(ok, detail)
            self.assertIsNone(fix)

            # Missing ai-guard/review in ruleset
            partial_rules = json.dumps(
                [
                    {"type": "pull_request"},
                    {"type": "non_fast_forward"},
                    {
                        "type": "required_status_checks",
                        "parameters": {"required_status_checks": [{"context": "ai-guard"}]},
                    },
                ]
            )
            ok_p, detail_p, fix_p = check_github_base_protection(
                root,
                policy,
                gh_runner=lambda args, _c: (
                    (0, "ok", "") if args[:2] == ["auth", "status"] else (0, partial_rules, "")
                ),
            )
            self.assertFalse(ok_p)
            self.assertIn("ai-guard/review", detail_p)
            self.assertIsNotNone(fix_p)

            # Ruleset empty -> classic fallback pass
            classic = json.dumps(
                {
                    "required_pull_request_reviews": {"required_approving_review_count": 0},
                    "allow_force_pushes": {"enabled": False},
                    "required_status_checks": {"contexts": ["ai-guard", "ai-guard/review"]},
                }
            )

            def _classic_runner(args: Sequence[str], _c: Path) -> tuple[int, str, str]:
                if args[:2] == ["auth", "status"]:
                    return 0, "ok", ""
                if "rules/branches" in args[1]:
                    return 0, "[]", ""
                return 0, classic, ""

            ok_c, _d_c, fix_c = check_github_base_protection(root, policy, gh_runner=_classic_runner)
            self.assertTrue(ok_c)
            self.assertIsNone(fix_c)

            # Unauthenticated gh fails closed
            ok_auth, detail_auth, fix_auth = check_github_base_protection(
                root,
                policy,
                gh_runner=lambda _a, _c: (1, "", "not logged in"),
            )
            self.assertFalse(ok_auth)
            self.assertIn("auth", detail_auth)
            self.assertIn("gh auth login", fix_auth or "")

            # 404 on both endpoints fails closed
            ok_404, _d_404, fix_404 = check_github_base_protection(
                root,
                policy,
                gh_runner=lambda args, _c: (
                    (0, "ok", "") if args[:2] == ["auth", "status"] else (1, "", "HTTP 404")
                ),
            )
            self.assertFalse(ok_404)
            self.assertIn("Ruleset", fix_404 or "")

    def test_check_remote_autonomy_pause(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            paused, url, title = check_remote_autonomy_pause(
                root, gh_runner=lambda _a, _c: (0, "[]", "")
            )
            self.assertFalse(paused)
            self.assertIsNone(url)
            self.assertIsNone(title)

            paused2, url2, title2 = check_remote_autonomy_pause(
                root,
                gh_runner=lambda _a, _c: (
                    0,
                    json.dumps(
                        [
                            {
                                "number": 7,
                                "url": "https://github.com/OWNER/REPO/issues/7",
                                "title": "Autonomy paused",
                            }
                        ]
                    ),
                    "",
                ),
            )
            self.assertTrue(paused2)
            self.assertEqual(url2, "https://github.com/OWNER/REPO/issues/7")
            self.assertEqual(title2, "Autonomy paused")

            with self.assertRaises(RemoteProbeError):
                check_remote_autonomy_pause(root, gh_runner=lambda _a, _c: (1, "", "offline"))


if __name__ == "__main__":
    unittest.main()
