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
from pathlib import Path

from common.env import env_float
from common.log_tail import LOGS_DIR, scrub_log_text
from common.logging import DEFAULT_BACKUP_COUNT, DEFAULT_MAX_BYTES, LogConfig, configure_logging

SUPERVISOR_LOG_NAME = "supervisor.log"
SUPERVISOR_LOG_ENV = "SAM_SUPERVISOR_LOG"
LOG_MAX_BYTES = DEFAULT_MAX_BYTES
LOG_BACKUP_COUNT = DEFAULT_BACKUP_COUNT
HEARTBEAT_LOG_S = env_float("SAM_SUPERVISOR_HEARTBEAT_LOG_S", 300.0)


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
    """Настроить и вернуть logger Супервизора в едином формате без дублирования хендлеров."""
    target = default_log_path() if log_path is None else Path(log_path)
    cfg = LogConfig.from_env(
        "supervisor",
        log_file=target,
        stream=stream,
        level=level,
        max_bytes=LOG_MAX_BYTES,
        backup_count=LOG_BACKUP_COUNT,
        logger_name=name,
    )
    return configure_logging(cfg, stream_target=sys.stdout if stream else None)
