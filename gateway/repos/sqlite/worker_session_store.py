"""SQLite-хранилище сессий воркеров (`worker_sessions`, ADR-029, #15)."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Optional

from ...sqlite_store import SqliteStore, dt_to_iso, dumps_doc, loads_doc

_SCHEMA = """
CREATE TABLE IF NOT EXISTS worker_sessions (
    task_id TEXT PRIMARY KEY,
    short_id TEXT NOT NULL,
    parent_session TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'idle',
    last_activity TEXT NOT NULL,
    doc TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_ws_short_id ON worker_sessions(short_id);
CREATE INDEX IF NOT EXISTS idx_ws_parent_activity ON worker_sessions(parent_session, last_activity DESC);
CREATE INDEX IF NOT EXISTS idx_ws_status_activity ON worker_sessions(status, last_activity DESC);
"""


def _ensure(store: SqliteStore) -> None:
    store.executescript(_SCHEMA)


def _strip_tz(value: Any) -> Any:
    if isinstance(value, datetime) and value.tzinfo is not None:
        return value.replace(tzinfo=None)
    if isinstance(value, dict):
        return {k: _strip_tz(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_strip_tz(v) for v in value]
    return value


def ensure_indexes(store: SqliteStore) -> None:
    _ensure(store)


def save_session(
    store: SqliteStore,
    task_id: str,
    *,
    device: str,
    description: str,
    messages: list,
    parent_session: str,
    status: str = "idle",
) -> bool:
    _ensure(store)
    now = datetime.utcnow()
    with store.transaction() as conn:
        row = conn.execute("SELECT doc FROM worker_sessions WHERE task_id = ?", (task_id,)).fetchone()
        existing = _strip_tz(loads_doc(row["doc"])) if row else {}
        created_at = existing.get("created_at", now)
        doc = {
            "_id": task_id,
            "short_id": task_id[:8],
            "device": device,
            "description": description,
            "messages": messages,
            "parent_session": parent_session,
            "created_at": created_at,
            "last_activity": now,
            "status": status,
        }
        conn.execute(
            """
            INSERT OR REPLACE INTO worker_sessions
                (task_id, short_id, parent_session, status, last_activity, doc)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (task_id, task_id[:8], parent_session, status, dt_to_iso(now), dumps_doc(doc)),
        )
    return True


def load_session(store: SqliteStore, task_id: str) -> Optional[dict]:
    _ensure(store)
    row = store.fetchone("SELECT doc FROM worker_sessions WHERE task_id = ?", (task_id,))
    return _strip_tz(loads_doc(row["doc"])) if row else None


def find_by_prefix(store: SqliteStore, prefix: str) -> Optional[dict]:
    _ensure(store)
    row = store.fetchone(
        "SELECT doc FROM worker_sessions WHERE short_id = ? LIMIT 1",
        (prefix[:8],),
    )
    if not row:
        row = store.fetchone(
            "SELECT doc FROM worker_sessions WHERE task_id LIKE ? LIMIT 1",
            (f"{prefix}%",),
        )
    return _strip_tz(loads_doc(row["doc"])) if row else None


def update_status(store: SqliteStore, task_id: str, status: str, messages: list | None = None) -> None:
    _ensure(store)
    now = datetime.utcnow()
    with store.transaction() as conn:
        row = conn.execute("SELECT doc FROM worker_sessions WHERE task_id = ?", (task_id,)).fetchone()
        if not row:
            return
        doc = _strip_tz(loads_doc(row["doc"]))
        doc["status"] = status
        doc["last_activity"] = now
        if messages is not None:
            doc["messages"] = messages
        conn.execute(
            "UPDATE worker_sessions SET status = ?, last_activity = ?, doc = ? WHERE task_id = ?",
            (status, dt_to_iso(now), dumps_doc(doc), task_id),
        )


def list_idle(
    store: SqliteStore,
    parent_session: str | None = None,
    max_age_minutes: int = 60,
    limit: int = 10,
) -> list[dict]:
    _ensure(store)
    cutoff = dt_to_iso(datetime.utcnow() - timedelta(minutes=max_age_minutes))
    if parent_session:
        rows = store.fetchall(
            """
            SELECT doc FROM worker_sessions
            WHERE status = 'idle' AND parent_session = ? AND last_activity >= ?
            ORDER BY last_activity DESC LIMIT ?
            """,
            (parent_session, cutoff, limit),
        )
    else:
        rows = store.fetchall(
            """
            SELECT doc FROM worker_sessions
            WHERE status = 'idle' AND last_activity >= ?
            ORDER BY last_activity DESC LIMIT ?
            """,
            (cutoff, limit),
        )
    return [_strip_tz(loads_doc(r["doc"])) for r in rows]
