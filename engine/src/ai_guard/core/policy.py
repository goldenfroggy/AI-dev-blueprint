"""Loading and schema validation for .blueprint.json."""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from pathlib import Path

from ai_guard.core.version import Clause, VersionError, parse_range

POLICY_FILENAME = ".blueprint.json"
SUPPORTED_SCHEMAS: frozenset[int] = frozenset({1})
DEFAULT_SOURCE_DIRS: tuple[str, ...] = ("src/**", "tests/**")
DEFAULT_TIER1_MAX_LINES: int = 30
DEFAULT_MEDIA_PATHS: tuple[str, ...] = (".verify/media/**",)

_REQUIRED_KEYS = frozenset(
    {
        "schema_version",
        "engine",
        "engine_source",
        "stacks",
        "harnesses",
        "protected_files",
    }
)
_OPTIONAL_KEYS = frozenset(
    {
        "source_dirs",
        "guardrail_allow",
        "deny_extra",
        "tier1_max_lines",
        "media",
    }
)
_KNOWN_KEYS = _REQUIRED_KEYS | _OPTIONAL_KEYS
_ALLOW_KEYS = frozenset({"path", "pattern", "reason"})
_MEDIA_KEYS = frozenset(
    {
        "paths",
        "require_video",
        "require_audio",
        "min_duration",
        "max_duration",
        "min_width",
        "min_height",
        "allowed_video_codecs",
        "allowed_audio_codecs",
    }
)


class PolicyError(ValueError):
    """Raised when .blueprint.json is missing, unreadable, or invalid."""


@dataclass(frozen=True, slots=True)
class AllowRule:
    """Single guardrail_allow exception entry."""

    path: str
    pattern: str
    reason: str


@dataclass(frozen=True, slots=True)
class MediaConfig:
    """Optional media verification configuration from .blueprint.json."""

    paths: tuple[str, ...] = DEFAULT_MEDIA_PATHS
    require_video: bool = False
    require_audio: bool = False
    min_duration: float | None = None
    max_duration: float | None = None
    min_width: int | None = None
    min_height: int | None = None
    allowed_video_codecs: tuple[str, ...] | None = None
    allowed_audio_codecs: tuple[str, ...] | None = None


@dataclass(frozen=True, slots=True)
class Policy:
    """Validated configuration loaded from .blueprint.json."""

    schema_version: int
    engine: str
    engine_range: tuple[Clause, ...]
    engine_source: str
    stacks: tuple[str, ...]
    harnesses: tuple[str, ...]
    source_dirs: tuple[str, ...]
    protected_files: tuple[str, ...]
    guardrail_allow: tuple[AllowRule, ...]
    deny_extra: tuple[str, ...]
    tier1_max_lines: int
    media: MediaConfig = MediaConfig()


def _is_strict_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _require_non_empty_str(value: object, field: str, source: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise PolicyError(f"{source}: {field!r} must be a non-empty string")
    return value


def _require_str_list(
    value: object,
    field: str,
    source: str,
    *,
    normalize_glob: bool = False,
) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise PolicyError(f"{source}: {field!r} must be a list of strings")
    items: list[str] = []
    for idx, elem in enumerate(value):
        if not isinstance(elem, str) or not elem.strip():
            raise PolicyError(
                f"{source}: {field!r}[{idx}] must be a non-empty string"
            )
        items.append(elem.replace("\\", "/") if normalize_glob else elem)
    return tuple(items)


def _parse_guardrail_allow(value: object, source: str) -> tuple[AllowRule, ...]:
    if not isinstance(value, list):
        raise PolicyError(f"{source}: 'guardrail_allow' must be a list")
    from ai_guard.core.guardrails import PATTERN_IDS

    rules: list[AllowRule] = []
    for idx, entry in enumerate(value):
        if not isinstance(entry, dict):
            raise PolicyError(
                f"{source}: 'guardrail_allow'[{idx}] must be an object"
            )
        keys = set(entry.keys())
        unknown = sorted(keys - _ALLOW_KEYS)
        if unknown:
            raise PolicyError(
                f"{source}: 'guardrail_allow'[{idx}] has unknown key(s): {', '.join(unknown)}"
            )
        missing = sorted(_ALLOW_KEYS - keys)
        if missing:
            raise PolicyError(
                f"{source}: 'guardrail_allow'[{idx}] missing key(s): {', '.join(missing)}"
            )
        path = _require_non_empty_str(
            entry["path"], f"guardrail_allow[{idx}].path", source
        ).replace("\\", "/")
        pattern = _require_non_empty_str(
            entry["pattern"], f"guardrail_allow[{idx}].pattern", source
        )
        if pattern not in PATTERN_IDS:
            raise PolicyError(
                f"{source}: 'guardrail_allow'[{idx}].pattern unknown pattern id {pattern!r}"
            )
        reason = _require_non_empty_str(
            entry["reason"], f"guardrail_allow[{idx}].reason", source
        )
        rules.append(AllowRule(path=path, pattern=pattern, reason=reason))
    return tuple(rules)


def _parse_deny_extra(value: object, source: str) -> tuple[str, ...]:
    patterns = _require_str_list(value, "deny_extra", source)
    for idx, pattern in enumerate(patterns):
        try:
            re.compile(pattern)
        except re.error as exc:
            raise PolicyError(
                f"{source}: 'deny_extra'[{idx}] invalid regex {pattern!r}: {exc}"
            ) from exc
    return patterns


def _require_bool_field(value: object, field: str, source: str) -> bool:
    if not isinstance(value, bool):
        raise PolicyError(f"{source}: {field!r} must be a boolean")
    return value


def _require_positive_number_or_none(
    value: object,
    field: str,
    source: str,
) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise PolicyError(f"{source}: {field!r} must be a positive number or null")
    num = float(value)
    if not math.isfinite(num) or num <= 0:
        raise PolicyError(f"{source}: {field!r} must be a finite number > 0")
    return num


def _require_positive_int_or_none(
    value: object,
    field: str,
    source: str,
) -> int | None:
    if value is None:
        return None
    if not _is_strict_int(value) or value < 1:
        raise PolicyError(f"{source}: {field!r} must be an integer >= 1 or null")
    return value


def _parse_media(value: object, source: str) -> MediaConfig:
    if not isinstance(value, dict):
        raise PolicyError(f"{source}: 'media' must be an object")

    unknown = sorted(set(value.keys()) - _MEDIA_KEYS)
    if unknown:
        raise PolicyError(
            f"{source}: 'media' has unknown key(s): {', '.join(unknown)}"
        )

    if "paths" in value:
        paths = _require_str_list(
            value["paths"], "media.paths", source, normalize_glob=True
        )
        if not paths:
            raise PolicyError(f"{source}: 'media.paths' must be a non-empty list")
    else:
        paths = DEFAULT_MEDIA_PATHS

    require_video = (
        _require_bool_field(value["require_video"], "media.require_video", source)
        if "require_video" in value
        else False
    )
    require_audio = (
        _require_bool_field(value["require_audio"], "media.require_audio", source)
        if "require_audio" in value
        else False
    )
    min_duration = (
        _require_positive_number_or_none(
            value["min_duration"], "media.min_duration", source
        )
        if "min_duration" in value
        else None
    )
    max_duration = (
        _require_positive_number_or_none(
            value["max_duration"], "media.max_duration", source
        )
        if "max_duration" in value
        else None
    )
    if (
        min_duration is not None
        and max_duration is not None
        and min_duration > max_duration
    ):
        raise PolicyError(
            f"{source}: 'media.min_duration' ({min_duration}) must be <= 'media.max_duration' ({max_duration})"
        )

    min_width = (
        _require_positive_int_or_none(value["min_width"], "media.min_width", source)
        if "min_width" in value
        else None
    )
    min_height = (
        _require_positive_int_or_none(value["min_height"], "media.min_height", source)
        if "min_height" in value
        else None
    )
    allowed_video_codecs = (
        _require_str_list(
            value["allowed_video_codecs"], "media.allowed_video_codecs", source
        )
        if value.get("allowed_video_codecs") is not None
        else None
    )
    allowed_audio_codecs = (
        _require_str_list(
            value["allowed_audio_codecs"], "media.allowed_audio_codecs", source
        )
        if value.get("allowed_audio_codecs") is not None
        else None
    )

    return MediaConfig(
        paths=paths,
        require_video=require_video,
        require_audio=require_audio,
        min_duration=min_duration,
        max_duration=max_duration,
        min_width=min_width,
        min_height=min_height,
        allowed_video_codecs=allowed_video_codecs,
        allowed_audio_codecs=allowed_audio_codecs,
    )


def parse_policy(data: object, *, source: str = POLICY_FILENAME) -> Policy:
    """Validate and convert a parsed JSON object into a Policy."""
    if not isinstance(data, dict):
        raise PolicyError(f"{source}: top-level value must be a JSON object")

    if "schema_version" not in data:
        raise PolicyError(f"{source}: missing required key 'schema_version'")
    schema_version = data["schema_version"]
    if not _is_strict_int(schema_version):
        raise PolicyError(f"{source}: 'schema_version' must be an integer")
    if schema_version not in SUPPORTED_SCHEMAS:
        supported = ", ".join(str(v) for v in sorted(SUPPORTED_SCHEMAS))
        raise PolicyError(
            f"{source}: unsupported schema_version {schema_version} (supported: {supported})"
        )

    keys = set(data.keys())
    unknown = sorted(keys - _KNOWN_KEYS)
    if unknown:
        raise PolicyError(f"{source}: unknown key(s): {', '.join(unknown)}")

    missing = sorted(_REQUIRED_KEYS - keys)
    if missing:
        raise PolicyError(f"{source}: missing required key(s): {', '.join(missing)}")

    engine = _require_non_empty_str(data["engine"], "engine", source)
    try:
        engine_range = parse_range(engine)
    except VersionError as exc:
        raise PolicyError(f"{source}: invalid 'engine' range: {exc}") from exc

    engine_source = _require_non_empty_str(
        data["engine_source"], "engine_source", source
    )
    stacks = _require_str_list(data["stacks"], "stacks", source)
    from ai_guard.stacks import KNOWN_STACKS

    for stack in stacks:
        if stack not in KNOWN_STACKS:
            raise PolicyError(f"{source}: 'stacks' contains unknown stack {stack!r}")
    harnesses = _require_str_list(data["harnesses"], "harnesses", source)
    from ai_guard.adapters import KNOWN_HARNESSES

    for harness in harnesses:
        if harness not in KNOWN_HARNESSES:
            raise PolicyError(f"{source}: 'harnesses' contains unknown harness {harness!r}")

    source_dirs = (
        _require_str_list(
            data["source_dirs"], "source_dirs", source, normalize_glob=True
        )
        if "source_dirs" in data
        else DEFAULT_SOURCE_DIRS
    )

    protected_files = _require_str_list(
        data["protected_files"], "protected_files", source, normalize_glob=True
    )
    if POLICY_FILENAME not in protected_files:
        protected_files = (*protected_files, POLICY_FILENAME)

    guardrail_allow = (
        _parse_guardrail_allow(data["guardrail_allow"], source)
        if "guardrail_allow" in data
        else ()
    )
    deny_extra = (
        _parse_deny_extra(data["deny_extra"], source)
        if "deny_extra" in data
        else ()
    )

    if "tier1_max_lines" in data:
        tier1_max_lines = data["tier1_max_lines"]
        if not _is_strict_int(tier1_max_lines) or tier1_max_lines < 1:
            raise PolicyError(
                f"{source}: 'tier1_max_lines' must be a positive integer"
            )
    else:
        tier1_max_lines = DEFAULT_TIER1_MAX_LINES

    media = _parse_media(data["media"], source) if "media" in data else MediaConfig()

    return Policy(
        schema_version=schema_version,
        engine=engine,
        engine_range=engine_range,
        engine_source=engine_source,
        stacks=stacks,
        harnesses=harnesses,
        source_dirs=source_dirs,
        protected_files=protected_files,
        guardrail_allow=guardrail_allow,
        deny_extra=deny_extra,
        tier1_max_lines=tier1_max_lines,
        media=media,
    )


def load_policy(path: Path) -> Policy:
    """Load and validate .blueprint.json from a repo root or explicit file path."""
    policy_path = path / POLICY_FILENAME if path.is_dir() else path
    try:
        raw_text = policy_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise PolicyError(f"Unable to read {policy_path}: {exc}") from exc

    try:
        raw_data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise PolicyError(
            f"{policy_path}: invalid JSON at line {exc.lineno}, column {exc.colno}: {exc.msg}"
        ) from exc

    return parse_policy(raw_data, source=str(policy_path))
