"""TypeScript stack verification checks."""

from __future__ import annotations

from ai_guard.stacks import Check

CHECKS: list[Check] = [
    Check("biome-check", ["npm", "exec", "--no", "--", "biome", "check", "."], fast=True),
    Check(
        "depcruise",
        ["npm", "exec", "--no", "--", "depcruise", "src", "--config", ".dependency-cruiser.cjs"],
        fast=True,
    ),
    Check("tsc", ["npm", "exec", "--no", "--", "tsc", "--noEmit"], fast=False),
    Check("vitest", ["npm", "exec", "--no", "--", "vitest", "run"], fast=False),
]
