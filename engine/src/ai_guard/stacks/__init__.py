"""Stack registry and shared Check definition."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class Check:
    """Definition of a single stack verification command."""

    name: str
    argv: list[str]
    fast: bool


from ai_guard.stacks.python import CHECKS as PYTHON_CHECKS
from ai_guard.stacks.typescript import CHECKS as TYPESCRIPT_CHECKS

STACK_REGISTRY: dict[str, list[Check]] = {
    "python": PYTHON_CHECKS,
    "typescript": TYPESCRIPT_CHECKS,
}
KNOWN_STACKS: frozenset[str] = frozenset(STACK_REGISTRY)


def get_stack_checks(
    stacks: Sequence[str],
    *,
    fast_only: bool = False,
) -> tuple[Check, ...]:
    """Return ordered checks for the enabled stacks."""
    selected: list[Check] = []
    for stack in stacks:
        if stack not in STACK_REGISTRY:
            raise KeyError(f"Unknown stack: {stack!r}")
        for check in STACK_REGISTRY[stack]:
            if fast_only and not check.fast:
                continue
            selected.append(check)
    return tuple(selected)
