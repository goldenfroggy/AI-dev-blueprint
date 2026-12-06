"""Python stack verification checks."""

from __future__ import annotations

from typing import TYPE_CHECKING

from ai_guard.stacks import Check

if TYPE_CHECKING:
    from ai_guard.core.policy import CleanCodeConfig

CHECKS: list[Check] = [
    Check("ruff-lint", ["uv", "run", "ruff", "check", "."], fast=True),
    Check("ruff-format", ["uv", "run", "ruff", "format", "--check", "."], fast=True),
    Check("import-linter", ["uv", "run", "lint-imports"], fast=True),
    Check("pyright", ["uv", "run", "pyright"], fast=False),
    Check("pytest", ["uv", "run", "pytest", "-q"], fast=False),
]


def build_python_checks(clean_code: CleanCodeConfig | None = None) -> list[Check]:
    """Build Python stack checks, applying optional clean-code coverage and vulture gates."""
    if clean_code is None or (
        not clean_code.coverage.enabled and not clean_code.vulture.enabled
    ):
        return list(CHECKS)

    checks: list[Check] = []
    for check in CHECKS:
        if check.name == "pytest" and clean_code.coverage.enabled:
            cov = clean_code.coverage
            checks.append(
                Check(
                    "pytest-cov",
                    [
                        "uv",
                        "run",
                        "pytest",
                        "-q",
                        *[f"--cov={src}" for src in cov.source],
                        "--cov-report=term-missing",
                        f"--cov-fail-under={cov.min_percent:g}",
                    ],
                    fast=False,
                )
            )
        else:
            checks.append(check)

    if clean_code.vulture.enabled:
        vul = clean_code.vulture
        argv = ["uv", "run", "vulture", *vul.paths]
        if vul.whitelist:
            argv.append(vul.whitelist)
        argv.extend(["--min-confidence", str(vul.min_confidence)])
        checks.append(Check("vulture", argv, fast=False))

    return checks
