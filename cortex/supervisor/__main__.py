"""Точка входа автономного надзора Cortex: `python -m cortex.supervisor [--once|--reset-halt]` (ADR-030)."""
from __future__ import annotations

import sys

from .runner import cli_main


if __name__ == "__main__":
    sys.exit(cli_main())
