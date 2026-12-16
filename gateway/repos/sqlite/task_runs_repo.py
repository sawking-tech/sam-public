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
