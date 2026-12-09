"""Loading and schema validation for .blueprint.json."""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from ai_guard.core.globs import normalize_path
from ai_guard.core.version import Clause, VersionError, parse_range

POLICY_FILENAME = ".blueprint.json"
SUPPORTED_SCHEMAS: frozenset[int] = frozenset({1})
DEFAULT_SOURCE_DIRS: tuple[str, ...] = ("src/**", "tests/**")
DEFAULT_TIER1_MAX_LINES: int = 30
DEFAULT_MEDIA_PATHS: tuple[str, ...] = (".verify/media/**",)
DEFAULT_COVERAGE_MIN_PERCENT: float = 80.0
DEFAULT_COVERAGE_SOURCE: tuple[str, ...] = ("src",)
DEFAULT_VULTURE_PATHS: tuple[str, ...] = ("src",)
DEFAULT_VULTURE_MIN_CONFIDENCE: int = 80
DEFAULT_AUTONOMY_BASE: str = "main"
DEFAULT_AUTONOMY_BRANCH_PREFIX: str = "ai/"
DEFAULT_AUTONOMY_BACKLOG: str = "docs/BACKLOG.md"
DEFAULT_AUTONOMY_MERGE: Literal["manual", "auto"] = "manual"
DEFAULT_AUTONOMY_REVIEW_GATES: tuple[str, ...] = ("local",)
DEFAULT_CI_REVIEW_API_KEY_ENV: str = "AI_REVIEW_API_KEY"
DEFAULT_CI_REVIEW_MAX_DIFF_BYTES: int = 100_000
DEFAULT_CI_REVIEW_MAX_OUTPUT_TOKENS: int = 2048
DEFAULT_CI_REVIEW_TIMEOUT_SECONDS: int = 120
DEFAULT_CI_REVIEW_MAX_REVIEWS_PER_PR: int = 5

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
        "clean_code",
        "autonomy",
    }
)
_KNOWN_KEYS = _REQUIRED_KEYS | _OPTIONAL_KEYS
_ALLOW_KEYS = frozenset({"path", "pattern", "reason"})
_CLEAN_CODE_KEYS = frozenset({"coverage", "vulture"})
_COVERAGE_GATE_KEYS = frozenset({"enabled", "min_percent", "source"})
_VULTURE_GATE_KEYS = frozenset({"enabled", "paths", "min_confidence", "whitelist"})
_AUTONOMY_KEYS = frozenset(
    {
        "enabled",
        "base",
        "branch_prefix",
        "backlog",
        "merge",
        "review_gates",
        "executor",
        "reviewers",
        "budgets",
        "notifications",
        "ci_review",
    }
)
_AUTONOMY_CI_REVIEW_KEYS = frozenset(
    {
        "reviewers",
        "max_diff_bytes",
        "max_output_tokens",
        "timeout_seconds",
        "max_reviews_per_pr",
    }
)
_CI_REVIEWER_KEYS = frozenset({"provider", "model", "base_url", "api_key_env"})
_CI_REVIEW_PROVIDERS = frozenset({"openai_compat", "anthropic", "google"})
_ENV_VAR_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
_AUTONOMY_BUDGET_KEYS = frozenset(
    {
        "max_task_iterations",
        "max_task_minutes",
        "max_task_consecutive_failures",
        "max_run_tasks",
        "max_run_minutes",
        "max_run_consecutive_failures",
        "reviewer_timeout_seconds",
    }
)
_AUTONOMY_NOTIFICATION_KEYS = frozenset({"pr_comment", "issue_on_stuck"})
_AUTONOMY_MERGE_MODES = frozenset({"manual", "auto"})
_AUTONOMY_REVIEW_GATES = frozenset({"local", "ci"})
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
class CoverageGateConfig:
    """Optional pytest-cov coverage gate configuration."""

    enabled: bool = False
    min_percent: float = DEFAULT_COVERAGE_MIN_PERCENT
    source: tuple[str, ...] = DEFAULT_COVERAGE_SOURCE


@dataclass(frozen=True, slots=True)
class VultureGateConfig:
    """Optional vulture dead-code gate configuration."""

    enabled: bool = False
    paths: tuple[str, ...] = DEFAULT_VULTURE_PATHS
    min_confidence: int = DEFAULT_VULTURE_MIN_CONFIDENCE
    whitelist: str | None = None


@dataclass(frozen=True, slots=True)
class CleanCodeConfig:
    """Optional clean-code gate configuration from .blueprint.json."""

    coverage: CoverageGateConfig = CoverageGateConfig()
    vulture: VultureGateConfig = VultureGateConfig()


@dataclass(frozen=True, slots=True)
class AutonomyBudgetsConfig:
    """Optional autonomous-mode budget limits."""

    max_task_iterations: int = 12
    max_task_minutes: int = 45
    max_task_consecutive_failures: int = 3
    max_run_tasks: int = 10
    max_run_minutes: int = 180
    max_run_consecutive_failures: int = 2
    reviewer_timeout_seconds: int = 300


@dataclass(frozen=True, slots=True)
class AutonomyNotificationsConfig:
    """Optional autonomous-mode GitHub notification toggles."""

    pr_comment: bool = True
    issue_on_stuck: bool = True


@dataclass(frozen=True, slots=True)
class ReviewerCommandConfig:
    """Configured headless reviewer command keyed by vendor/model."""

    id: str
    argv: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class CiReviewerSpec:
    """Configured HTTP CI reviewer specification keyed by vendor/model."""

    id: str
    provider: Literal["openai_compat", "anthropic", "google"]
    model: str
    base_url: str | None = None
    api_key_env: str = DEFAULT_CI_REVIEW_API_KEY_ENV


@dataclass(frozen=True, slots=True)
class AutonomyCiReviewConfig:
    """Optional CI cross-vendor review configuration from .blueprint.json."""

    reviewers: tuple[CiReviewerSpec, ...] = ()
    max_diff_bytes: int = DEFAULT_CI_REVIEW_MAX_DIFF_BYTES
    max_output_tokens: int = DEFAULT_CI_REVIEW_MAX_OUTPUT_TOKENS
    timeout_seconds: int = DEFAULT_CI_REVIEW_TIMEOUT_SECONDS
    max_reviews_per_pr: int = DEFAULT_CI_REVIEW_MAX_REVIEWS_PER_PR


@dataclass(frozen=True, slots=True)
class AutonomyConfig:
    """Optional autonomous mode configuration from .blueprint.json."""

    enabled: bool = False
    base: str = DEFAULT_AUTONOMY_BASE
    branch_prefix: str = DEFAULT_AUTONOMY_BRANCH_PREFIX
    backlog: str = DEFAULT_AUTONOMY_BACKLOG
    merge: Literal["manual", "auto"] = DEFAULT_AUTONOMY_MERGE
    review_gates: tuple[str, ...] = DEFAULT_AUTONOMY_REVIEW_GATES
    executor: str | None = None
    reviewers: tuple[ReviewerCommandConfig, ...] = ()
    budgets: AutonomyBudgetsConfig = AutonomyBudgetsConfig()
    notifications: AutonomyNotificationsConfig = AutonomyNotificationsConfig()
    ci_review: AutonomyCiReviewConfig = AutonomyCiReviewConfig()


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
    clean_code: CleanCodeConfig = CleanCodeConfig()
    autonomy: AutonomyConfig = AutonomyConfig()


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


def _require_repo_relative_path(value: object, field: str, source: str) -> str:
    raw = _require_non_empty_str(value, field, source)
    if raw.startswith("/") or raw.startswith("\\"):
        raise PolicyError(f"{source}: {field!r} must be a repo-relative path")
    norm = normalize_path(raw)
    if not norm or not norm.strip() or norm.startswith("/"):
        raise PolicyError(f"{source}: {field!r} must be a repo-relative path")
    if len(norm) >= 2 and norm[0].isalpha() and norm[1] == ":":
        raise PolicyError(f"{source}: {field!r} must not contain a drive letter")
    if ".." in norm.split("/"):
        raise PolicyError(f"{source}: {field!r} must not contain '..' segments")
    return norm


def _require_repo_relative_path_list(
    value: object,
    field: str,
    source: str,
) -> tuple[str, ...]:
    if not isinstance(value, list) or not value:
        raise PolicyError(f"{source}: {field!r} must be a non-empty list of paths")
    return tuple(
        _require_repo_relative_path(elem, f"{field}[{idx}]", source)
        for idx, elem in enumerate(value)
    )


def _parse_coverage_gate(value: object, source: str) -> CoverageGateConfig:
    if not isinstance(value, dict):
        raise PolicyError(f"{source}: 'clean_code.coverage' must be an object")

    unknown = sorted(set(value.keys()) - _COVERAGE_GATE_KEYS)
    if unknown:
        raise PolicyError(
            f"{source}: 'clean_code.coverage' has unknown key(s): {', '.join(unknown)}"
        )

    enabled = (
        _require_bool_field(value["enabled"], "clean_code.coverage.enabled", source)
        if "enabled" in value
        else False
    )

    if "min_percent" in value:
        raw_min = value["min_percent"]
        if isinstance(raw_min, bool) or not isinstance(raw_min, (int, float)):
            raise PolicyError(
                f"{source}: 'clean_code.coverage.min_percent' must be a number in (0, 100]"
            )
        min_percent = float(raw_min)
        if not math.isfinite(min_percent) or not (0 < min_percent <= 100):
            raise PolicyError(
                f"{source}: 'clean_code.coverage.min_percent' must be a finite number in (0, 100]"
            )
    else:
        min_percent = DEFAULT_COVERAGE_MIN_PERCENT

    cov_source = (
        _require_repo_relative_path_list(
            value["source"], "clean_code.coverage.source", source
        )
        if "source" in value
        else DEFAULT_COVERAGE_SOURCE
    )

    return CoverageGateConfig(
        enabled=enabled,
        min_percent=min_percent,
        source=cov_source,
    )


def _parse_vulture_gate(value: object, source: str) -> VultureGateConfig:
    if not isinstance(value, dict):
        raise PolicyError(f"{source}: 'clean_code.vulture' must be an object")

    unknown = sorted(set(value.keys()) - _VULTURE_GATE_KEYS)
    if unknown:
        raise PolicyError(
            f"{source}: 'clean_code.vulture' has unknown key(s): {', '.join(unknown)}"
        )

    enabled = (
        _require_bool_field(value["enabled"], "clean_code.vulture.enabled", source)
        if "enabled" in value
        else False
    )

    paths = (
        _require_repo_relative_path_list(
            value["paths"], "clean_code.vulture.paths", source
        )
        if "paths" in value
        else DEFAULT_VULTURE_PATHS
    )

    if "min_confidence" in value:
        min_confidence = value["min_confidence"]
        if not _is_strict_int(min_confidence) or not (0 <= min_confidence <= 100):
            raise PolicyError(
                f"{source}: 'clean_code.vulture.min_confidence' must be an integer in [0, 100]"
            )
    else:
        min_confidence = DEFAULT_VULTURE_MIN_CONFIDENCE

    whitelist = (
        _require_repo_relative_path(
            value["whitelist"], "clean_code.vulture.whitelist", source
        )
        if value.get("whitelist") is not None
        else None
    )

    return VultureGateConfig(
        enabled=enabled,
        paths=paths,
        min_confidence=min_confidence,
        whitelist=whitelist,
    )


def _parse_clean_code(value: object, source: str) -> CleanCodeConfig:
    if not isinstance(value, dict):
        raise PolicyError(f"{source}: 'clean_code' must be an object")

    unknown = sorted(set(value.keys()) - _CLEAN_CODE_KEYS)
    if unknown:
        raise PolicyError(
            f"{source}: 'clean_code' has unknown key(s): {', '.join(unknown)}"
        )

    coverage = (
        _parse_coverage_gate(value["coverage"], source)
        if "coverage" in value
        else CoverageGateConfig()
    )
    vulture = (
        _parse_vulture_gate(value["vulture"], source)
        if "vulture" in value
        else VultureGateConfig()
    )
    return CleanCodeConfig(coverage=coverage, vulture=vulture)


_BRANCH_FORBIDDEN_SUBSTRINGS = ("..", "^", "~", ":", "?", "*", "[", "\\", "//", "@{")


def _validate_branch_name(value: object, field: str, source: str) -> str:
    branch = _require_non_empty_str(value, field, source)
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in branch):
        raise PolicyError(f"{source}: {field!r} must not contain whitespace or control characters")
    if branch.startswith("/") or branch.endswith("/") or branch.startswith("-") or branch.startswith(".") or branch.endswith("."):
        raise PolicyError(f"{source}: {field!r} is not a valid branch name ({branch!r})")
    if branch.endswith(".lock") or any(seg.endswith(".lock") for seg in branch.split("/")):
        raise PolicyError(f"{source}: {field!r} must not end with '.lock' ({branch!r})")
    if any(tok in branch for tok in _BRANCH_FORBIDDEN_SUBSTRINGS):
        raise PolicyError(f"{source}: {field!r} contains forbidden git ref characters ({branch!r})")
    return branch


def _validate_branch_prefix(value: object, base: str, field: str, source: str) -> str:
    prefix = _require_non_empty_str(value, field, source)
    if not prefix.endswith("/") or prefix.startswith("/") or prefix == "/":
        raise PolicyError(
            f"{source}: {field!r} must be a non-empty ref prefix ending with '/' (got {prefix!r})"
        )
    _validate_branch_name(prefix[:-1], field, source)
    if prefix == f"{base}/" or base.startswith(prefix):
        raise PolicyError(
            f"{source}: {field!r} ({prefix!r}) conflicts with autonomy.base ({base!r})"
        )
    return prefix


def _validate_vendor_model(value: object, field: str, source: str) -> str:
    ident = _require_non_empty_str(value, field, source)
    if any(ch.isspace() for ch in ident):
        raise PolicyError(f"{source}: {field!r} must not contain whitespace ({ident!r})")
    if ident.count("/") != 1:
        raise PolicyError(f"{source}: {field!r} must be formatted as '<vendor>/<model>' (got {ident!r})")
    vendor, model = ident.split("/", 1)
    if not vendor or not model:
        raise PolicyError(f"{source}: {field!r} must be formatted as '<vendor>/<model>' (got {ident!r})")
    return ident


def _parse_autonomy_budgets(value: object, source: str) -> AutonomyBudgetsConfig:
    if not isinstance(value, dict):
        raise PolicyError(f"{source}: 'autonomy.budgets' must be an object")

    unknown = sorted(set(value.keys()) - _AUTONOMY_BUDGET_KEYS)
    if unknown:
        raise PolicyError(
            f"{source}: 'autonomy.budgets' has unknown key(s): {', '.join(unknown)}"
        )

    defaults = AutonomyBudgetsConfig()
    parsed: dict[str, int] = {}
    for key in _AUTONOMY_BUDGET_KEYS:
        if key not in value:
            parsed[key] = getattr(defaults, key)
            continue
        raw = value[key]
        if not _is_strict_int(raw) or raw < 1:
            raise PolicyError(f"{source}: 'autonomy.budgets.{key}' must be an integer >= 1")
        parsed[key] = raw
    return AutonomyBudgetsConfig(**parsed)


def _parse_autonomy_notifications(value: object, source: str) -> AutonomyNotificationsConfig:
    if not isinstance(value, dict):
        raise PolicyError(f"{source}: 'autonomy.notifications' must be an object")

    unknown = sorted(set(value.keys()) - _AUTONOMY_NOTIFICATION_KEYS)
    if unknown:
        raise PolicyError(
            f"{source}: 'autonomy.notifications' has unknown key(s): {', '.join(unknown)}"
        )

    pr_comment = (
        _require_bool_field(value["pr_comment"], "autonomy.notifications.pr_comment", source)
        if "pr_comment" in value
        else True
    )
    issue_on_stuck = (
        _require_bool_field(
            value["issue_on_stuck"], "autonomy.notifications.issue_on_stuck", source
        )
        if "issue_on_stuck" in value
        else True
    )
    return AutonomyNotificationsConfig(pr_comment=pr_comment, issue_on_stuck=issue_on_stuck)


def _parse_autonomy_reviewers(
    value: object,
    source: str,
) -> tuple[ReviewerCommandConfig, ...]:
    if not isinstance(value, dict):
        raise PolicyError(f"{source}: 'autonomy.reviewers' must be an object")

    reviewers: list[ReviewerCommandConfig] = []
    for raw_id, raw_argv in value.items():
        reviewer_id = _validate_vendor_model(raw_id, f"autonomy.reviewers[{raw_id!r}]", source)
        argv = _require_str_list(raw_argv, f"autonomy.reviewers.{reviewer_id}", source)
        if not argv:
            raise PolicyError(
                f"{source}: 'autonomy.reviewers.{reviewer_id}' must be a non-empty command list"
            )
        reviewers.append(ReviewerCommandConfig(id=reviewer_id, argv=argv))
    return tuple(reviewers)


def _parse_ci_reviewer_spec(
    raw_id: object,
    raw_spec: object,
    source: str,
) -> CiReviewerSpec:
    reviewer_id = _validate_vendor_model(
        raw_id, f"autonomy.ci_review.reviewers[{raw_id!r}]", source
    )
    field_prefix = f"autonomy.ci_review.reviewers.{reviewer_id}"
    if not isinstance(raw_spec, dict):
        raise PolicyError(f"{source}: {field_prefix!r} must be an object")
    unknown = sorted(set(raw_spec.keys()) - _CI_REVIEWER_KEYS)
    if unknown:
        raise PolicyError(
            f"{source}: {field_prefix!r} has unknown key(s): {', '.join(unknown)}"
        )

    provider = raw_spec.get("provider")
    if not isinstance(provider, str) or provider not in _CI_REVIEW_PROVIDERS:
        raise PolicyError(
            f"{source}: '{field_prefix}.provider' must be one of "
            "'openai_compat', 'anthropic', or 'google'"
        )

    model = _require_non_empty_str(
        raw_spec.get("model"), f"{field_prefix}.model", source
    )
    if any(ch.isspace() for ch in model):
        raise PolicyError(
            f"{source}: '{field_prefix}.model' must not contain whitespace ({model!r})"
        )

    raw_base_url = raw_spec.get("base_url")
    if raw_base_url is None:
        base_url: str | None = None
    else:
        base_url = _require_non_empty_str(
            raw_base_url, f"{field_prefix}.base_url", source
        )
        if (
            not base_url.startswith("https://")
            or len(base_url) <= len("https://")
            or any(ch.isspace() for ch in base_url)
        ):
            raise PolicyError(
                f"{source}: '{field_prefix}.base_url' must be an https:// URL without whitespace"
            )

    if "api_key_env" in raw_spec and raw_spec["api_key_env"] is not None:
        api_key_env = _require_non_empty_str(
            raw_spec["api_key_env"], f"{field_prefix}.api_key_env", source
        )
        if _ENV_VAR_RE.match(api_key_env) is None:
            raise PolicyError(
                f"{source}: '{field_prefix}.api_key_env' must match ^[A-Z][A-Z0-9_]*$ ({api_key_env!r})"
            )
    elif "api_key_env" in raw_spec:
        raise PolicyError(
            f"{source}: '{field_prefix}.api_key_env' must match ^[A-Z][A-Z0-9_]*$"
        )
    else:
        api_key_env = DEFAULT_CI_REVIEW_API_KEY_ENV

    return CiReviewerSpec(
        id=reviewer_id,
        provider=provider,  # type: ignore[arg-type]
        model=model,
        base_url=base_url,
        api_key_env=api_key_env,
    )


def _parse_autonomy_ci_review(
    value: object,
    source: str,
) -> AutonomyCiReviewConfig:
    if not isinstance(value, dict):
        raise PolicyError(f"{source}: 'autonomy.ci_review' must be an object")

    unknown = sorted(set(value.keys()) - _AUTONOMY_CI_REVIEW_KEYS)
    if unknown:
        raise PolicyError(
            f"{source}: 'autonomy.ci_review' has unknown key(s): {', '.join(unknown)}"
        )

    if "reviewers" in value:
        raw_reviewers = value["reviewers"]
        if not isinstance(raw_reviewers, dict):
            raise PolicyError(
                f"{source}: 'autonomy.ci_review.reviewers' must be an object"
            )
        reviewers = tuple(
            _parse_ci_reviewer_spec(raw_id, raw_spec, source)
            for raw_id, raw_spec in raw_reviewers.items()
        )
    else:
        reviewers = ()

    defaults = AutonomyCiReviewConfig()
    int_fields = (
        "max_diff_bytes",
        "max_output_tokens",
        "timeout_seconds",
        "max_reviews_per_pr",
    )
    parsed_ints: dict[str, int] = {}
    for key in int_fields:
        if key not in value:
            parsed_ints[key] = getattr(defaults, key)
            continue
        raw_val = value[key]
        if not _is_strict_int(raw_val) or raw_val < 1:
            raise PolicyError(
                f"{source}: 'autonomy.ci_review.{key}' must be an integer >= 1"
            )
        parsed_ints[key] = raw_val

    return AutonomyCiReviewConfig(
        reviewers=reviewers,
        **parsed_ints,
    )


def _parse_autonomy(value: object, source: str) -> AutonomyConfig:
    if not isinstance(value, dict):
        raise PolicyError(f"{source}: 'autonomy' must be an object")

    unknown = sorted(set(value.keys()) - _AUTONOMY_KEYS)
    if unknown:
        raise PolicyError(f"{source}: 'autonomy' has unknown key(s): {', '.join(unknown)}")

    enabled = (
        _require_bool_field(value["enabled"], "autonomy.enabled", source)
        if "enabled" in value
        else False
    )
    base = (
        _validate_branch_name(value["base"], "autonomy.base", source)
        if "base" in value
        else DEFAULT_AUTONOMY_BASE
    )
    branch_prefix = (
        _validate_branch_prefix(value["branch_prefix"], base, "autonomy.branch_prefix", source)
        if "branch_prefix" in value
        else DEFAULT_AUTONOMY_BRANCH_PREFIX
    )
    backlog = (
        _require_repo_relative_path(value["backlog"], "autonomy.backlog", source)
        if "backlog" in value
        else DEFAULT_AUTONOMY_BACKLOG
    )

    if "merge" in value:
        raw_merge = value["merge"]
        if not isinstance(raw_merge, str) or raw_merge not in _AUTONOMY_MERGE_MODES:
            raise PolicyError(f"{source}: 'autonomy.merge' must be 'manual' or 'auto'")
        merge: Literal["manual", "auto"] = raw_merge  # type: ignore[assignment]
    else:
        merge = DEFAULT_AUTONOMY_MERGE

    if "review_gates" in value:
        gates = _require_str_list(value["review_gates"], "autonomy.review_gates", source)
        if not gates:
            raise PolicyError(f"{source}: 'autonomy.review_gates' must not be empty")
        seen_gates: set[str] = set()
        for idx, gate in enumerate(gates):
            if gate not in _AUTONOMY_REVIEW_GATES:
                raise PolicyError(
                    f"{source}: 'autonomy.review_gates'[{idx}] must be 'local' or 'ci' (got {gate!r})"
                )
            if gate in seen_gates:
                raise PolicyError(
                    f"{source}: 'autonomy.review_gates' contains duplicate entry {gate!r}"
                )
            seen_gates.add(gate)
        review_gates = gates
    else:
        review_gates = DEFAULT_AUTONOMY_REVIEW_GATES

    executor = (
        _validate_vendor_model(value["executor"], "autonomy.executor", source)
        if value.get("executor") is not None
        else None
    )
    reviewers = (
        _parse_autonomy_reviewers(value["reviewers"], source)
        if "reviewers" in value
        else ()
    )
    budgets = (
        _parse_autonomy_budgets(value["budgets"], source)
        if "budgets" in value
        else AutonomyBudgetsConfig()
    )
    notifications = (
        _parse_autonomy_notifications(value["notifications"], source)
        if "notifications" in value
        else AutonomyNotificationsConfig()
    )
    ci_review = (
        _parse_autonomy_ci_review(value["ci_review"], source)
        if "ci_review" in value
        else AutonomyCiReviewConfig()
    )

    return AutonomyConfig(
        enabled=enabled,
        base=base,
        branch_prefix=branch_prefix,
        backlog=backlog,
        merge=merge,
        review_gates=review_gates,
        executor=executor,
        reviewers=reviewers,
        budgets=budgets,
        notifications=notifications,
        ci_review=ci_review,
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
    clean_code = (
        _parse_clean_code(data["clean_code"], source)
        if "clean_code" in data
        else CleanCodeConfig()
    )
    autonomy = (
        _parse_autonomy(data["autonomy"], source)
        if "autonomy" in data
        else AutonomyConfig()
    )
    whitelist = clean_code.vulture.whitelist
    if whitelist and all(normalize_path(p) != whitelist for p in protected_files):
        protected_files = (*protected_files, whitelist)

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
        clean_code=clean_code,
        autonomy=autonomy,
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
