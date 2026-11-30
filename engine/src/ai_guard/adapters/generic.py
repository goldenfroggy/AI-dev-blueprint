"""Generic floor-only adapter (generates no harness files or hooks)."""

from __future__ import annotations

from typing import Any

from ai_guard.core.events import Decision, Event
from ai_guard.core.policy import Policy


class GenericAdapter:
    """Fallback adapter for harnesses without native hook integration."""

    name = "generic"

    def parse(self, event: str, payload: dict[str, Any]) -> Event | None:
        del event, payload
        return None

    def render(self, kind: str, decision: Decision) -> str:
        del kind, decision
        return ""

    def files(self, policy: Policy) -> dict[str, str]:
        del policy
        return {}

    def owned_paths(self) -> tuple[str, ...]:
        return ()
