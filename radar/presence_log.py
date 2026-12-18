"""Лог радара (SAM-105): события и сбои одной строкой в файл с ротацией, чтобы по нему можно было разобрать, что случилось.

Пишутся: маршруты и приход людей, ручные вероятности, зоны, медленные тики, упавший тик, ошибки страницы. Файл и уровень -
SAM_RADAR_LOG_FILE и SAM_RADAR_LOG_LEVEL. Настраивается сервисом один раз; библиотечный код только берёт логгер `sam.radar`.
"""
from __future__ import annotations

import logging
import os
from logging.handlers import RotatingFileHandler
from pathlib import Path

from common.logging import LogConfig, configure_logging

FILE_ENV = "SAM_RADAR_LOG_FILE"
DEFAULT_FILE = "logs/radar-events.log"
LEVEL_ENV = "SAM_RADAR_LOG_LEVEL"
DEFAULT_LEVEL = "INFO"
MAX_BYTES = 1_000_000          # файл до мегабайта, три прошлых хранятся: радар живёт неделями
BACKUPS = 3


def setup(environ=os.environ) -> logging.Logger:
    """Обработчик файла на логгере `sam.radar` в едином формате; повторный вызов не плодит обработчики."""
    path = Path(environ.get(FILE_ENV) or DEFAULT_FILE)
    resolved = path.resolve()
    logger = logging.getLogger("sam.radar")
    level = environ.get(LEVEL_ENV)
    if any(
        isinstance(h, RotatingFileHandler) and Path(h.baseFilename) == resolved
        or any(isinstance(ih, RotatingFileHandler) and Path(ih.baseFilename) == resolved for ih in getattr(h, "inner_handlers", ()))
        for h in logger.handlers
    ):
        cfg = LogConfig.from_env("radar", environ=environ, level=level, logger_name="sam.radar")
        logger.setLevel(getattr(logging, cfg.level, logging.INFO))
        return logger
    cfg = LogConfig.from_env(
        "radar",
        environ=environ,
        log_file=path,
        stream=False,
        level=level,
        max_bytes=MAX_BYTES,
        backup_count=BACKUPS,
        logger_name="sam.radar",
        propagate=True,
    )
    return configure_logging(cfg)
