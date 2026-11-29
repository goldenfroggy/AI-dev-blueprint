"""Entrypoint for `python -m ai_guard`."""

import sys

from ai_guard.cli import main

if __name__ == "__main__":
    sys.exit(main())
