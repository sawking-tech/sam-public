"""SqliteSessionMetaRepo — таблица `sessions_meta` (аналог SessionMetaRepo на SQLite)."""
from __future__ import annotations

from datetime import datetime, timezone

from ...sqlite_store import SqliteStore, dt_to_iso, dumps_doc, loads_doc

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions_meta (
    session_id TEXT PRIMARY KEY,
    updated_at TEXT NOT NULL,
    doc        TEXT NOT NULL
);
"""


class SqliteSessionMetaRepo:
    def __init__(self, store: SqliteStore | None) -> None:
        self._store = store
        if self._store is not None:
            self._store.executescript(_SCHEMA)

    def get(self, session_id: str) -> dict | None:
        if self._store is None:
            return None
        try:
            row = self._store.fetchone("SELECT doc FROM sessions_meta WHERE session_id = ?", (session_id,))
            return loads_doc(row["doc"]) if row is not None else None
        except Exception:
            return None

    def upsert_summary_cache(self, session_id: str, summary: str, compressed_up_to) -> None:
        if self._store is None:
            return
        try:
            ts = datetime.now(timezone.utc)
            doc = {
                "session_id": session_id,
                "summary": summary,
                "compressed_up_to": compressed_up_to,
                "updated_at": ts,
            }
            self._store.execute(
                """
                INSERT INTO sessions_meta (session_id, updated_at, doc)
                VALUES (?, ?, ?)
                ON CONFLICT(session_id) DO UPDATE SET
                    updated_at = excluded.updated_at,
                    doc = excluded.doc
                """,
                (session_id, dt_to_iso(ts), dumps_doc(doc)),
            )
        except Exception:
            pass

    def delete(self, session_id: str) -> None:
        if self._store is None:
            return
        try:
            self._store.execute("DELETE FROM sessions_meta WHERE session_id = ?", (session_id,))
        except Exception:
            pass

    def clear_all(self) -> None:
        if self._store is None:
            return
        try:
            self._store.execute("DELETE FROM sessions_meta")
        except Exception:
            pass
