"""SQLite-хранилище задач (`tasks`, ADR-029, #15)."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Optional

from ...sqlite_store import SqliteStore, dt_to_iso, dumps_doc, loads_doc

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    device TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    expires_at TEXT,
    doc TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tasks_status_created ON tasks(status, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_tasks_created ON tasks(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_tasks_expires ON tasks(expires_at);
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


def purge_expired(store: SqliteStore, now: datetime | None = None) -> int:
    _ensure(store)
    cutoff = dt_to_iso(now or datetime.utcnow())
    cur = store.execute(
        "DELETE FROM tasks WHERE expires_at IS NOT NULL AND expires_at < ?",
        (cutoff,),
    )
    return cur.rowcount


def save_task(store: SqliteStore, task: dict) -> str:
    _ensure(store)
    doc = {k: v for k, v in task.items() if k != "_id"}
    store.execute(
        """
        INSERT OR REPLACE INTO tasks (id, status, device, created_at, expires_at, doc)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            doc["id"],
            doc.get("status", "pending"),
            doc.get("device", ""),
            dt_to_iso(doc.get("created_at") or datetime.utcnow()),
            dt_to_iso(doc.get("expires_at")),
            dumps_doc(doc),
        ),
    )
    return doc["id"]


def get_task(store: SqliteStore, task_id: str) -> Optional[dict]:
    _ensure(store)
    row = store.fetchone("SELECT doc FROM tasks WHERE id = ?", (task_id,))
    return _strip_tz(loads_doc(row["doc"])) if row else None


def find_task(store: SqliteStore, task_id: str) -> Optional[dict]:
    _ensure(store)
    if len(task_id) >= 36:
        row = store.fetchone("SELECT doc FROM tasks WHERE id = ?", (task_id,))
    else:
        row = store.fetchone(
            "SELECT doc FROM tasks WHERE id LIKE ? ORDER BY created_at DESC LIMIT 1",
            (f"{task_id}%",),
        )
    return _strip_tz(loads_doc(row["doc"])) if row else None


def _update_doc(store: SqliteStore, task_id: str, mutator) -> bool:
    _ensure(store)
    with store.transaction() as conn:
        if len(task_id) >= 36:
            row = conn.execute("SELECT id, doc FROM tasks WHERE id = ?", (task_id,)).fetchone()
        else:
            row = conn.execute(
                "SELECT id, doc FROM tasks WHERE id LIKE ? ORDER BY created_at DESC LIMIT 1",
                (f"{task_id}%",),
            ).fetchone()
        if not row:
            return False
        doc = _strip_tz(loads_doc(row["doc"]))
        if mutator(doc) is False:
            return False
        conn.execute(
            """
            UPDATE tasks
            SET status = ?, device = ?, expires_at = ?, doc = ?
            WHERE id = ?
            """,
            (
                doc.get("status", "pending"),
                doc.get("device", ""),
                dt_to_iso(doc.get("expires_at")),
                dumps_doc(doc),
                row["id"],
            ),
        )
        return True


def update_fields(store: SqliteStore, task_id: str, fields: dict) -> bool:
    return update_and_inc(store, task_id, fields=fields)


def update_and_inc(
    store: SqliteStore,
    task_id: str,
    fields: dict | None = None,
    inc: dict[str, int] | None = None,
) -> bool:
    """Атомарно обновляет поля и инкрементирует счётчики документа задачи."""
    if not fields and not inc:
        return False

    def _mut(doc: dict) -> None:
        if fields:
            doc.update(fields)
        if inc:
            for key, delta in inc.items():
                doc[key] = int(doc.get(key) or 0) + delta

    return _update_doc(store, task_id, _mut)


def update_stage(store: SqliteStore, task_id: str, stage_idx: int, update: dict) -> bool:
    def _mut(doc: dict) -> bool:
        stages = doc.get("stages") or []
        if not (0 <= stage_idx < len(stages)):
            return False
        stages[stage_idx].update(update)
        return True

    return _update_doc(store, task_id, _mut)


def cancel_task(store: SqliteStore, task_id: str, ttl_failed_h: int) -> bool:
    now = datetime.utcnow()

    def _mut(doc: dict) -> bool:
        if doc.get("status") not in ("pending", "running"):
            return False
        doc["status"] = "cancelled"
        doc["error"] = "Отменено пользователем"
        doc["expires_at"] = now + timedelta(hours=ttl_failed_h)
        return True

    return _update_doc(store, task_id, _mut)


def add_question(store: SqliteStore, task_id: str, text: str) -> Optional[dict]:
    now = datetime.utcnow()
    result_holder: list[dict] = []

    def _mut(doc: dict) -> None:
        doc.setdefault("questions", []).append({"text": text, "at": now})
        result_holder.append(doc)

    if not _update_doc(store, task_id, _mut):
        return None
    return result_holder[0]


def list_tasks(
    store: SqliteStore,
    status: str | None = None,
    device: str | None = None,
    limit: int = 10,
) -> list[dict]:
    _ensure(store)
    clauses: list[str] = []
    params: list[Any] = []
    if status:
        clauses.append("status = ?")
        params.append(status)
    else:
        clauses.append("status IN ('pending', 'running')")
    if device:
        clauses.append("device = ?")
        params.append(device)
    sql = f"SELECT doc FROM tasks WHERE {' AND '.join(clauses)} ORDER BY created_at DESC LIMIT ?"
    params.append(limit)
    rows = store.fetchall(sql, tuple(params))
    return [_strip_tz(loads_doc(r["doc"])) for r in rows]


def list_finished_since(store: SqliteStore, since: datetime, limit: int = 10) -> list[dict]:
    _ensure(store)
    rows = store.fetchall(
        """
        SELECT doc FROM tasks
        WHERE status NOT IN ('pending', 'running') AND created_at >= ?
        ORDER BY created_at DESC LIMIT ?
        """,
        (dt_to_iso(since), limit),
    )
    return [_strip_tz(loads_doc(r["doc"])) for r in rows]


def recent_rows(store: SqliteStore, limit: int) -> list[dict]:
    _ensure(store)
    rows = store.fetchall(
        "SELECT doc FROM tasks ORDER BY created_at DESC LIMIT ?",
        (limit,),
    )
    return [_strip_tz(loads_doc(r["doc"])) for r in rows]


def list_pending_tasks(store: SqliteStore, device: str | None = None) -> list[dict]:
    _ensure(store)
    if device:
        rows = store.fetchall(
            "SELECT doc FROM tasks WHERE status IN ('pending', 'running') AND device = ? ORDER BY created_at ASC",
            (device,),
        )
    else:
        rows = store.fetchall(
            "SELECT doc FROM tasks WHERE status IN ('pending', 'running') ORDER BY created_at ASC"
        )
    return [_strip_tz(loads_doc(r["doc"])) for r in rows]


def _status_clause(statuses: tuple[str, ...] | list[str] | None) -> tuple[str, tuple[Any, ...]]:
    if not statuses:
        return "", ()
    placeholders = ", ".join("?" for _ in statuses)
    return f"WHERE status IN ({placeholders})", tuple(statuses)


def find_by_name(
    store: SqliteStore,
    name: str,
    statuses: tuple[str, ...] | list[str] | None = None,
) -> Optional[dict]:
    """Самая свежая задача по имени name (опционально с фильтром по статусам)."""
    _ensure(store)
    where, params = _status_clause(statuses)
    rows = store.fetchall(f"SELECT doc FROM tasks {where} ORDER BY created_at DESC", params)
    for row in rows:
        doc = _strip_tz(loads_doc(row["doc"]))
        if doc.get("name") == name:
            return doc
    return None


def list_by_statuses(
    store: SqliteStore,
    statuses: tuple[str, ...] | list[str],
    limit: int = 5,
) -> list[dict]:
    """Последние `limit` задач со статусом из `statuses`, свежие первыми."""
    if not statuses:
        return []
    _ensure(store)
    where, params = _status_clause(statuses)
    rows = store.fetchall(f"SELECT doc FROM tasks {where} ORDER BY created_at DESC LIMIT ?", (*params, limit))
    return [_strip_tz(loads_doc(r["doc"])) for r in rows]
