"""Python stack verification checks."""

from __future__ import annotations

from ai_guard.stacks import Check

CHECKS: list[Check] = [
    Check("ruff-lint", ["uv", "run", "ruff", "check", "."], fast=True),
    Check("ruff-format", ["uv", "run", "ruff", "format", "--check", "."], fast=True),
    Check("import-linter", ["uv", "run", "lint-imports"], fast=True),
    Check("pyright", ["uv", "run", "pyright"], fast=False),
    Check("pytest", ["uv", "run", "pytest", "-q"], fast=False),
]
