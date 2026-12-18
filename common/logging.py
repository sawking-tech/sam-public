"""Единый корень логирования (DI + композиция) для всех сервисов SAM.

Чистый leaf-модуль без зависимостей на пакеты выше `common/`:
- канонический формат: `YYYY-MM-DD HH:MM:SS [LEVEL] [service] message [k=v ...]` (или `json`);
- единый набор переменных окружения: `SAM_LOG_LEVEL`, `SAM_LOG_LEVEL_<SERVICE>`,
  `SAM_LOG_FORMAT`, `SAM_LOG_MAX_BYTES`, `SAM_LOG_BACKUP_COUNT`;
- композиционная обёртка `SamLogger` с иммутабельным контекстом `.bind(**fields)`;
- идемпотентная сборка обработчиков `configure_logging(config, ...)`;
- обязательная маскировка секретов на уровне форматтера через `common.log_tail.scrub_log_text`.
"""
from __future__ import annotations

import atexit
import copy
import json
import logging
import os
import re
import sys
import threading
import time
import weakref
from collections import OrderedDict
from contextlib import contextmanager
from contextvars import ContextVar, Token
from dataclasses import dataclass
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from common.env import env_bool, env_float, env_int
from common.log_tail import repeat_signature, scrub_log_text

LOG_LEVEL_ENV = "SAM_LOG_LEVEL"
LOG_FORMAT_ENV = "SAM_LOG_FORMAT"
LOG_FILE_FORMAT_ENV = "SAM_LOG_FILE_FORMAT"
LOG_MAX_BYTES_ENV = "SAM_LOG_MAX_BYTES"
LOG_BACKUP_COUNT_ENV = "SAM_LOG_BACKUP_COUNT"
LOG_DEDUP_ENV = "SAM_LOG_DEDUP"
LOG_DEDUP_MAX_KEYS_ENV = "SAM_LOG_DEDUP_MAX_KEYS"
LOG_DEDUP_FLUSH_S_ENV = "SAM_LOG_DEDUP_FLUSH_S"
LOG_DEDUP_IDLE_S_ENV = "SAM_LOG_IDLE_S"
LOG_ROLLUP_TAIL_ENV = "SAM_LOG_ROLLUP_TAIL"
LOG_ROLLUP_INFO_S_ENV = "SAM_LOG_ROLLUP_INFO_S"
LOG_ROLLUP_WARN_S_ENV = "SAM_LOG_ROLLUP_WARN_S"

DEFAULT_LEVEL = "INFO"
DEFAULT_FORMAT = "text"
DEFAULT_FILE_FORMAT = "json"
DEFAULT_MAX_BYTES = 10 * 1024 * 1024  # 10 МБ на файл лога сервиса
DEFAULT_BACKUP_COUNT = 3
DEFAULT_DEDUP = True
DEFAULT_DEDUP_MAX_KEYS = 256
DEFAULT_DEDUP_FLUSH_S = 300.0
DEFAULT_DEDUP_IDLE_S = 2.0
DEFAULT_ROLLUP_TAIL_ENTRIES = 64
DEFAULT_ROLLUP_MAX_TAIL_BYTES = 32 * 1024
DEFAULT_ROLLUP_INFO_BUCKET_S = 3600.0
DEFAULT_ROLLUP_WARN_BUCKET_S = 60.0
DEFAULT_ROLLUP_SYNC_S = 0.25
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"

CORE_FIELDS: tuple[str, ...] = ("ts", "level", "service", "message")
VALID_FORMATS: tuple[str, ...] = ("text", "json")
_REPEAT_FIELD_KEYS: frozenset[str] = frozenset({
    "repeat_count",
    "repeat_first_ts",
    "repeat_last_ts",
    "repeat_rate_s",
})
_VOLATILE_DEDUP_FIELD_KEYS: frozenset[str] = _REPEAT_FIELD_KEYS | frozenset({"correlation_id"})
_CORRELATION_ID: ContextVar[str | None] = ContextVar("sam_correlation_id", default=None)
_LEVEL_ALIASES: dict[str, str] = {
    "DEBUG": "DEBUG",
    "INFO": "INFO",
    "WARN": "WARNING",
    "WARNING": "WARNING",
    "ERROR": "ERROR",
    "ERR": "ERROR",
    "CRITICAL": "CRITICAL",
    "FATAL": "CRITICAL",
}
_SAFE_SERVICE_RE = re.compile(r"[^a-z0-9_-]+")
_CANONICAL_TEXT_RE = re.compile(
    r"^(?P<ts>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\s+"
    r"\[(?P<level>[A-Z]+)\]\s+"
    r"\[(?P<service>[a-z0-9_-]+)\]\s+"
    r"(?P<rest>.*)$"
)
_KV_TOKEN_RE = re.compile(r'^(?P<key>[A-Za-z_][A-Za-z0-9_.-]*)=(?P<val>"(?:\\.|[^"])*"|\S+)$')


def normalize_service(service: str) -> str:
    """Привести имя сервиса к единому канону нижнего регистра."""
    cleaned = _SAFE_SERVICE_RE.sub("-", (service or "").strip().lower()).strip("-")
    return cleaned or "sam"


def normalize_level(level: str | int | None, default: str = DEFAULT_LEVEL) -> str:
    """Нормализовать строковый или числовой уровень логирования."""
    if isinstance(level, int):
        name = logging.getLevelName(level)
        if isinstance(name, str) and name in _LEVEL_ALIASES:
            return _LEVEL_ALIASES[name]
        return default
    raw = str(level or "").strip().upper()
    return _LEVEL_ALIASES.get(raw, default)


def _normalize_format(fmt: str | None, *, default: str = DEFAULT_FORMAT) -> str:
    raw = str(fmt or "").strip().lower()
    return raw if raw in VALID_FORMATS else default


def _level_from_str(level_name: str) -> int:
    return getattr(logging, normalize_level(level_name), logging.INFO)


def get_correlation_id() -> str | None:
    """Вернуть текущий correlation_id из ContextVar (или None)."""
    return _CORRELATION_ID.get()


def set_correlation_id(value: str | None) -> Token[str | None]:
    """Установить correlation_id в текущем async/thread контексте и вернуть токен сброса."""
    cleaned = str(value).strip() if value is not None else ""
    return _CORRELATION_ID.set(cleaned or None)


def reset_correlation_id(token: Token[str | None]) -> None:
    """Восстановить предыдущий correlation_id по токену ContextVar."""
    _CORRELATION_ID.reset(token)


@contextmanager
def correlation_context(value: str | None):
    """Контекст-менеджер привязки сквозного `correlation_id` ко всем логам запроса/задачи."""
    tok = set_correlation_id(value)
    try:
        yield _CORRELATION_ID.get()
    finally:
        reset_correlation_id(tok)


def format_repeat_rate(count: int, duration_s: float) -> str:
    """Форматировать частоту повторов для текстового бейджа (`N/s` или `N/m`)."""
    if count <= 0 or duration_s < 1.0:
        return ""
    rate = count / duration_s
    if rate >= 10.0:
        return f"{round(rate)}/s"
    if rate >= 1.0:
        return f"{rate:.1f}/s"
    return f"{rate * 60.0:.1f}/m"


@dataclass(frozen=True)
class LogConfig:
    """Иммутабельная конфигурация логгера сервиса."""

    service: str
    level: str = DEFAULT_LEVEL
    fmt: str = DEFAULT_FORMAT
    file_fmt: str | None = None
    log_file: Path | None = None
    stream: bool = True
    max_bytes: int = DEFAULT_MAX_BYTES
    backup_count: int = DEFAULT_BACKUP_COUNT
    scrub_secrets: bool = True
    logger_name: str | None = None
    propagate: bool = False
    dedup: bool = DEFAULT_DEDUP
    dedup_max_keys: int = DEFAULT_DEDUP_MAX_KEYS
    dedup_flush_s: float = DEFAULT_DEDUP_FLUSH_S
    dedup_idle_s: float = DEFAULT_DEDUP_IDLE_S
    dedup_tail_entries: int = DEFAULT_ROLLUP_TAIL_ENTRIES
    dedup_info_bucket_s: float = DEFAULT_ROLLUP_INFO_BUCKET_S
    dedup_warn_bucket_s: float = DEFAULT_ROLLUP_WARN_BUCKET_S
    dedup_sync_s: float = DEFAULT_ROLLUP_SYNC_S

    @classmethod
    def from_env(
        cls,
        service: str,
        *,
        environ: Mapping[str, str] | None = None,
        log_file: Path | None = None,
        stream: bool = True,
        level: str | int | None = None,
        fmt: str | None = None,
        file_fmt: str | None = None,
        max_bytes: int | None = None,
        backup_count: int | None = None,
        scrub_secrets: bool = True,
        logger_name: str | None = None,
        propagate: bool = False,
        dedup: bool | None = None,
        dedup_max_keys: int | None = None,
        dedup_flush_s: float | None = None,
        dedup_idle_s: float | None = None,
        dedup_tail_entries: int | None = None,
        dedup_info_bucket_s: float | None = None,
        dedup_warn_bucket_s: float | None = None,
        dedup_sync_s: float | None = None,
    ) -> LogConfig:
        """Собрать конфигурацию из env (`SAM_LOG_*`) и явных переопределений."""
        env = os.environ if environ is None else environ
        svc = normalize_service(service)
        svc_env = svc.upper().replace("-", "_")

        if level is not None:
            resolved_level = normalize_level(level)
        else:
            raw_lvl = env.get(f"{LOG_LEVEL_ENV}_{svc_env}") or env.get(LOG_LEVEL_ENV)
            resolved_level = normalize_level(raw_lvl, DEFAULT_LEVEL)

        env_fmt = env.get(LOG_FORMAT_ENV)
        explicit_fmt_set = fmt is not None or bool(str(env_fmt or "").strip())
        resolved_fmt = _normalize_format(fmt if fmt is not None else env_fmt, default=DEFAULT_FORMAT)

        env_file_fmt = env.get(LOG_FILE_FORMAT_ENV)
        if file_fmt is not None or bool(str(env_file_fmt or "").strip()):
            resolved_file_fmt = _normalize_format(
                file_fmt if file_fmt is not None else env_file_fmt,
                default=DEFAULT_FILE_FORMAT,
            )
        elif explicit_fmt_set:
            resolved_file_fmt = resolved_fmt
        else:
            resolved_file_fmt = DEFAULT_FILE_FORMAT

        resolved_max_bytes = (
            max(0, int(max_bytes))
            if max_bytes is not None
            else max(0, env_int(LOG_MAX_BYTES_ENV, DEFAULT_MAX_BYTES, environ=env))
        )
        resolved_backups = (
            max(0, int(backup_count))
            if backup_count is not None
            else max(0, env_int(LOG_BACKUP_COUNT_ENV, DEFAULT_BACKUP_COUNT, environ=env))
        )
        resolved_dedup = (
            bool(dedup)
            if dedup is not None
            else env_bool(LOG_DEDUP_ENV, DEFAULT_DEDUP, environ=env)
        )
        resolved_max_keys = (
            max(1, int(dedup_max_keys))
            if dedup_max_keys is not None
            else max(1, env_int(LOG_DEDUP_MAX_KEYS_ENV, DEFAULT_DEDUP_MAX_KEYS, environ=env))
        )
        resolved_flush_s = (
            max(0.5, float(dedup_flush_s))
            if dedup_flush_s is not None
            else max(0.5, env_float(LOG_DEDUP_FLUSH_S_ENV, DEFAULT_DEDUP_FLUSH_S, environ=env))
        )
        resolved_idle_s = (
            max(0.1, float(dedup_idle_s))
            if dedup_idle_s is not None
            else max(0.1, env_float(LOG_DEDUP_IDLE_S_ENV, DEFAULT_DEDUP_IDLE_S, environ=env))
        )
        resolved_tail_entries = (
            max(1, int(dedup_tail_entries))
            if dedup_tail_entries is not None
            else max(1, env_int(LOG_ROLLUP_TAIL_ENV, DEFAULT_ROLLUP_TAIL_ENTRIES, environ=env))
        )
        resolved_info_bucket_s = (
            max(1.0, float(dedup_info_bucket_s))
            if dedup_info_bucket_s is not None
            else max(1.0, env_float(LOG_ROLLUP_INFO_S_ENV, DEFAULT_ROLLUP_INFO_BUCKET_S, environ=env))
        )
        resolved_warn_bucket_s = (
            max(1.0, float(dedup_warn_bucket_s))
            if dedup_warn_bucket_s is not None
            else max(1.0, env_float(LOG_ROLLUP_WARN_S_ENV, DEFAULT_ROLLUP_WARN_BUCKET_S, environ=env))
        )
        resolved_sync_s = max(0.0, float(DEFAULT_ROLLUP_SYNC_S if dedup_sync_s is None else dedup_sync_s))

        return cls(
            service=svc,
            level=resolved_level,
            fmt=resolved_fmt,
            file_fmt=resolved_file_fmt,
            log_file=Path(log_file) if log_file is not None else None,
            stream=bool(stream),
            max_bytes=resolved_max_bytes,
            backup_count=resolved_backups,
            scrub_secrets=bool(scrub_secrets),
            logger_name=logger_name,
            propagate=bool(propagate),
            dedup=resolved_dedup,
            dedup_max_keys=resolved_max_keys,
            dedup_flush_s=resolved_flush_s,
            dedup_idle_s=resolved_idle_s,
            dedup_tail_entries=resolved_tail_entries,
            dedup_info_bucket_s=resolved_info_bucket_s,
            dedup_warn_bucket_s=resolved_warn_bucket_s,
            dedup_sync_s=resolved_sync_s,
        )


def _scrub_value(value: Any, *, scrub: bool) -> Any:
    if isinstance(value, (bool, int, float)) or value is None:
        return value
    text = str(value).replace("\r", " ").replace("\n", " | ")
    return scrub_log_text(text) if scrub else text


def _format_kv_value(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    text = str(value)
    if text == "" or any(ch.isspace() or ch in ('"', "=") for ch in text):
        escaped = text.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return text


class SamLogFormatter(logging.Formatter):
    """Единый форматтер для текстового и JSON-вывода логов SAM."""

    def __init__(
        self,
        service: str,
        *,
        fmt: str = DEFAULT_FORMAT,
        scrub_secrets: bool = True,
        datefmt: str = DATE_FORMAT,
    ) -> None:
        super().__init__(datefmt=datefmt)
        self.service = normalize_service(service)
        self.fmt = _normalize_format(fmt)
        self.scrub_secrets = bool(scrub_secrets)

    def _extract_payload(self, record: logging.LogRecord) -> tuple[str, str, str, str, dict[str, Any]]:
        ts = self.formatTime(record, self.datefmt or DATE_FORMAT)
        level = normalize_level(record.levelname)
        service = normalize_service(getattr(record, "sam_service", None) or self.service)

        raw_msg = record.getMessage()
        if record.exc_info:
            exc_text = self.formatException(record.exc_info)
            raw_msg = f"{raw_msg} | {exc_text}" if raw_msg else exc_text
        msg = raw_msg.replace("\r", "").strip()
        if "\n" in msg:
            msg = " | ".join(part.strip() for part in msg.splitlines() if part.strip())
        if self.scrub_secrets and msg:
            msg = scrub_log_text(msg)

        raw_fields = getattr(record, "sam_fields", None)
        fields: dict[str, Any] = {}
        if isinstance(raw_fields, Mapping):
            for k, v in raw_fields.items():
                key = str(k).strip()
                if key:
                    fields[key] = _scrub_value(v, scrub=self.scrub_secrets)
        if "correlation_id" not in fields:
            corr = getattr(record, "correlation_id", None) or get_correlation_id()
            if corr is not None and str(corr).strip():
                fields["correlation_id"] = _scrub_value(str(corr).strip(), scrub=self.scrub_secrets)
        return ts, level, service, msg, fields

    def build_payload(self, record: logging.LogRecord) -> dict[str, Any]:
        """Собрать канонический словарь JSONL-записи для единого формата файла."""
        ts, level, service, msg, fields = self._extract_payload(record)
        return {
            "ts": ts,
            "level": level,
            "service": service,
            "message": msg,
            **fields,
        }

    def format(self, record: logging.LogRecord) -> str:
        if self.fmt == "json":
            return json.dumps(self.build_payload(record), ensure_ascii=False)
        ts, level, service, msg, fields = self._extract_payload(record)

        head = f"{ts} [{level}] [{service}] {msg}".rstrip()
        text_fields = {k: v for k, v in fields.items() if k not in _REPEAT_FIELD_KEYS}
        if text_fields:
            pairs = " ".join(f"{k}={_format_kv_value(v)}" for k, v in text_fields.items())
            line = f"{head} {pairs}"
        else:
            line = head
        badge = str(getattr(record, "sam_repeat_badge", "") or "").strip()
        return f"{line} {badge}" if badge else line


class SamLogger:
    """Композиционная обёртка поверх `logging.Logger` со структурированными полями (паттерн ForContext)."""

    def __init__(
        self,
        logger: logging.Logger,
        *,
        service: str,
        bound: Mapping[str, Any] | None = None,
    ) -> None:
        self._logger = logger
        self.service = normalize_service(service)
        self._bound: dict[str, Any] = dict(bound or {})

    @property
    def raw(self) -> logging.Logger:
        return self._logger

    def bind(self, **fields: Any) -> SamLogger:
        """Вернуть новый экземпляр логгера с расширенным неизменяемым контекстом."""
        merged = {**self._bound, **fields}
        return SamLogger(self._logger, service=self.service, bound=merged)

    def log(self, level: int, msg: str, *args: Any, exc_info: Any = None, **fields: Any) -> None:
        merged = {**self._bound, **fields} if fields else self._bound
        extra = {"sam_service": self.service, "sam_fields": dict(merged)}
        self._logger.log(level, msg, *args, exc_info=exc_info, extra=extra, stacklevel=2)

    def debug(self, msg: str, *args: Any, **fields: Any) -> None:
        self.log(logging.DEBUG, msg, *args, **fields)

    def info(self, msg: str, *args: Any, **fields: Any) -> None:
        self.log(logging.INFO, msg, *args, **fields)

    def warning(self, msg: str, *args: Any, **fields: Any) -> None:
        self.log(logging.WARNING, msg, *args, **fields)

    def error(self, msg: str, *args: Any, **fields: Any) -> None:
        self.log(logging.ERROR, msg, *args, **fields)

    def critical(self, msg: str, *args: Any, **fields: Any) -> None:
        self.log(logging.CRITICAL, msg, *args, **fields)

    def exception(self, msg: str, *args: Any, **fields: Any) -> None:
        self.log(logging.ERROR, msg, *args, exc_info=True, **fields)


def get_logger(service: str, *, name: str | None = None, **bound_fields: Any) -> SamLogger:
    """Получить композиционный DI-логгер для указанного сервиса."""
    svc = normalize_service(service)
    return SamLogger(logging.getLogger(name or f"sam.{svc}"), service=svc, bound=bound_fields)


def _format_hhmmss(ts: float) -> str:
    return time.strftime("%H:%M:%S", time.localtime(ts))


class _DedupBucket:
    __slots__ = (
        "window_start",
        "last_seen",
        "first_suppressed_ts",
        "last_suppressed_ts",
        "suppressed",
        "sample",
    )

    def __init__(self, *, window_start: float, last_seen: float) -> None:
        self.window_start = window_start
        self.last_seen = last_seen
        self.first_suppressed_ts = 0.0
        self.last_suppressed_ts = 0.0
        self.suppressed = 0
        self.sample: logging.LogRecord | None = None


class FingerprintLogDeduplicator:
    """Чистый потоковый агрегатор повторов по отпечатку сообщения в окне времени (Sentry-стиль)."""

    def __init__(
        self,
        *,
        service: str,
        max_keys: int = DEFAULT_DEDUP_MAX_KEYS,
        flush_s: float = DEFAULT_DEDUP_FLUSH_S,
        idle_s: float = DEFAULT_DEDUP_IDLE_S,
    ) -> None:
        self.service = normalize_service(service)
        self.max_keys = max(1, int(max_keys))
        self.flush_s = max(0.5, float(flush_s))
        self.idle_s = max(0.1, float(idle_s))
        self._buckets: OrderedDict[tuple[int, str, str], _DedupBucket] = OrderedDict()

    def _fingerprint(self, record: logging.LogRecord) -> tuple[int, str, str]:
        svc = normalize_service(getattr(record, "sam_service", None) or self.service)
        parts: list[str] = [record.getMessage()]
        if isinstance(record.exc_info, tuple) and record.exc_info[0] is not None:
            parts.append(getattr(record.exc_info[0], "__name__", str(record.exc_info[0])))
        raw_fields = getattr(record, "sam_fields", None)
        if isinstance(raw_fields, Mapping):
            stable = sorted(
                (str(k).strip(), raw_fields[k])
                for k in raw_fields
                if str(k).strip() and str(k).strip() not in _VOLATILE_DEDUP_FIELD_KEYS
            )
            if stable:
                parts.extend(f"{k}={_format_kv_value(v)}" for k, v in stable)
        return (record.levelno, svc, repeat_signature(" ".join(parts)))

    def _build_summary_record(self, bucket: _DedupBucket) -> logging.LogRecord:
        assert bucket.sample is not None
        if bucket.suppressed == 1:
            return bucket.sample
        rec = copy.copy(bucket.sample)
        rec.created = bucket.last_suppressed_ts
        rec.msecs = (bucket.last_suppressed_ts - int(bucket.last_suppressed_ts)) * 1000.0
        t1 = _format_hhmmss(bucket.first_suppressed_ts)
        t2 = _format_hhmmss(bucket.last_suppressed_ts)
        duration_s = max(0.0, bucket.last_suppressed_ts - bucket.first_suppressed_ts)
        rate_str = format_repeat_rate(bucket.suppressed, duration_s)
        parts = ["повтор", f"{t1}-{t2}", f"×{bucket.suppressed}"]
        if rate_str:
            parts.append(rate_str)
        rec.sam_repeat_badge = f"[{' · '.join(parts)}]"

        raw_fields = getattr(bucket.sample, "sam_fields", None)
        merged = dict(raw_fields) if isinstance(raw_fields, Mapping) else {}
        merged["repeat_count"] = bucket.suppressed
        merged["repeat_first_ts"] = t1
        merged["repeat_last_ts"] = t2
        if duration_s >= 1.0:
            merged["repeat_rate_s"] = round(bucket.suppressed / duration_s, 3)
        rec.sam_fields = merged
        return rec

    def _reset_bucket(self, bucket: _DedupBucket, ts_now: float) -> None:
        bucket.suppressed = 0
        bucket.window_start = ts_now
        bucket.first_suppressed_ts = 0.0
        bucket.last_suppressed_ts = 0.0
        bucket.sample = None

    def flush_ready(self, ts_now: float | None = None) -> list[logging.LogRecord]:
        """Сбросить бакеты, у которых истёк window (`flush_s`) или пауза (`idle_s`), и очистить холодные."""
        now = time.time() if ts_now is None else float(ts_now)
        out: list[logging.LogRecord] = []
        stale_keys: list[tuple[int, str, str]] = []
        for key, bucket in self._buckets.items():
            if bucket.suppressed > 0:
                if (now - bucket.first_suppressed_ts >= self.flush_s) or (
                    now - bucket.last_suppressed_ts >= self.idle_s
                ):
                    out.append(self._build_summary_record(bucket))
                    self._reset_bucket(bucket, now)
            elif now - bucket.last_seen >= self.flush_s:
                stale_keys.append(key)
        for key in stale_keys:
            self._buckets.pop(key, None)
        return out

    def ingest(self, record: logging.LogRecord, ts_now: float | None = None) -> list[logging.LogRecord]:
        """Обработать очередную запись: первое появление сразу наружу, повторы — в бакет окна."""
        now = (getattr(record, "created", None) or time.time()) if ts_now is None else float(ts_now)
        out = self.flush_ready(now)
        key = self._fingerprint(record)

        bucket = self._buckets.get(key)
        if bucket is None:
            while len(self._buckets) >= self.max_keys:
                _, old = self._buckets.popitem(last=False)
                if old.suppressed > 0:
                    out.append(self._build_summary_record(old))
            self._buckets[key] = _DedupBucket(window_start=now, last_seen=now)
            out.append(record)
            return out

        self._buckets.move_to_end(key)
        bucket.last_seen = now
        if bucket.suppressed == 0:
            bucket.first_suppressed_ts = now
        bucket.last_suppressed_ts = now
        bucket.suppressed += 1
        bucket.sample = record

        if now - bucket.first_suppressed_ts >= self.flush_s:
            out.append(self._build_summary_record(bucket))
            self._reset_bucket(bucket, now)
        return out

    def flush_all(self) -> list[logging.LogRecord]:
        """Принудительно выгрузить все накопленные сводки (при остановке / закрытии)."""
        out: list[logging.LogRecord] = []
        for bucket in self._buckets.values():
            if bucket.suppressed > 0:
                out.append(self._build_summary_record(bucket))
        self._buckets.clear()
        return out

    def next_due_in(self, ts_now: float | None = None) -> float | None:
        """Через сколько секунд наступит ближайший сброс активного бакета (или None)."""
        now = time.time() if ts_now is None else float(ts_now)
        earliest: float | None = None
        for bucket in self._buckets.values():
            if bucket.suppressed <= 0:
                continue
            due_at = min(bucket.first_suppressed_ts + self.flush_s, bucket.last_suppressed_ts + self.idle_s)
            delta = max(0.05, due_at - now)
            if earliest is None or delta < earliest:
                earliest = delta
        return earliest


_ACTIVE_DEDUP_HANDLERS: weakref.WeakSet[logging.Handler] = weakref.WeakSet()
_ATEXIT_REGISTERED = False
_ATEXIT_LOCK = threading.Lock()


def _flush_active_dedup_handlers() -> None:
    for handler in list(_ACTIVE_DEDUP_HANDLERS):
        try:
            handler.flush()
        except Exception:
            pass


def _register_dedup_atexit(handler: logging.Handler) -> None:
    global _ATEXIT_REGISTERED
    _ACTIVE_DEDUP_HANDLERS.add(handler)
    if not _ATEXIT_REGISTERED:
        with _ATEXIT_LOCK:
            if not _ATEXIT_REGISTERED:
                atexit.register(_flush_active_dedup_handlers)
                _ATEXIT_REGISTERED = True


class DeduplicatingHandler(logging.Handler):
    """Потокобезопасный декоратор `logging.Handler` с Sentry-агрегацией повторов и фоновым idle-сбросом."""

    def __init__(
        self,
        handlers: Iterable[logging.Handler],
        *,
        service: str,
        max_keys: int = DEFAULT_DEDUP_MAX_KEYS,
        flush_s: float = DEFAULT_DEDUP_FLUSH_S,
        idle_s: float = DEFAULT_DEDUP_IDLE_S,
        clock: Callable[[], float] = time.time,
    ) -> None:
        super().__init__(level=logging.NOTSET)
        self._handlers: tuple[logging.Handler, ...] = tuple(handlers)
        self._dedup = FingerprintLogDeduplicator(
            service=service,
            max_keys=max_keys,
            flush_s=flush_s,
            idle_s=idle_s,
        )
        self._clock = clock
        self._lock = threading.RLock()
        self._timer: threading.Timer | None = None
        self._closed = False
        _register_dedup_atexit(self)

    @property
    def inner_handlers(self) -> tuple[logging.Handler, ...]:
        return self._handlers

    def _cancel_timer_locked(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _arm_timer_locked(self, now: float) -> None:
        self._cancel_timer_locked()
        if self._closed:
            return
        due = self._dedup.next_due_in(now)
        if due is None:
            return
        self_ref = weakref.ref(self)

        def _fire() -> None:
            target = self_ref()
            if target is not None:
                target._on_timer()

        timer = threading.Timer(due, _fire)
        timer.daemon = True
        timer.start()
        self._timer = timer

    def _on_timer(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._timer = None
            now = self._clock()
            out = self._dedup.flush_ready(now)
            self._dispatch_locked(out)
            self._arm_timer_locked(now)

    def _dispatch_locked(self, records: Iterable[logging.LogRecord]) -> None:
        for rec in records:
            for handler in self._handlers:
                stream = getattr(handler, "stream", None)
                if stream is not None and getattr(stream, "closed", False):
                    continue
                if rec.levelno >= handler.level:
                    handler.handle(rec)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            with self._lock:
                if self._closed:
                    return
                now = getattr(record, "created", None) or self._clock()
                out = self._dedup.ingest(record, ts_now=now)
                self._dispatch_locked(out)
                self._arm_timer_locked(now)
        except Exception:
            self.handleError(record)

    def flush(self) -> None:
        with self._lock:
            self._cancel_timer_locked()
            out = self._dedup.flush_all()
            self._dispatch_locked(out)
            for handler in self._handlers:
                try:
                    handler.flush()
                except Exception:
                    pass

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self.flush()
            for handler in self._handlers:
                try:
                    handler.close()
                except Exception:
                    pass
        _ACTIVE_DEDUP_HANDLERS.discard(self)
        super().close()


def _parse_ts_epoch(ts_str: str) -> float | None:
    s = str(ts_str or "").strip().replace("T", " ")
    if len(s) < 19:
        return None
    try:
        tm = time.strptime(s[:19], DATE_FORMAT)
        return float(time.mktime(tm))
    except (ValueError, OverflowError):
        return None


def _parse_hhmmss_on_date(date_prefix: str, hhmmss: str, *, ref_epoch: float) -> float:
    candidate = str(hhmmss or "").strip()
    if len(candidate) == 8 and candidate[2] == ":" and candidate[5] == ":":
        parsed = _parse_ts_epoch(f"{date_prefix} {candidate}")
        if parsed is not None:
            if parsed > ref_epoch + 3600.0:
                parsed -= 86400.0
            return parsed
    return ref_epoch


class _RollupEntry:
    __slots__ = ("fingerprint", "levelno", "first_ts", "last_ts", "count", "payload", "encoded")

    def __init__(
        self,
        *,
        fingerprint: tuple[int, str, str],
        levelno: int,
        first_ts: float,
        last_ts: float,
        count: int,
        payload: dict[str, Any],
        encoded: bytes,
    ) -> None:
        self.fingerprint = fingerprint
        self.levelno = levelno
        self.first_ts = first_ts
        self.last_ts = last_ts
        self.count = count
        self.payload = payload
        self.encoded = encoded


class TailRollupBuffer:
    """Чистый потоковый буфер агрегации хвоста JSONL-лога по отпечатку и окну времени."""

    def __init__(
        self,
        *,
        service: str,
        max_entries: int = DEFAULT_ROLLUP_TAIL_ENTRIES,
        max_tail_bytes: int = DEFAULT_ROLLUP_MAX_TAIL_BYTES,
        info_bucket_s: float = DEFAULT_ROLLUP_INFO_BUCKET_S,
        warn_bucket_s: float = DEFAULT_ROLLUP_WARN_BUCKET_S,
    ) -> None:
        self.service = normalize_service(service)
        self.max_entries = max(1, int(max_entries))
        self.max_tail_bytes = max(512, int(max_tail_bytes))
        self.info_bucket_s = max(1.0, float(info_bucket_s))
        self.warn_bucket_s = max(1.0, float(warn_bucket_s))
        self.entries: list[_RollupEntry] = []

    def bucket_limit(self, levelno: int) -> float:
        return self.warn_bucket_s if int(levelno) >= logging.WARNING else self.info_bucket_s

    def fingerprint_payload(self, payload: Mapping[str, Any], levelno: int) -> tuple[int, str, str]:
        svc = normalize_service(str(payload.get("service") or self.service))
        raw_msg = payload.get("message") if "message" in payload else payload.get("msg", "")
        parts: list[str] = [str(raw_msg or "")]
        excluded = _VOLATILE_DEDUP_FIELD_KEYS | frozenset(CORE_FIELDS) | frozenset({"msg"})
        stable = sorted(
            (str(k).strip(), payload[k])
            for k in payload
            if str(k).strip() and str(k).strip() not in excluded
        )
        if stable:
            parts.extend(f"{k}={_format_kv_value(v)}" for k, v in stable)
        return (int(levelno), svc, repeat_signature(" ".join(parts)))

    def serialize_tail(self) -> bytes:
        return b"".join(entry.encoded for entry in self.entries)

    def _total_bytes(self) -> int:
        return sum(len(entry.encoded) for entry in self.entries)

    @staticmethod
    def _encode_payload(payload: Mapping[str, Any]) -> bytes:
        return (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")

    def _apply_rollup_fields(self, entry: _RollupEntry, latest_ts: str) -> None:
        entry.payload["ts"] = latest_ts
        if entry.count >= 2:
            entry.payload["repeat_count"] = entry.count
            entry.payload["repeat_first_ts"] = _format_hhmmss(entry.first_ts)
            entry.payload["repeat_last_ts"] = _format_hhmmss(entry.last_ts)
            duration_s = max(0.0, entry.last_ts - entry.first_ts)
            if duration_s >= 1.0:
                entry.payload["repeat_rate_s"] = round(entry.count / duration_s, 3)
            else:
                entry.payload.pop("repeat_rate_s", None)
        entry.encoded = self._encode_payload(entry.payload)

    def _freeze_expired_and_overflow(self, ts_now: float, *, keep_min: int = 0) -> bytes:
        frozen: list[bytes] = []
        total_bytes = self._total_bytes()
        while len(self.entries) > keep_min:
            head = self.entries[0]
            expired = (ts_now - head.first_ts) > self.bucket_limit(head.levelno)
            overflow = (len(self.entries) > self.max_entries) or (total_bytes > self.max_tail_bytes)
            if not (expired or overflow):
                break
            popped = self.entries.pop(0)
            frozen.append(popped.encoded)
            total_bytes -= len(popped.encoded)
        return b"".join(frozen)

    def ingest(self, payload: Mapping[str, Any], *, levelno: int, ts_now: float) -> tuple[str, bytes, bytes]:
        """Поглотить новую JSONL-запись: обновить активный бакет на месте или дописать в хвост."""
        now = float(ts_now)
        frozen_head = self._freeze_expired_and_overflow(now)
        fp = self.fingerprint_payload(payload, levelno)
        limit = self.bucket_limit(levelno)

        hit_idx: int | None = None
        for idx in range(len(self.entries) - 1, -1, -1):
            candidate = self.entries[idx]
            if candidate.fingerprint == fp and (now - candidate.first_ts) <= limit:
                hit_idx = idx
                break

        if hit_idx is not None:
            entry = self.entries.pop(hit_idx)
            inc = max(1, int(payload.get("repeat_count") or 1))
            entry.count += inc
            entry.first_ts = min(entry.first_ts, now)
            entry.last_ts = max(entry.last_ts, now)
            self._apply_rollup_fields(entry, str(payload.get("ts") or _format_hhmmss(now)))
            self.entries.append(entry)
            frozen_tail = self._freeze_expired_and_overflow(now, keep_min=1)
            return ("rewrite", frozen_head + frozen_tail, self.serialize_tail())

        doc = dict(payload)
        encoded = self._encode_payload(doc)
        entry = _RollupEntry(
            fingerprint=fp,
            levelno=int(levelno),
            first_ts=now,
            last_ts=now,
            count=max(1, int(doc.get("repeat_count") or 1)),
            payload=doc,
            encoded=encoded,
        )
        self.entries.append(entry)
        frozen_tail = self._freeze_expired_and_overflow(now, keep_min=1)
        return ("append", frozen_head + frozen_tail, encoded)

    def hydrate(self, raw_tail_lines: list[bytes], *, service: str | None = None) -> tuple[int, bool]:
        """Восстановить хвост буфера из последних JSONL-строк файла; вернуть `(байт_с_конца, dirty)`."""
        self.entries.clear()
        if not raw_tail_lines or not raw_tail_lines[-1].endswith(b"\n"):
            return (0, False)

        expected_svc = normalize_service(service or self.service)
        selected: list[tuple[dict[str, Any], int, float, float, int, bytes]] = []
        bytes_sum = 0

        for raw_ln in reversed(raw_tail_lines):
            if len(selected) >= self.max_entries:
                break
            if selected and (bytes_sum + len(raw_ln)) > self.max_tail_bytes:
                break
            if not selected and len(raw_ln) > self.max_tail_bytes:
                break
            try:
                text = raw_ln.decode("utf-8").strip()
                doc = json.loads(text)
            except (UnicodeDecodeError, ValueError):
                break
            if not isinstance(doc, dict) or ("message" not in doc and "msg" not in doc):
                break
            if normalize_service(str(doc.get("service") or "")) != expected_svc:
                break
            ts_str = str(doc.get("ts") or "").strip()
            last_ts = _parse_ts_epoch(ts_str)
            if last_ts is None:
                break
            date_prefix = ts_str[:10]
            first_ts = _parse_hhmmss_on_date(
                date_prefix,
                str(doc.get("repeat_first_ts") or ""),
                ref_epoch=last_ts,
            )
            levelno = _level_from_str(doc.get("level"))
            count = max(1, int(doc.get("repeat_count") or 1))
            selected.append((doc, levelno, first_ts, last_ts, count, raw_ln))
            bytes_sum += len(raw_ln)

        if not selected:
            return (0, False)

        dirty = False
        for doc, levelno, first_ts, last_ts, count, raw_ln in reversed(selected):
            fp = self.fingerprint_payload(doc, levelno)
            limit = self.bucket_limit(levelno)
            hit_idx: int | None = None
            for idx in range(len(self.entries) - 1, -1, -1):
                cand = self.entries[idx]
                if cand.fingerprint == fp and (last_ts - cand.first_ts) <= limit:
                    hit_idx = idx
                    break
            if hit_idx is not None:
                entry = self.entries.pop(hit_idx)
                entry.count += count
                entry.first_ts = min(entry.first_ts, first_ts)
                entry.last_ts = max(entry.last_ts, last_ts)
                self._apply_rollup_fields(entry, str(doc.get("ts") or ""))
                self.entries.append(entry)
                dirty = True
            else:
                self.entries.append(
                    _RollupEntry(
                        fingerprint=fp,
                        levelno=levelno,
                        first_ts=first_ts,
                        last_ts=last_ts,
                        count=count,
                        payload=dict(doc),
                        encoded=raw_ln,
                    )
                )
        return (bytes_sum, dirty)


class TailRollupFileHandler(logging.Handler):
    """Файловый JSONL-хендлер с Sentry-свёрткой повторов прямо в хвосте файла и ротацией."""

    def __init__(
        self,
        filename: str | Path,
        *,
        formatter: SamLogFormatter,
        service: str,
        max_bytes: int = DEFAULT_MAX_BYTES,
        backup_count: int = DEFAULT_BACKUP_COUNT,
        tail_entries: int = DEFAULT_ROLLUP_TAIL_ENTRIES,
        max_tail_bytes: int = DEFAULT_ROLLUP_MAX_TAIL_BYTES,
        info_bucket_s: float = DEFAULT_ROLLUP_INFO_BUCKET_S,
        warn_bucket_s: float = DEFAULT_ROLLUP_WARN_BUCKET_S,
        sync_interval_s: float = DEFAULT_ROLLUP_SYNC_S,
        clock: Callable[[], float] = time.time,
    ) -> None:
        super().__init__(level=logging.NOTSET)
        self._path = Path(filename)
        self._log_formatter = formatter
        self._service = normalize_service(service)
        self._max_bytes = max(0, int(max_bytes))
        self._backup_count = max(0, int(backup_count))
        self._sync_interval_s = max(0.0, float(sync_interval_s))
        self._clock = clock
        self._lock = threading.RLock()
        self._buffer = TailRollupBuffer(
            service=self._service,
            max_entries=tail_entries,
            max_tail_bytes=max_tail_bytes,
            info_bucket_s=info_bucket_s,
            warn_bucket_s=warn_bucket_s,
        )
        self._stream: Any = None
        self._tail_start_offset = 0
        self._expected_size = 0
        self._dirty = False
        self._last_sync_ts = 0.0
        self._timer: threading.Timer | None = None
        self._closed = False
        _register_dedup_atexit(self)
        with self._lock:
            self._open_and_hydrate_locked()

    @property
    def buffer(self) -> TailRollupBuffer:
        return self._buffer

    def _cancel_timer_locked(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _arm_timer_locked(self, delay_s: float) -> None:
        self._cancel_timer_locked()
        if self._closed:
            return
        self_ref = weakref.ref(self)

        def _fire() -> None:
            target = self_ref()
            if target is not None:
                target._on_sync_timer()

        timer = threading.Timer(max(0.02, float(delay_s)), _fire)
        timer.daemon = True
        timer.start()
        self._timer = timer

    def _on_sync_timer(self) -> None:
        with self._lock:
            self._timer = None
            if self._closed or not self._dirty:
                return
            if not self._ensure_stream_valid_locked():
                return
            self._write_tail_locked(self._clock())

    def _close_stream_locked(self) -> None:
        if self._stream is not None:
            try:
                self._stream.flush()
            except Exception:
                pass
            try:
                self._stream.close()
            except Exception:
                pass
            self._stream = None

    def _open_and_hydrate_locked(self) -> None:
        self._close_stream_locked()
        self._path.parent.mkdir(parents=True, exist_ok=True)
        if not self._path.exists():
            self._path.write_bytes(b"")
        self._stream = open(self._path, "r+b")
        self._stream.seek(0, os.SEEK_END)
        file_size = self._stream.tell()
        self._expected_size = file_size
        self._tail_start_offset = file_size
        self._dirty = False

        if file_size > 0:
            read_window = max(self._buffer.max_tail_bytes * 2, 65536)
            start_pos = max(0, file_size - read_window)
            self._stream.seek(start_pos, os.SEEK_SET)
            chunk = self._stream.read(file_size - start_pos)
            if start_pos > 0:
                nl = chunk.find(b"\n")
                chunk = chunk[nl + 1 :] if nl != -1 else b""
            raw_lines = chunk.splitlines(keepends=True) if chunk else []
            consumed, dirty = self._buffer.hydrate(raw_lines, service=self._service)
            self._tail_start_offset = file_size - consumed
            if dirty:
                self._write_tail_locked(self._clock())
        else:
            self._buffer.entries.clear()

    def _ensure_stream_valid_locked(self) -> bool:
        try:
            st = self._path.stat()
        except FileNotFoundError:
            self._buffer.entries.clear()
            self._open_and_hydrate_locked()
            return True
        except OSError:
            return False

        if self._stream is None or st.st_size != self._expected_size:
            self._buffer.entries.clear()
            self._open_and_hydrate_locked()
        return self._stream is not None

    def _write_tail_locked(self, now: float, *, prefix_bytes: bytes = b"") -> None:
        if self._stream is None:
            return
        tail_bytes = self._buffer.serialize_tail()
        full = prefix_bytes + tail_bytes
        self._stream.seek(self._tail_start_offset, os.SEEK_SET)
        if full:
            self._stream.write(full)
        self._stream.truncate()
        self._stream.flush()
        self._tail_start_offset += len(prefix_bytes)
        self._expected_size = self._tail_start_offset + len(tail_bytes)
        self._dirty = False
        self._last_sync_ts = now

    def _maybe_rotate_locked(self, now: float) -> None:
        if self._max_bytes <= 0 or self._expected_size < self._max_bytes:
            return
        if self._dirty:
            self._write_tail_locked(now)
        self._close_stream_locked()
        if self._backup_count > 0:
            for idx in range(self._backup_count - 1, 0, -1):
                sfn = Path(f"{self._path}.{idx}")
                dfn = Path(f"{self._path}.{idx + 1}")
                if sfn.exists():
                    try:
                        if dfn.exists():
                            dfn.unlink()
                        sfn.replace(dfn)
                    except OSError:
                        pass
            dfn = Path(f"{self._path}.1")
            try:
                if dfn.exists():
                    dfn.unlink()
                if self._path.exists():
                    self._path.replace(dfn)
            except OSError:
                pass
        else:
            try:
                self._path.write_bytes(b"")
            except OSError:
                pass
        self._buffer.entries.clear()
        self._open_and_hydrate_locked()

    def emit(self, record: logging.LogRecord) -> None:
        try:
            with self._lock:
                if self._closed:
                    return
                if not self._ensure_stream_valid_locked():
                    return
                now = float(getattr(record, "created", None) or self._clock())
                payload = self._log_formatter.build_payload(record)
                action, frozen_prefix, data_bytes = self._buffer.ingest(
                    payload, levelno=record.levelno, ts_now=now,
                )

                if self._dirty:
                    if action == "rewrite" and not frozen_prefix and (now - self._last_sync_ts) < self._sync_interval_s:
                        remaining = self._sync_interval_s - (now - self._last_sync_ts)
                        self._arm_timer_locked(remaining)
                        return
                    self._cancel_timer_locked()
                    self._write_tail_locked(now, prefix_bytes=frozen_prefix)
                elif action == "append":
                    self._tail_start_offset += len(frozen_prefix)
                    self._stream.seek(0, os.SEEK_END)
                    self._stream.write(data_bytes)
                    self._stream.flush()
                    self._expected_size += len(data_bytes)
                    self._last_sync_ts = now
                else:
                    if frozen_prefix or (now - self._last_sync_ts) >= self._sync_interval_s:
                        self._cancel_timer_locked()
                        self._write_tail_locked(now, prefix_bytes=frozen_prefix)
                    else:
                        self._dirty = True
                        remaining = self._sync_interval_s - (now - self._last_sync_ts)
                        self._arm_timer_locked(remaining)

                self._maybe_rotate_locked(now)
        except Exception:
            self.handleError(record)

    def flush(self) -> None:
        with self._lock:
            self._cancel_timer_locked()
            if self._dirty and self._stream is not None:
                try:
                    self._write_tail_locked(self._clock())
                except Exception:
                    pass
            if self._stream is not None:
                try:
                    self._stream.flush()
                except Exception:
                    pass

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self.flush()
            self._close_stream_locked()
        _ACTIVE_DEDUP_HANDLERS.discard(self)
        super().close()


def _replace_handlers(
    logger: logging.Logger,
    handlers: list[logging.Handler],
    *,
    level_int: int,
    propagate: bool,
) -> None:
    for old in list(logger.handlers):
        if type(old).__module__.startswith("_pytest."):
            continue
        logger.removeHandler(old)
        try:
            old.close()
        except Exception:
            pass
    for handler in handlers:
        logger.addHandler(handler)
    logger.setLevel(level_int)
    logger.propagate = propagate


def configure_logging(
    config: LogConfig,
    *,
    filters: Iterable[logging.Filter] = (),
    stream_target: Any = None,
    attach_root: bool = False,
    capture_loggers: Iterable[str] = (),
) -> logging.Logger:
    """Идемпотентно настроить логгер сервиса (и при необходимости root / дочерние логгеры)."""
    svc = normalize_service(config.service)
    level_int = _level_from_str(config.level)
    resolved_file_fmt = config.file_fmt or config.fmt
    stream_formatter = SamLogFormatter(svc, fmt=config.fmt, scrub_secrets=config.scrub_secrets)
    file_formatter = SamLogFormatter(svc, fmt=resolved_file_fmt, scrub_secrets=config.scrub_secrets)
    filter_list = list(filters)

    handlers: list[logging.Handler] = []
    if config.log_file is not None:
        target = Path(config.log_file)
        if config.dedup and resolved_file_fmt == "json":
            file_handler: logging.Handler = TailRollupFileHandler(
                target,
                formatter=file_formatter,
                service=svc,
                max_bytes=config.max_bytes,
                backup_count=config.backup_count,
                tail_entries=config.dedup_tail_entries,
                info_bucket_s=config.dedup_info_bucket_s,
                warn_bucket_s=config.dedup_warn_bucket_s,
                sync_interval_s=config.dedup_sync_s,
            )
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            fh = RotatingFileHandler(
                target,
                maxBytes=config.max_bytes,
                backupCount=config.backup_count,
                encoding="utf-8",
            )
            fh.setFormatter(file_formatter)
            file_handler = (
                DeduplicatingHandler(
                    [fh],
                    service=svc,
                    max_keys=config.dedup_max_keys,
                    flush_s=config.dedup_flush_s,
                    idle_s=config.dedup_idle_s,
                )
                if config.dedup
                else fh
            )
        for flt in filter_list:
            file_handler.addFilter(flt)
        handlers.append(file_handler)

    if config.stream:
        sh = logging.StreamHandler(sys.stdout if stream_target is None else stream_target)
        sh.setFormatter(stream_formatter)
        stream_handler: logging.Handler = (
            DeduplicatingHandler(
                [sh],
                service=svc,
                max_keys=config.dedup_max_keys,
                flush_s=config.dedup_flush_s,
                idle_s=config.dedup_idle_s,
            )
            if config.dedup
            else sh
        )
        for flt in filter_list:
            stream_handler.addFilter(flt)
        handlers.append(stream_handler)

    target_logger = logging.getLogger(config.logger_name or f"sam.{svc}")
    _replace_handlers(target_logger, handlers, level_int=level_int, propagate=config.propagate)

    if attach_root:
        _replace_handlers(logging.getLogger(), handlers, level_int=level_int, propagate=True)

    cap_propagate = (not attach_root) and bool(os.getenv("PYTEST_CURRENT_TEST"))
    for cap_name in capture_loggers:
        cap = logging.getLogger(cap_name)
        _replace_handlers(cap, handlers, level_int=level_int, propagate=cap_propagate)

    return target_logger


def _split_trailing_kv(rest: str) -> tuple[str, dict[str, Any]]:
    """Отделить хвостовые структурированные пары `key=value` от текста сообщения."""
    tokens = rest.split(" ") if rest else []
    fields: dict[str, Any] = {}
    idx = len(tokens)
    while idx > 0:
        tok = tokens[idx - 1]
        m = _KV_TOKEN_RE.match(tok)
        if not m:
            break
        key = m.group("key")
        raw_val = m.group("val")
        if raw_val.startswith('"') and raw_val.endswith('"'):
            val: Any = raw_val[1:-1].replace('\\"', '"').replace("\\\\", "\\")
        elif raw_val == "true":
            val = True
        elif raw_val == "false":
            val = False
        elif raw_val == "null":
            val = None
        else:
            val = raw_val
        fields[key] = val
        idx -= 1
    ordered = {k: fields[k] for k in reversed(list(fields.keys()))}
    msg = " ".join(tokens[:idx]).strip()
    return msg, ordered


def parse_log_line(line: str) -> dict[str, Any] | None:
    """Разобрать каноническую строку лога (`text` или `json`) в словарь полей."""
    text = (line or "").strip()
    if not text:
        return None
    if text.startswith("{"):
        try:
            doc = json.loads(text)
        except ValueError:
            return None
        if not isinstance(doc, dict) or not {"ts", "level", "service", "message"} <= set(doc):
            return None
        fields = {k: v for k, v in doc.items() if k not in CORE_FIELDS}
        return {
            "ts": str(doc["ts"]),
            "level": normalize_level(doc["level"]),
            "service": normalize_service(str(doc["service"])),
            "message": str(doc["message"]),
            "fields": fields,
        }

    m = _CANONICAL_TEXT_RE.match(text)
    if not m:
        return None
    msg, fields = _split_trailing_kv(m.group("rest"))
    return {
        "ts": m.group("ts"),
        "level": normalize_level(m.group("level")),
        "service": normalize_service(m.group("service")),
        "message": msg,
        "fields": fields,
    }
