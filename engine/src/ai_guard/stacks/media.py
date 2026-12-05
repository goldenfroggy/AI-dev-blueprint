"""Media automation stack verification checks (ffprobe metadata + ffmpeg decode)."""

from __future__ import annotations

import json
import math
import os
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from ai_guard.core.globs import match_any, normalize_path
from ai_guard.core.policy import MediaConfig
from ai_guard.stacks import Check

CommandRunner = Callable[[Sequence[str], Path], tuple[int, str]]

VIDEO_EXTENSIONS: frozenset[str] = frozenset(
    {".mp4", ".mkv", ".mov", ".webm", ".avi", ".m4v", ".ts"}
)
AUDIO_EXTENSIONS: frozenset[str] = frozenset(
    {".mp3", ".wav", ".flac", ".aac", ".m4a", ".ogg", ".opus"}
)
MEDIA_EXTENSIONS: frozenset[str] = VIDEO_EXTENSIONS | AUDIO_EXTENSIONS

MEDIA_CHECKS: list[Check] = [
    Check(
        "media-probe",
        ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams"],
        fast=False,
        runtime=True,
    ),
    Check(
        "media-decode",
        ["ffmpeg", "-v", "error", "-xerror", "-f", "null", "-"],
        fast=False,
        runtime=True,
    ),
]
CHECKS: list[Check] = MEDIA_CHECKS


@dataclass(frozen=True, slots=True)
class MediaFileEvidence:
    """Verified metadata and decode status for a single rendered media file."""

    path: str
    duration_s: float
    video: str
    audio: str
    decode: str


def _static_prefix_dir(repo_root: Path, pattern: str) -> Path:
    parts: list[str] = []
    for seg in pattern.split("/"):
        if "*" in seg or "?" in seg:
            break
        parts.append(seg)
    return repo_root.joinpath(*parts) if parts else repo_root


def discover_media_files(repo_root: Path, paths: Sequence[str]) -> tuple[str, ...]:
    """Discover supported media files under repo_root matching paths globs."""
    normalized: list[str] = []
    seen_patterns: set[str] = set()
    for raw in paths:
        norm = normalize_path(raw)
        if norm and norm not in seen_patterns:
            normalized.append(norm)
            seen_patterns.add(norm)

    found: set[str] = set()
    for norm in normalized:
        if "*" not in norm and "?" not in norm:
            candidate = repo_root / norm
            if (
                candidate.is_file()
                and not candidate.is_symlink()
                and candidate.suffix.lower() in MEDIA_EXTENSIONS
            ):
                found.add(norm)
            continue

        prefix_dir = _static_prefix_dir(repo_root, norm)
        if not prefix_dir.is_dir() or prefix_dir.is_symlink():
            continue

        for dirpath, dirnames, filenames in os.walk(prefix_dir):
            dirnames[:] = sorted(
                d
                for d in dirnames
                if d != ".git" and not (Path(dirpath) / d).is_symlink()
            )
            for name in sorted(filenames):
                full_path = Path(dirpath) / name
                if full_path.is_symlink():
                    continue
                if full_path.suffix.lower() not in MEDIA_EXTENSIONS:
                    continue
                rel = full_path.relative_to(repo_root).as_posix()
                if match_any(rel, normalized):
                    found.add(rel)

    return tuple(sorted(found))


def _missing_media_message(paths: Sequence[str]) -> str:
    globs = ", ".join(paths) if paths else ".verify/media/**"
    return (
        f"No media files found matching {globs}; place rendered media outputs in "
        ".verify/media/ (or update media.paths in .blueprint.json after 'ai-guard unlock')."
    )


def _tail_snippet(output: str, max_lines: int = 10) -> str:
    lines = [line.rstrip() for line in output.splitlines() if line.strip()]
    if not lines:
        return "(no output)"
    return "\n".join(lines[-max_lines:])


def _parse_finite_float(raw: object) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val if math.isfinite(val) else None
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        try:
            val = float(text)
        except ValueError:
            return None
        return val if math.isfinite(val) else None
    return None


def _parse_positive_int(raw: object) -> int | None:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw > 0 else None
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        try:
            val = int(text)
        except ValueError:
            return None
        return val if val > 0 else None
    return None


def _is_attached_pic(stream: dict[str, object]) -> bool:
    disposition = stream.get("disposition")
    return isinstance(disposition, dict) and disposition.get("attached_pic") == 1


def _resolve_duration(
    fmt: object,
    av_streams: Sequence[dict[str, object]],
) -> float | None:
    if isinstance(fmt, dict) and "duration" in fmt:
        fmt_duration = _parse_finite_float(fmt.get("duration"))
        if fmt_duration is not None:
            return fmt_duration if fmt_duration > 0 else None

    candidates: list[float] = []
    for stream in av_streams:
        dur = _parse_finite_float(stream.get("duration"))
        if dur is not None and dur > 0:
            candidates.append(dur)
    return max(candidates) if candidates else None


def _validate_video_streams(
    video_streams: Sequence[dict[str, object]],
    config: MediaConfig,
    rel_path: str,
) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    summaries: list[str] = []
    allowed = (
        {c.lower() for c in config.allowed_video_codecs}
        if config.allowed_video_codecs is not None
        else None
    )
    for idx, stream in enumerate(video_streams):
        codec_raw = stream.get("codec_name")
        if not isinstance(codec_raw, str) or not codec_raw.strip():
            errors.append(f"{rel_path}: video stream #{idx} missing valid codec_name")
            continue
        codec = codec_raw.strip()

        width = stream.get("width")
        height = stream.get("height")
        if (
            isinstance(width, bool)
            or not isinstance(width, int)
            or width <= 0
            or isinstance(height, bool)
            or not isinstance(height, int)
            or height <= 0
        ):
            errors.append(
                f"{rel_path}: video stream #{idx} ({codec}) has invalid resolution {width!r}x{height!r}"
            )
            continue

        if config.min_width is not None and width < config.min_width:
            errors.append(
                f"{rel_path}: video stream #{idx} width {width} < min_width {config.min_width}"
            )
        if config.min_height is not None and height < config.min_height:
            errors.append(
                f"{rel_path}: video stream #{idx} height {height} < min_height {config.min_height}"
            )
        if allowed is not None and codec.lower() not in allowed:
            errors.append(
                f"{rel_path}: video codec {codec!r} not in allowed_video_codecs "
                f"({', '.join(config.allowed_video_codecs or ())})"
            )
        summaries.append(f"{codec} {width}x{height}")
    return summaries, errors


def _validate_audio_streams(
    audio_streams: Sequence[dict[str, object]],
    config: MediaConfig,
    rel_path: str,
) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    summaries: list[str] = []
    allowed = (
        {c.lower() for c in config.allowed_audio_codecs}
        if config.allowed_audio_codecs is not None
        else None
    )
    for idx, stream in enumerate(audio_streams):
        codec_raw = stream.get("codec_name")
        if not isinstance(codec_raw, str) or not codec_raw.strip():
            errors.append(f"{rel_path}: audio stream #{idx} missing valid codec_name")
            continue
        codec = codec_raw.strip()

        sample_rate = _parse_positive_int(stream.get("sample_rate"))
        if sample_rate is None:
            errors.append(
                f"{rel_path}: audio stream #{idx} ({codec}) has invalid sample_rate {stream.get('sample_rate')!r}"
            )
            continue

        channels = stream.get("channels")
        if isinstance(channels, bool) or not isinstance(channels, int) or channels <= 0:
            errors.append(
                f"{rel_path}: audio stream #{idx} ({codec}) has invalid channels {channels!r}"
            )
            continue

        if allowed is not None and codec.lower() not in allowed:
            errors.append(
                f"{rel_path}: audio codec {codec!r} not in allowed_audio_codecs "
                f"({', '.join(config.allowed_audio_codecs or ())})"
            )
        summaries.append(f"{codec} {sample_rate}Hz {channels}ch")
    return summaries, errors


def _probe_single_file(
    repo_root: Path,
    rel_path: str,
    config: MediaConfig,
    runner: CommandRunner,
) -> tuple[MediaFileEvidence | None, list[str]]:
    argv = [
        "ffprobe",
        "-v",
        "error",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(repo_root / rel_path),
    ]
    returncode, output = runner(argv, repo_root)
    if returncode != 0:
        return None, [f"{rel_path}: ffprobe failed (exit {returncode}): {_tail_snippet(output)}"]

    try:
        payload = json.loads(output)
    except json.JSONDecodeError as exc:
        return None, [
            f"{rel_path}: ffprobe produced invalid JSON ({exc.msg}): {_tail_snippet(output)}"
        ]

    if not isinstance(payload, dict):
        return None, [f"{rel_path}: ffprobe JSON root must be an object"]

    streams_raw = payload.get("streams")
    if not isinstance(streams_raw, list):
        return None, [f"{rel_path}: ffprobe JSON missing 'streams' list"]

    video_streams: list[dict[str, object]] = []
    audio_streams: list[dict[str, object]] = []
    for item in streams_raw:
        if not isinstance(item, dict):
            continue
        codec_type = item.get("codec_type")
        if codec_type == "video" and not _is_attached_pic(item):
            video_streams.append(item)
        elif codec_type == "audio":
            audio_streams.append(item)

    if not video_streams and not audio_streams:
        return None, [f"{rel_path}: no video or audio streams found"]

    errors: list[str] = []
    if config.require_video and not video_streams:
        errors.append(f"{rel_path}: require_video is enabled but no video stream found")
    if config.require_audio and not audio_streams:
        errors.append(f"{rel_path}: require_audio is enabled but no audio stream found")

    duration = _resolve_duration(payload.get("format"), [*video_streams, *audio_streams])
    if duration is None:
        errors.append(f"{rel_path}: missing or non-positive media duration")
    else:
        if config.min_duration is not None and duration < config.min_duration:
            errors.append(
                f"{rel_path}: duration {duration:.3f}s < min_duration {config.min_duration}s"
            )
        if config.max_duration is not None and duration > config.max_duration:
            errors.append(
                f"{rel_path}: duration {duration:.3f}s > max_duration {config.max_duration}s"
            )

    v_parts, v_errors = _validate_video_streams(video_streams, config, rel_path)
    a_parts, a_errors = _validate_audio_streams(audio_streams, config, rel_path)
    errors.extend(v_errors)
    errors.extend(a_errors)

    if errors:
        return None, errors

    assert duration is not None
    evidence = MediaFileEvidence(
        path=rel_path,
        duration_s=duration,
        video=", ".join(v_parts) if v_parts else "none",
        audio=", ".join(a_parts) if a_parts else "none",
        decode="pending",
    )
    return evidence, []


def run_media_probe(
    repo_root: Path,
    config: MediaConfig,
    runner: CommandRunner,
) -> tuple[int, str, tuple[MediaFileEvidence, ...]]:
    """Run ffprobe metadata and constraint validation on discovered media files."""
    files = discover_media_files(repo_root, config.paths)
    if not files:
        return 1, _missing_media_message(config.paths), ()

    evidences: list[MediaFileEvidence] = []
    errors: list[str] = []
    for rel_path in files:
        ev, file_errors = _probe_single_file(repo_root, rel_path, config, runner)
        if file_errors:
            errors.extend(file_errors)
        elif ev is not None:
            evidences.append(ev)

    if errors:
        return 1, "\n".join(errors), ()
    return 0, f"Probed {len(evidences)} media file(s).", tuple(evidences)


def run_media_decode(
    repo_root: Path,
    config: MediaConfig,
    runner: CommandRunner,
    *,
    probed: Sequence[MediaFileEvidence] = (),
) -> tuple[int, str, tuple[MediaFileEvidence, ...]]:
    """Run full-stream ffmpeg null decode check on media files."""
    file_paths = [ev.path for ev in probed] if probed else list(discover_media_files(repo_root, config.paths))
    if not file_paths:
        return 1, _missing_media_message(config.paths), ()

    errors: list[str] = []
    for rel_path in file_paths:
        argv = [
            "ffmpeg",
            "-v",
            "error",
            "-xerror",
            "-i",
            str(repo_root / rel_path),
            "-f",
            "null",
            "-",
        ]
        returncode, output = runner(argv, repo_root)
        if returncode != 0 or output.strip() != "":
            status_desc = f"exit {returncode}" if returncode != 0 else "decode error output"
            errors.append(
                f"{rel_path}: ffmpeg decode failed ({status_desc}): {_tail_snippet(output)}"
            )

    if errors:
        return 1, "\n".join(errors), ()

    updated = tuple(replace(ev, decode="ok") for ev in probed)
    return 0, f"Decoded {len(file_paths)} media file(s) with 0 errors.", updated
