"""Полный ротируемый лог внешнего Супервизора (`logs/supervisor.log`).

Пишет подробную хронологию: старт и восстановление состояния после рестарта,
активные и выключенные фичефлагами плагины, смену статусов, попытки подъёма,
переходы в `helpless`, периодические пинги Cortex и аномалии периметра.
Вывод команд и ошибки прогоняются через `scrub_log_text`, чтобы в лог не утекли секреты.
"""
from __future__ import annotations

import logging
import os
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from common.env import env_float
from common.log_tail import LOGS_DIR, scrub_log_text

SUPERVISOR_LOG_NAME = "supervisor.log"
SUPERVISOR_LOG_ENV = "SAM_SUPERVISOR_LOG"
LOG_MAX_BYTES = 10 * 1024 * 1024  # 10 МБ на файл лога Супервизора
LOG_BACKUP_COUNT = 3
HEARTBEAT_LOG_S = env_float("SAM_SUPERVISOR_HEARTBEAT_LOG_S", 300.0)
_LOG_FORMAT = "%(asctime)s [%(levelname)s] [supervisor] %(message)s"
_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"


def default_log_path(logs_dir: Path | None = None) -> Path:
    """Путь к полному логу Супервизора (`SAM_SUPERVISOR_LOG` или `<logs_dir>/supervisor.log`)."""
    raw = os.getenv(SUPERVISOR_LOG_ENV, "").strip()
    if raw and logs_dir is None:
        return Path(raw)
    base = Path(logs_dir) if logs_dir is not None else LOGS_DIR
    return base / SUPERVISOR_LOG_NAME


def scrub_note(text: str, limit: int = 400) -> str:
    """Убрать секреты и переводы строк из вывода команды/ошибки перед записью в лог."""
    if not text:
        return ""
    cleaned = scrub_log_text(str(text)).replace("\r", " ").replace("\n", " | ").strip()
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(0, limit - 3)] + "..."


def setup_supervisor_logger(
    log_path: Path | None = None,
    *,
    stream: bool = True,
    name: str = "sam.supervisor",
    level: int = logging.INFO,
) -> logging.Logger:
    """Настроить и вернуть logger Супервизора без дублирования хендлеров."""
    target = default_log_path() if log_path is None else Path(log_path)
    target.parent.mkdir(parents=True, exist_ok=True)

    logger = logging.getLogger(name)
    logger.setLevel(level)
    logger.propagate = False

    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass

    formatter = logging.Formatter(_LOG_FORMAT, datefmt=_DATE_FORMAT)
    file_handler = RotatingFileHandler(
        target,
        maxBytes=LOG_MAX_BYTES,
        backupCount=LOG_BACKUP_COUNT,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)
    logger.addHandler(file_handler)

    if stream:
        stream_handler = logging.StreamHandler(sys.stdout)
        stream_handler.setFormatter(formatter)
        logger.addHandler(stream_handler)

    return logger
