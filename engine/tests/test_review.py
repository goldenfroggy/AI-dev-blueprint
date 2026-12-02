"""Unit and integration tests for ai_guard.core.review."""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

from ai_guard.core.fingerprint import compute_tree_fingerprint
from ai_guard.core.guardrails import has_blocking_findings
from ai_guard.core.review import (
    ReviewError,
    check_review_gate,
    delete_review,
    extract_vendor,
    read_review_verdict,
    review_path,
    write_review_bundle,
)
from ai_guard.core.state import TaskState
from ai_guard.core.verify import write_report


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


class ReviewTests(unittest.TestCase):
    def test_write_review_bundle_with_and_without_prompt_and_backticks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root)
            (root / "docs" / "specs").mkdir(parents=True)
            spec = root / "docs" / "specs" / "demo.md"
            spec.write_text(
                "---\nstatus: APPROVED\ntier: 2\ntouch:\n  - src/a.py\n  - +src/b.md\n---\n# Demo\n",
                encoding="utf-8",
            )
            (root / "src").mkdir()
            (root / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")
            _run_git(root, "add", "-A")
            _run_git(root, "commit", "-m", "initial")
            base = _run_git(root, "rev-parse", "HEAD").strip()

            (root / "src" / "a.py").write_text("x = 2\n", encoding="utf-8")
            (root / "src" / "b.md").write_text("```py\nprint(1)\n```\n", encoding="utf-8")
            (root / "src" / "img.bin").write_bytes(b"\x00\x01\x02")
            (root / ".verify").mkdir()
            (root / ".verify" / "ignored.txt").write_text("secret\n", encoding="utf-8")

            fp = compute_tree_fingerprint(root)
            write_report(
                root,
                engine_version="0.1.0",
                head=fp.head,
                fingerprint=fp.fingerprint,
                task="t1",
                tier="2",
                results=(),
            )
            state = TaskState(
                phase="execute",
                task_id="t1",
                tier=2,
                spec="docs/specs/demo.md",
                base=base,
            )

            # Fallback instructions when docs/prompts/02-review.md is absent
            bundle = write_review_bundle(root, state, fp.fingerprint)
            content = bundle.read_text(encoding="utf-8")
            self.assertIn(f"fingerprint: {fp.fingerprint}", content)
            self.assertIn("## Instructions", content)
            self.assertIn("Review the embedded Spec", content)
            self.assertIn("# Demo", content)
            self.assertIn("## Architecture", content)
            self.assertIn("_docs/ARCHITECTURE.md not present in repository._", content)
            self.assertIn("# Verify report", content)
            self.assertIn("````diff", content)
            self.assertIn("+x = 2", content)
            self.assertIn("+++ b/src/b.md", content)
            self.assertIn("Binary files /dev/null and b/src/img.bin differ", content)
            self.assertNotIn("ignored.txt", content)
            self.assertIn("## Required output", content)

            # Custom docs/prompts/02-review.md and docs/ARCHITECTURE.md are embedded
            (root / "docs" / "prompts").mkdir(parents=True)
            (root / "docs" / "prompts" / "02-review.md").write_text(
                "CUSTOM REVIEW PROMPT", encoding="utf-8"
            )
            (root / "docs" / "ARCHITECTURE.md").write_text(
                "# Architecture\n\ncore must not import infra.\n", encoding="utf-8"
            )
            bundle2 = write_review_bundle(root, state, fp.fingerprint)
            bundle2_content = bundle2.read_text(encoding="utf-8")
            self.assertIn("CUSTOM REVIEW PROMPT", bundle2_content)
            self.assertIn("## Architecture", bundle2_content)
            self.assertIn("core must not import infra.", bundle2_content)

    def test_review_verdict_parsing_and_gate_checks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".verify").mkdir()
            state = TaskState(
                phase="review",
                task_id="t1",
                tier=2,
                executor="anthropic/claude-sonnet",
            )
            fp = "abc123"

            # 1) Missing REVIEW.md
            missing = check_review_gate(root, state, fp)
            self.assertTrue(has_blocking_findings(missing))
            self.assertIn("ai-guard task review", missing[0].hint or "")

            # 2) Invalid frontmatter
            rpath = review_path(root)
            rpath.write_text("not frontmatter\n", encoding="utf-8")
            with self.assertRaises(ReviewError):
                read_review_verdict(root)
            invalid = check_review_gate(root, state, fp)
            self.assertTrue(has_blocking_findings(invalid))
            self.assertIn("REVIEW.md", invalid[0].hint or "")

            # 3) verdict: fail
            rpath.write_text(
                "---\nverdict: fail\nreviewer: openai/gpt\ndiff_sha256: abc123\n---\n",
                encoding="utf-8",
            )
            fail_v = check_review_gate(root, state, fp)
            self.assertTrue(has_blocking_findings(fail_v))
            self.assertIn("fail", fail_v[0].message)
            self.assertIn("ai-guard task resume", fail_v[0].hint or "")

            # 4) Wrong diff_sha256
            rpath.write_text(
                "---\nverdict: pass\nreviewer: openai/gpt\ndiff_sha256: deadbeef\n---\n",
                encoding="utf-8",
            )
            wrong_fp = check_review_gate(root, state, fp)
            self.assertTrue(has_blocking_findings(wrong_fp))
            self.assertIn("diff_sha256", wrong_fp[0].message)
            self.assertIn("ai-guard verify", wrong_fp[0].hint or "")

            # 5) Cross-vendor pass -> no findings
            rpath.write_text(
                "---\nverdict: pass\nreviewer: openai/gpt\ndiff_sha256: abc123\n---\n## Findings\nOK\n",
                encoding="utf-8",
            )
            ok = check_review_gate(root, state, fp)
            self.assertEqual(ok, ())

            # 6) Same vendor -> non-blocking notice only
            rpath.write_text(
                "---\nverdict: pass\nreviewer: Anthropic/claude-opus\ndiff_sha256: abc123\n---\n",
                encoding="utf-8",
            )
            same_vendor = check_review_gate(root, state, fp)
            self.assertFalse(has_blocking_findings(same_vendor))
            self.assertEqual(len(same_vendor), 1)
            self.assertTrue(same_vendor[0].notice)
            self.assertEqual(same_vendor[0].rule, "review-vendor")

            # 7) delete_review helper
            self.assertTrue(delete_review(root))
            self.assertFalse(delete_review(root))

    def test_extract_vendor(self) -> None:
        self.assertEqual(extract_vendor("OpenAI/gpt-5"), "openai")
        self.assertIsNone(extract_vendor("gpt-5"))
        self.assertIsNone(extract_vendor("/model"))
        self.assertIsNone(extract_vendor(None))


if __name__ == "__main__":
    unittest.main()
