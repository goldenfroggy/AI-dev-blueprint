"""Stack registry and shared Check definition."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ai_guard.core.policy import CleanCodeConfig


@dataclass(frozen=True, slots=True)
class Check:
    """Definition of a single stack verification command."""

    name: str
    argv: list[str]
    fast: bool
    runtime: bool = False


from ai_guard.stacks.csharp import CHECKS as CSHARP_CHECKS
from ai_guard.stacks.media import CHECKS as MEDIA_CHECKS
from ai_guard.stacks.python import CHECKS as PYTHON_CHECKS
from ai_guard.stacks.python import build_python_checks
from ai_guard.stacks.typescript import CHECKS as TYPESCRIPT_CHECKS

STACK_REGISTRY: dict[str, list[Check]] = {
    "python": PYTHON_CHECKS,
    "typescript": TYPESCRIPT_CHECKS,
    "csharp": CSHARP_CHECKS,
    "media": MEDIA_CHECKS,
}
KNOWN_STACKS: frozenset[str] = frozenset(STACK_REGISTRY)


def get_stack_checks(
    stacks: Sequence[str],
    *,
    fast_only: bool = False,
    include_runtime: bool = False,
    clean_code: CleanCodeConfig | None = None,
) -> tuple[Check, ...]:
    """Return ordered checks for the enabled stacks."""
    selected: list[Check] = []
    for stack in stacks:
        if stack not in STACK_REGISTRY:
            raise KeyError(f"Unknown stack: {stack!r}")
        stack_checks = (
            build_python_checks(clean_code)
            if stack == "python"
            else STACK_REGISTRY[stack]
        )
        for check in stack_checks:
            if check.runtime and not include_runtime:
                continue
            if fast_only and not check.fast:
                continue
            selected.append(check)
    return tuple(selected)
