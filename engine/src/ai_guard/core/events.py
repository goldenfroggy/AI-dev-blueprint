"""Canonical hook event and rule decision types."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

EventKind = Literal["PreEdit", "PostEdit", "PreShell", "Stop"]
DecisionAction = Literal["neutral", "allow", "deny", "ask"]


@dataclass(frozen=True, slots=True)
class Event:
    """Normalized harness hook event."""

    kind: EventKind
    repo_root: str
    paths: tuple[str, ...] = ()
    command: str | None = None
    loop_guard: bool = False


@dataclass(frozen=True, slots=True)
class Decision:
    """Rule engine decision returned to a harness adapter."""

    action: DecisionAction
    reason: str = ""
