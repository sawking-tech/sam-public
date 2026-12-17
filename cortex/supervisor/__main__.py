"""Точка входа автономного надзора Cortex: `python -m cortex.supervisor [--once|--reset-halt]` (ADR-030)."""
from __future__ import annotations

import sys
from pathlib import Path

from dotenv import load_dotenv

# Ключи поставщиков лежат в .env репозитория, как у шлюза (gateway/main.py): без них RecoveryAgent не находил модель
# («Missing credentials») и надзор мог только поднять HALTED, а не чинить
REPO_ENV = Path(__file__).resolve().parents[2] / ".env"
load_dotenv(REPO_ENV)

from .runner import cli_main  # noqa: E402  (импорт после загрузки .env: модули читают окружение при импорте)


if __name__ == "__main__":
    sys.exit(cli_main())
