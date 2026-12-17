"""Module entrypoint for `python -m dot_bridge` (public edition)."""

from __future__ import annotations

import sys

from .public_cli import main

if __name__ == "__main__":
    sys.exit(main())
