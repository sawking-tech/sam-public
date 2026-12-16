"""SQLite-хранилище очереди отложенных задач (`_deferred_tasks`, ADR-029, #15)."""
from __future__ import annotations

from datetime import datetime
from typing import Any

from ...sqlite_store import SqliteStore, dt_to_iso, dumps_doc, loads_doc

_SCHEMA = """
CREATE TABLE IF NOT EXISTS deferred_tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    status TEXT NOT NULL,
    queued_at TEXT NOT NULL,
    doc TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_deferred_status_queued ON deferred_tasks(status, queued_at ASC);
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


def enqueue(store: SqliteStore, params: dict, status: str, queued_at: datetime) -> str:
    _ensure(store)
    doc = {"params": params, "status": status, "queued_at": queued_at}
    cur = store.execute(
        "INSERT INTO deferred_tasks (status, queued_at, doc) VALUES (?, ?, ?)",
        (status, dt_to_iso(queued_at), dumps_doc(doc)),
    )
    return str(cur.lastrowid)


def pending_count(store: SqliteStore, status: str) -> int:
    _ensure(store)
    row = store.fetchone("SELECT COUNT(*) AS c FROM deferred_tasks WHERE status = ?", (status,))
    return int(row["c"]) if row else 0


def pending(store: SqliteStore, status: str) -> list[dict]:
    _ensure(store)
    rows = store.fetchall(
        "SELECT id, doc FROM deferred_tasks WHERE status = ? ORDER BY queued_at ASC, id ASC",
        (status,),
    )
    out = []
    for r in rows:
        doc = _strip_tz(loads_doc(r["doc"]))
        doc["_id"] = r["id"]
        out.append(doc)
    return out


def update_one(store: SqliteStore, doc_id: Any, fields: dict) -> None:
    _ensure(store)
    with store.transaction() as conn:
        row = conn.execute("SELECT doc FROM deferred_tasks WHERE id = ?", (int(doc_id),)).fetchone()
        if not row:
            return
        doc = _strip_tz(loads_doc(row["doc"]))
        doc.update(fields)
        conn.execute(
            "UPDATE deferred_tasks SET status = ?, doc = ? WHERE id = ?",
            (doc.get("status", "pending"), dumps_doc(doc), int(doc_id)),
        )
