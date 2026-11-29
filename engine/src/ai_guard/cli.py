"""CLI entrypoint for ai-guard."""

from __future__ import annotations

import argparse
from collections.abc import Sequence

from ai_guard import __version__


def main(argv: Sequence[str] | None = None) -> int:
    """Run the ai-guard CLI."""
    parser = argparse.ArgumentParser(prog="ai-guard")
    parser.add_argument(
        "--version",
        action="version",
        version=f"ai-guard {__version__}",
    )
    parser.parse_args(argv)
    return 0
