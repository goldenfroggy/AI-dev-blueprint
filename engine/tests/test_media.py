"""Unit tests for ai_guard.stacks.media and media runtime verification."""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ai_guard.core.ci import run_ci
from ai_guard.core.policy import MediaConfig, Policy, load_policy
from ai_guard.core.review import write_review_bundle
from ai_guard.core.state import TaskState, save_state
from ai_guard.core.verify import (
    ToolMissingError,
    read_report,
    report_path,
    run_stack_checks,
    run_staged_pipeline,
    run_verify,
)
from ai_guard.stacks.media import (
    discover_media_files,
    run_media_decode,
    run_media_probe,
)

_FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "media"


def _fixture_text(name: str) -> str:
    return (_FIXTURES_DIR / name).read_text(encoding="utf-8")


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
    _run_git(root, "config", "core.hooksPath", ".githooks")


def _write_blueprint(
    root: Path,
    *,
    stacks: list[str] | None = None,
    media: dict[str, object] | None = None,
) -> Policy:
    data: dict[str, object] = {
        "schema_version": 1,
        "engine": ">=0.1,<0.2",
        "engine_source": "git+https://github.com/OWNER/ai-dev-blueprint",
        "stacks": ["media"] if stacks is None else stacks,
        "harnesses": ["generic"],
        "protected_files": [".blueprint.json"],
    }
    if media is not None:
        data["media"] = media
    (root / ".blueprint.json").write_text(json.dumps(data), encoding="utf-8")
    return load_policy(root)


class MediaDiscoveryTests(unittest.TestCase):
    def test_discovers_media_extensions_sorted_and_ignores_non_media(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            media_dir = root / ".verify" / "media"
            (media_dir / "nested").mkdir(parents=True)
            (media_dir / ".gitkeep").write_text("", encoding="utf-8")
            (media_dir / "meta.json").write_text("{}", encoding="utf-8")
            (media_dir / "thumb.png").write_bytes(b"PNG")
            (media_dir / "clip_b.MP4").write_bytes(b"mp4")
            (media_dir / "nested" / "track.opus").write_bytes(b"opus")
            (media_dir / "clip_a.wav").write_bytes(b"wav")

            found = discover_media_files(root, (".verify/media/**",))
            self.assertEqual(
                found,
                (
                    ".verify/media/clip_a.wav",
                    ".verify/media/clip_b.MP4",
                    ".verify/media/nested/track.opus",
                ),
            )

    def test_custom_exact_and_glob_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "renders").mkdir()
            (root / "renders" / "final.mkv").write_bytes(b"mkv")
            (root / "renders" / "notes.txt").write_text("hi", encoding="utf-8")
            (root / "exact.flac").write_bytes(b"flac")

            found = discover_media_files(root, ("renders/*.mkv", "exact.flac"))
            self.assertEqual(found, ("exact.flac", "renders/final.mkv"))

    def test_empty_media_dir_fails_probe_with_actionable_hint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".verify" / "media").mkdir(parents=True)
            (root / ".verify" / "media" / ".gitkeep").write_text("", encoding="utf-8")

            rc, out, ev = run_media_probe(
                root,
                MediaConfig(),
                lambda _argv, _cwd: (0, "{}"),
            )
            self.assertEqual(rc, 1)
            self.assertEqual(ev, ())
            self.assertIn(".verify/media/**", out)
            self.assertIn(".verify/media/", out)
            self.assertIn("ai-guard unlock", out)


class MediaProbeTests(unittest.TestCase):
    def test_probe_valid_video_audio_and_stream_duration_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            media_dir = root / ".verify" / "media"
            media_dir.mkdir(parents=True)
            (media_dir / "a.mp4").write_bytes(b"mp4")
            (media_dir / "b.webm").write_bytes(b"webm")

            calls: list[list[str]] = []

            def runner(argv: object, _cwd: Path) -> tuple[int, str]:
                cmd = list(argv)  # type: ignore[arg-type]
                calls.append(cmd)
                if cmd[-1].endswith("a.mp4"):
                    return 0, _fixture_text("valid_video_audio.json")
                return 0, _fixture_text("stream_duration_fallback.json")

            rc, out, ev = run_media_probe(root, MediaConfig(), runner)
            self.assertEqual(rc, 0, out)
            self.assertEqual(len(calls), 2)
            self.assertEqual(
                calls[0][:7],
                ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams"],
            )
            self.assertEqual(len(ev), 2)
            self.assertEqual(ev[0].path, ".verify/media/a.mp4")
            self.assertEqual(ev[0].duration_s, 12.5)
            self.assertEqual(ev[0].video, "h264 1920x1080")
            self.assertEqual(ev[0].audio, "aac 48000Hz 2ch")
            self.assertEqual(ev[1].path, ".verify/media/b.webm")
            self.assertEqual(ev[1].duration_s, 5.5)
            self.assertEqual(ev[1].video, "vp9 1280x720")
            self.assertEqual(ev[1].audio, "opus 48000Hz 2ch")

    def test_attached_pic_excluded_from_video_checks_and_require_video(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            media_dir = root / ".verify" / "media"
            media_dir.mkdir(parents=True)
            (media_dir / "song.mp3").write_bytes(b"mp3")

            rc_ok, out_ok, ev = run_media_probe(
                root,
                MediaConfig(
                    require_audio=True,
                    min_width=1920,
                    allowed_video_codecs=("h264",),
                    allowed_audio_codecs=("MP3",),
                ),
                lambda _argv, _cwd: (0, _fixture_text("audio_with_attached_pic.json")),
            )
            self.assertEqual(rc_ok, 0, out_ok)
            self.assertEqual(ev[0].video, "none")
            self.assertEqual(ev[0].audio, "mp3 44100Hz 2ch")

            rc_req, out_req, _ = run_media_probe(
                root,
                MediaConfig(require_video=True),
                lambda _argv, _cwd: (0, _fixture_text("audio_with_attached_pic.json")),
            )
            self.assertEqual(rc_req, 1)
            self.assertIn("require_video", out_req)

    def test_probe_rejects_invalid_fixtures_and_constraints(self) -> None:
        cases = [
            ("zero_duration.json", MediaConfig(), "duration"),
            ("no_av_streams.json", MediaConfig(), "no video or audio streams"),
            ("invalid_video_dims.json", MediaConfig(), "resolution"),
            ("invalid_audio_params.json", MediaConfig(), "sample_rate"),
            ("audio_only.json", MediaConfig(require_video=True), "require_video"),
            ("valid_video_audio.json", MediaConfig(min_duration=20.0), "min_duration"),
            ("valid_video_audio.json", MediaConfig(max_duration=5.0), "max_duration"),
            ("valid_video_audio.json", MediaConfig(min_width=3840), "min_width"),
            ("valid_video_audio.json", MediaConfig(min_height=2160), "min_height"),
            (
                "valid_video_audio.json",
                MediaConfig(allowed_video_codecs=("av1",)),
                "allowed_video_codecs",
            ),
            (
                "valid_video_audio.json",
                MediaConfig(allowed_audio_codecs=("flac",)),
                "allowed_audio_codecs",
            ),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            media_dir = root / ".verify" / "media"
            media_dir.mkdir(parents=True)
            (media_dir / "sample.mp4").write_bytes(b"mp4")

            for fixture_name, cfg, expected_substr in cases:
                with self.subTest(fixture=fixture_name, expected=expected_substr):
                    rc, out, ev = run_media_probe(
                        root,
                        cfg,
                        lambda _a, _c, f=fixture_name: (0, _fixture_text(f)),
                    )
                    self.assertEqual(rc, 1)
                    self.assertEqual(ev, ())
                    self.assertIn(".verify/media/sample.mp4", out)
                    self.assertIn(expected_substr, out)

    def test_probe_rejects_nonzero_exit_and_invalid_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            media_dir = root / ".verify" / "media"
            media_dir.mkdir(parents=True)
            (media_dir / "bad.mp4").write_bytes(b"bad")

            rc_err, out_err, _ = run_media_probe(
                root, MediaConfig(), lambda _a, _c: (1, "moov atom not found\n")
            )
            self.assertEqual(rc_err, 1)
            self.assertIn("bad.mp4", out_err)
            self.assertIn("moov atom not found", out_err)

            rc_json, out_json, _ = run_media_probe(
                root, MediaConfig(), lambda _a, _c: (0, "{not-json")
            )
            self.assertEqual(rc_json, 1)
            self.assertIn("bad.mp4", out_json)
            self.assertIn("invalid JSON", out_json)

    def test_missing_ffprobe_raises_tool_missing_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            media_dir = root / ".verify" / "media"
            media_dir.mkdir(parents=True)
            (media_dir / "clip.mp4").write_bytes(b"mp4")

            with mock.patch("shutil.which", return_value=None):
                with self.assertRaises(ToolMissingError) as ctx:
                    run_stack_checks(root, ["media"], include_runtime=True)
            self.assertIn("ffprobe", str(ctx.exception))
            self.assertIn("https://ffmpeg.org/download.html", str(ctx.exception))


class MediaDecodeTests(unittest.TestCase):
    def test_decode_passes_on_empty_output_and_fails_on_error_output_or_rc(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            media_dir = root / ".verify" / "media"
            media_dir.mkdir(parents=True)
            (media_dir / "clip.mp4").write_bytes(b"mp4")

            _, _, probed = run_media_probe(
                root,
                MediaConfig(),
                lambda _a, _c: (0, _fixture_text("valid_video_audio.json")),
            )

            seen_argv: list[list[str]] = []

            def ok_runner(argv: object, _cwd: Path) -> tuple[int, str]:
                cmd = list(argv)  # type: ignore[arg-type]
                seen_argv.append(cmd)
                return 0, ""

            rc_ok, out_ok, decoded = run_media_decode(
                root, MediaConfig(), ok_runner, probed=probed
            )
            self.assertEqual(rc_ok, 0, out_ok)
            self.assertEqual(
                seen_argv[0],
                [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-xerror",
                    "-i",
                    str(root / ".verify/media/clip.mp4"),
                    "-f",
                    "null",
                    "-",
                ],
            )
            self.assertEqual(decoded[0].decode, "ok")

            rc_warn, out_warn, _ = run_media_decode(
                root,
                MediaConfig(),
                lambda _a, _c: (0, "Error while decoding stream #0:0\n"),
                probed=probed,
            )
            self.assertEqual(rc_warn, 1)
            self.assertIn(".verify/media/clip.mp4", out_warn)
            self.assertIn("Error while decoding stream", out_warn)

            rc_fail, out_fail, _ = run_media_decode(
                root,
                MediaConfig(),
                lambda _a, _c: (1, "corrupt frame\n"),
                probed=probed,
            )
            self.assertEqual(rc_fail, 1)
            self.assertIn("exit 1", out_fail)
            self.assertIn("corrupt frame", out_fail)

    def test_missing_ffmpeg_raises_tool_missing_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            media_dir = root / ".verify" / "media"
            media_dir.mkdir(parents=True)
            (media_dir / "clip.mp4").write_bytes(b"mp4")

            def which_only_ffprobe(tool: str) -> str | None:
                return "/usr/bin/ffprobe" if tool == "ffprobe" else None

            completed_probe = mock.Mock(
                returncode=0,
                stdout=_fixture_text("valid_video_audio.json"),
            )
            with (
                mock.patch("shutil.which", side_effect=which_only_ffprobe),
                mock.patch("subprocess.run", return_value=completed_probe),
            ):
                with self.assertRaises(ToolMissingError) as ctx:
                    run_stack_checks(root, ["media"], include_runtime=True)
            self.assertIn("ffmpeg", str(ctx.exception))
            self.assertIn("https://ffmpeg.org/download.html", str(ctx.exception))


class MediaVerifyIntegrationTests(unittest.TestCase):
    def test_runtime_verify_writes_media_evidence_into_report_and_review_bundle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _init_repo(root)
            policy = _write_blueprint(root, stacks=["media"])
            (root / "docs" / "specs").mkdir(parents=True)
            (root / "docs" / "specs" / "demo.md").write_text(
                "---\nstatus: APPROVED\ntier: 2\ntouch:\n  - +src/render.py\n---\n# Demo\n",
                encoding="utf-8",
            )
            (root / "src").mkdir()
            (root / "src" / "render.py").write_text("def render() -> None:\n    pass\n", encoding="utf-8")
            _run_git(root, "add", "-A")
            _run_git(root, "commit", "-m", "initial")

            media_dir = root / ".verify" / "media"
            media_dir.mkdir(parents=True)
            (media_dir / "out.mp4").write_bytes(b"mp4")

            def runner(argv: object, _cwd: Path) -> tuple[int, str]:
                cmd = list(argv)  # type: ignore[arg-type]
                if cmd[0] == "ffprobe":
                    return 0, _fixture_text("valid_video_audio.json")
                if cmd[0] == "ffmpeg":
                    return 0, ""
                raise AssertionError(f"Unexpected command: {cmd}")

            # Plain verify, staged, and CI skip runtime checks even with media stack.
            plain_res = run_verify(root, policy, engine_version="0.1.3")
            self.assertTrue(plain_res.passed)
            self.assertEqual(read_report(root).checks, ())
            self.assertNotIn("## Media evidence", report_path(root).read_text(encoding="utf-8"))

            staged_res = run_staged_pipeline(root, policy)
            self.assertTrue(staged_res.passed)
            assert staged_res.stack_result is not None
            self.assertEqual(staged_res.stack_result.results, ())

            ci_res = run_ci(root, policy, base="HEAD")
            self.assertTrue(ci_res.passed)
            self.assertEqual(ci_res.stack_result.results, ())

            # verify --runtime executes media-probe and media-decode and writes evidence.
            rt_res = run_verify(
                root,
                policy,
                runtime=True,
                engine_version="0.1.3",
                runner=runner,
            )
            self.assertTrue(rt_res.passed)
            self.assertTrue(rt_res.report_written)

            report = read_report(root)
            self.assertEqual(report.checks, ("media-probe", "media-decode"))
            report_text = report_path(root).read_text(encoding="utf-8")
            self.assertIn("## Media evidence", report_text)
            self.assertIn("| .verify/media/out.mp4 | 12.50 | h264 1920x1080 | aac 48000Hz 2ch | ok |", report_text)

            head = _run_git(root, "rev-parse", "HEAD").strip()
            bundle_path = write_review_bundle(
                root,
                TaskState(
                    phase="execute",
                    task_id="demo",
                    tier=2,
                    spec="docs/specs/demo.md",
                    base=head,
                ),
                report.fingerprint,
            )
            bundle_text = bundle_path.read_text(encoding="utf-8")
            self.assertIn("## Media evidence", bundle_text)
            self.assertIn(".verify/media/out.mp4", bundle_text)

            # Missing ffprobe during verify --runtime deletes stale REPORT.md and raises ToolMissingError.
            with mock.patch("shutil.which", return_value=None):
                with self.assertRaises(ToolMissingError):
                    run_verify(root, policy, runtime=True, engine_version="0.1.3")
            self.assertFalse(report_path(root).exists())


if __name__ == "__main__":
    unittest.main()
