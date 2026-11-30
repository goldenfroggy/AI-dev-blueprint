"""Adapter registry and lookup helpers."""

from __future__ import annotations

from collections.abc import Sequence

from ai_guard.adapters.antigravity import AntigravityAdapter
from ai_guard.adapters.base import Adapter
from ai_guard.adapters.claude import ClaudeAdapter
from ai_guard.adapters.generic import GenericAdapter

ADAPTER_REGISTRY: dict[str, Adapter] = {
    "generic": GenericAdapter(),
    "claude": ClaudeAdapter(),
    "antigravity": AntigravityAdapter(),
}
KNOWN_HARNESSES: frozenset[str] = frozenset(ADAPTER_REGISTRY)


def get_adapter(name: str) -> Adapter:
    """Return the registered adapter for name or raise KeyError."""
    if name not in ADAPTER_REGISTRY:
        raise KeyError(f"Unknown harness adapter: {name!r}")
    return ADAPTER_REGISTRY[name]


def enabled_owned_paths(harnesses: Sequence[str]) -> tuple[str, ...]:
    """Return deduplicated owned_paths across all enabled harnesses in order."""
    ordered: list[str] = []
    seen: set[str] = set()
    for harness in harnesses:
        adapter = ADAPTER_REGISTRY.get(harness)
        if adapter is None:
            continue
        for path in adapter.owned_paths():
            if path not in seen:
                ordered.append(path)
                seen.add(path)
    return tuple(ordered)
