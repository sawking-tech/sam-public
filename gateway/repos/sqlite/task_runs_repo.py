"""SqliteTaskRunsRepo — таблица `task_runs` (аналог TaskRunsRepo на SQLite)."""
from __future__ import annotations

from ...sqlite_store import SqliteStore, dt_to_iso, dumps_doc, loads_doc
from ..task_runs_repo import RECENT_LIMIT

_SCHEMA = """
CREATE TABLE IF NOT EXISTS task_runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id     TEXT NOT NULL,
    source      TEXT NOT NULL,
    model       TEXT NOT NULL,
    tier        TEXT NOT NULL,
    status      TEXT NOT NULL,
    finished_at TEXT NOT NULL,
    doc         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_task_runs_finished ON task_runs (finished_at DESC);
CREATE INDEX IF NOT EXISTS idx_task_runs_model    ON task_runs (source, model, tier, finished_at DESC);
"""


class SqliteTaskRunsRepo:
    def __init__(self, store: SqliteStore | None) -> None:
        self._store = store
        if self._store is not None:
            self.ensure_indexes()

    def ensure_indexes(self) -> None:
        if self._store is not None:
            self._store.executescript(_SCHEMA)

    def record(self, doc: dict) -> None:
        if self._store is None:
            return
        copy = dict(doc)
        finished = dt_to_iso(copy.get("finished_at")) or ""
        self._store.execute(
            """
            INSERT INTO task_runs (task_id, source, model, tier, status, finished_at, doc)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(copy.get("task_id") or ""),
                str(copy.get("source") or ""),
                str(copy.get("model") or ""),
                str(copy.get("tier") or ""),
                str(copy.get("status") or ""),
                finished,
                dumps_doc(copy),
            ),
        )

    def recent(self, limit: int = RECENT_LIMIT) -> list[dict]:
        if self._store is None:
            return []
        rows = self._store.fetchall(
            "SELECT doc FROM task_runs ORDER BY finished_at DESC, id DESC LIMIT ?",
            (limit,),
        )
        return [loads_doc(r["doc"]) for r in rows]

    def last_for_task(self, task_id: str) -> dict | None:
        if self._store is None:
            return None
        row = self._store.fetchone(
            "SELECT doc FROM task_runs WHERE task_id = ? ORDER BY finished_at DESC, id DESC LIMIT 1",
            (task_id,),
        )
        return loads_doc(row["doc"]) if row else None

    def mark_last_done_as(self, task_id: str, done_status: str, new_status: str) -> bool:
        if self._store is None:
            return False
        with self._store.transaction() as conn:
            row = conn.execute(
                "SELECT id, doc FROM task_runs WHERE task_id = ? AND status = ? ORDER BY finished_at DESC, id DESC LIMIT 1",
                (task_id, done_status),
            ).fetchone()
            if not row:
                return False
            doc = loads_doc(row["doc"])
            doc["status"] = new_status
            conn.execute(
                "UPDATE task_runs SET status = ?, doc = ? WHERE id = ?",
                (new_status, dumps_doc(doc), row["id"]),
            )
            return True

    def sum_cost_for_task(self, task_id: str) -> float:
        if self._store is None:
            return 0.0
        rows = self._store.fetchall("SELECT doc FROM task_runs WHERE task_id = ?", (task_id,))
        return sum((loads_doc(r["doc"]).get("cost_usd") or 0.0) for r in rows)
