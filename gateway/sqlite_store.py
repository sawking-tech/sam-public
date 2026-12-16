"""Локальное хранилище SQLite (WAL + JSON1) для SAM (ADR-029, #15).

Один файл `data/sam.db` (или `:memory:` в тестах), без демона и Docker:
- `journal_mode=WAL` — параллельные чтения при записи;
- `busy_timeout` — ожидание блокировки вместо мгновенного `database is locked`;
- `synchronous=NORMAL` — баланс скорости и сохранности в WAL;
- потокобезопасный доступ через `threading.RLock` и единый хелпер сериализации `datetime` (UTC ISO-8601).
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

DEFAULT_DB_PATH = Path(__file__).resolve().parents[1] / "data" / "sam.db"
DB_PATH_ENV = "SAM_SQLITE_PATH"
BUSY_TIMEOUT_MS = 5000
_DT_TAG = "__dt__"


def default_db_path(environ=None) -> Path:
    env = os.environ if environ is None else environ
    raw = env.get(DB_PATH_ENV, "").strip()
    return Path(raw) if raw else DEFAULT_DB_PATH


def dt_to_iso(value: datetime | str | None) -> str | None:
    """Нормализует datetime в UTC ISO-8601 строку (сортируемую лексикографически)."""
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    else:
        value = value.astimezone(timezone.utc)
    return value.isoformat()


def iso_to_dt(value: str | datetime | None) -> datetime | None:
    if value is None or isinstance(value, datetime):
        return value
    return datetime.fromisoformat(value)


def _encode(obj: Any) -> Any:
    if isinstance(obj, datetime):
        return {_DT_TAG: dt_to_iso(obj)}
    if isinstance(obj, dict):
        return {k: _encode(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_encode(v) for v in obj]
    return obj


def _decode(obj: Any) -> Any:
    if isinstance(obj, dict):
        if len(obj) == 1 and _DT_TAG in obj:
            return iso_to_dt(obj[_DT_TAG])
        return {k: _decode(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_decode(v) for v in obj]
    return obj


def dumps_doc(doc: dict[str, Any]) -> str:
    return json.dumps(_encode(doc), ensure_ascii=False, separators=(",", ":"))


def loads_doc(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    return _decode(json.loads(raw))


class SqliteStore:
    """Потокобезопасное подключение к SQLite в WAL-режиме."""

    def __init__(self, path: Path | str = DEFAULT_DB_PATH) -> None:
        self._path = str(path)
        self._lock = threading.RLock()
        if self._path != ":memory:":
            Path(self._path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self._path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._configure()

    def _configure(self) -> None:
        with self._lock:
            self._conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
            self._conn.execute("PRAGMA foreign_keys = ON")
            if self._path != ":memory:":
                self._conn.execute("PRAGMA journal_mode = WAL")
                self._conn.execute("PRAGMA synchronous = NORMAL")

    @property
    def path(self) -> str:
        return self._path

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            try:
                yield self._conn
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Cursor:
        with self._lock:
            cur = self._conn.execute(sql, params)
            self._conn.commit()
            return cur

    def fetchone(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute(sql, params).fetchone()

    def fetchall(self, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

    def executescript(self, script: str) -> None:
        with self._lock:
            self._conn.executescript(script)
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()
