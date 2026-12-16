"""SqliteDialogueNotesRepo — таблица `dialogue_notes` (аналог DialogueNotesRepo на SQLite)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from ...sqlite_store import SqliteStore, dt_to_iso, dumps_doc, loads_doc
from ..dialogue_notes_repo import FIELDS

_SCHEMA = """
CREATE TABLE IF NOT EXISTS dialogue_notes (
    session_id TEXT PRIMARY KEY,
    version    INTEGER NOT NULL,
    updated_at TEXT NOT NULL,
    doc        TEXT NOT NULL
);
"""


class SqliteDialogueNotesRepo:
    def __init__(self, store: SqliteStore | None, max_age_s: float) -> None:
        self._store = store
        self._max_age = timedelta(seconds=max_age_s)
        if self._store is not None:
            self._store.executescript(_SCHEMA)

    def get(self, session_id: str, now: datetime | None = None) -> dict | None:
        if self._store is None:
            return None
        try:
            row = self._store.fetchone("SELECT doc FROM dialogue_notes WHERE session_id = ?", (session_id,))
        except Exception:
            return None
        if row is None:
            return None
        doc = loads_doc(row["doc"])
        updated = doc.get("updated_at")
        if updated is not None and updated.tzinfo is None:
            updated = updated.replace(tzinfo=timezone.utc)
        ref_now = now or datetime.now(timezone.utc)
        if ref_now.tzinfo is None:
            ref_now = ref_now.replace(tzinfo=timezone.utc)
        if updated is None or ref_now - updated > self._max_age:
            return None
        return doc

    def put(self, session_id: str, notes: dict, now: datetime | None = None) -> int:
        if self._store is None:
            return 0
        try:
            with self._store.transaction() as conn:
                old = conn.execute(
                    "SELECT version FROM dialogue_notes WHERE session_id = ?", (session_id,)
                ).fetchone()
                version = (int(old["version"]) if old else 0) + 1
                ts = now or datetime.now(timezone.utc)
                doc = {
                    "session_id": session_id,
                    **{k: notes.get(k, "") for k in FIELDS},
                    "version": version,
                    "updated_at": ts,
                }
                conn.execute(
                    """
                    INSERT INTO dialogue_notes (session_id, version, updated_at, doc)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(session_id) DO UPDATE SET
                        version = excluded.version,
                        updated_at = excluded.updated_at,
                        doc = excluded.doc
                    """,
                    (session_id, version, dt_to_iso(ts), dumps_doc(doc)),
                )
            return version
        except Exception:
            return 0
