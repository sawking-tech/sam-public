"""SqliteArchiveRepo — таблица `sessions_archive` + FTS5 индекс по `content` (ADR-029, #15)."""
from __future__ import annotations

import re
import uuid
from datetime import datetime, timezone
from typing import Iterable

from ...sqlite_store import SqliteStore, dt_to_iso, dumps_doc, iso_to_dt, loads_doc
from ..archive_repo import COMPRESSED_REASONS

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions_archive (
    id             TEXT PRIMARY KEY,
    orig_id        TEXT,
    session_id     TEXT NOT NULL,
    archive_reason TEXT NOT NULL,
    timestamp      TEXT,
    archived_at    TEXT NOT NULL,
    content        TEXT NOT NULL DEFAULT '',
    doc            TEXT NOT NULL,
    UNIQUE (orig_id, archive_reason)
);
CREATE INDEX IF NOT EXISTS idx_archive_session_ts ON sessions_archive (session_id, timestamp DESC);
CREATE INDEX IF NOT EXISTS idx_archive_reason     ON sessions_archive (session_id, archive_reason, archived_at DESC);
CREATE VIRTUAL TABLE IF NOT EXISTS sessions_archive_fts USING fts5(
    content,
    content='sessions_archive',
    content_rowid='rowid'
);
CREATE TRIGGER IF NOT EXISTS trg_archive_fts_insert AFTER INSERT ON sessions_archive BEGIN
    INSERT INTO sessions_archive_fts(rowid, content) VALUES (new.rowid, new.content);
END;
CREATE TRIGGER IF NOT EXISTS trg_archive_fts_delete AFTER DELETE ON sessions_archive BEGIN
    INSERT INTO sessions_archive_fts(sessions_archive_fts, rowid, content) VALUES('delete', old.rowid, old.content);
END;
"""

_FTS_TOKEN_RE = re.compile(r"\w+", re.UNICODE)


def _fts_query(raw: str) -> str:
    tokens = _FTS_TOKEN_RE.findall(raw or "")
    return " OR ".join(f'"{t}"' for t in tokens)


class SqliteArchiveRepo:
    def __init__(self, store: SqliteStore | None) -> None:
        self._store = store
        if self._store is not None:
            self.ensure_indexes()

    def ensure_indexes(self) -> None:
        if self._store is not None:
            self._store.executescript(_SCHEMA)

    def archive_messages(self, session_id: str, messages: Iterable[dict], reason: str) -> int:
        if self._store is None:
            return 0
        msgs = list(messages)
        if not msgs:
            return 0
        now = datetime.now(timezone.utc)
        now_iso = dt_to_iso(now)
        inserted = 0
        with self._store.transaction() as conn:
            for m in msgs:
                doc_id = uuid.uuid4().hex
                orig_id = str(m.get("_id")) if m.get("_id") is not None else None
                content = str(m.get("content") or "")
                ts = m.get("timestamp")
                doc = {
                    "_id": doc_id,
                    "_orig_id": m.get("_id"),
                    "session_id": session_id,
                    "role": m.get("role"),
                    "content": content,
                    "timestamp": ts,
                    "msg_id": m.get("msg_id", ""),
                    "tool_name": m.get("tool_name"),
                    "tool_args": m.get("tool_args"),
                    "archived_at": now,
                    "archive_reason": reason,
                    **({"secret": True} if m.get("secret") else {}),
                    **({"who": m["who"]} if m.get("who") else {}),
                }
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO sessions_archive
                        (id, orig_id, session_id, archive_reason, timestamp, archived_at, content, doc)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (doc_id, orig_id, session_id, reason, dt_to_iso(ts), now_iso, content, dumps_doc(doc)),
                )
                if cur.rowcount:
                    inserted += 1
        return inserted

    def sessions_summary(self) -> list[dict]:
        if self._store is None:
            return []
        rows = self._store.fetchall(
            "SELECT session_id, MAX(timestamp) AS last_ts, COUNT(*) AS cnt FROM sessions_archive GROUP BY session_id"
        )
        return [
            {"id": r["session_id"], "last": iso_to_dt(r["last_ts"]), "count": int(r["cnt"])}
            for r in rows
        ]

    def last_compressed_at(self, session_id: str) -> datetime | None:
        if self._store is None:
            return None
        placeholders = ",".join("?" for _ in COMPRESSED_REASONS)
        row = self._store.fetchone(
            f"SELECT archived_at FROM sessions_archive WHERE session_id = ? "
            f"AND archive_reason IN ({placeholders}) ORDER BY archived_at DESC LIMIT 1",
            (session_id, *COMPRESSED_REASONS),
        )
        return iso_to_dt(row["archived_at"]) if row is not None else None

    def get_by_ids(self, ids) -> list[dict]:
        id_list = [str(x) for x in ids]
        if self._store is None or not id_list:
            return []
        placeholders = ",".join("?" for _ in id_list)
        rows = self._store.fetchall(
            f"SELECT doc FROM sessions_archive WHERE id IN ({placeholders})",
            tuple(id_list),
        )
        return [loads_doc(r["doc"]) for r in rows]

    def search(self, query: str = "", session_id: str = "", limit: int = 20) -> list[dict]:
        if self._store is None:
            return []
        limit = max(1, min(limit, 200))
        if query and query.strip():
            fts_q = _fts_query(query)
            if not fts_q:
                return []
            if session_id:
                rows = self._store.fetchall(
                    """
                    SELECT a.doc FROM sessions_archive a
                    JOIN sessions_archive_fts f ON a.rowid = f.rowid
                    WHERE sessions_archive_fts MATCH ? AND a.session_id = ?
                    ORDER BY bm25(sessions_archive_fts) ASC
                    LIMIT ?
                    """,
                    (fts_q, session_id, limit),
                )
            else:
                rows = self._store.fetchall(
                    """
                    SELECT a.doc FROM sessions_archive a
                    JOIN sessions_archive_fts f ON a.rowid = f.rowid
                    WHERE sessions_archive_fts MATCH ?
                    ORDER BY bm25(sessions_archive_fts) ASC
                    LIMIT ?
                    """,
                    (fts_q, limit),
                )
            return [loads_doc(r["doc"]) for r in rows]

        if session_id:
            rows = self._store.fetchall(
                "SELECT doc FROM sessions_archive WHERE session_id = ? ORDER BY timestamp DESC LIMIT ?",
                (session_id, limit),
            )
        else:
            rows = self._store.fetchall(
                "SELECT doc FROM sessions_archive ORDER BY timestamp DESC LIMIT ?",
                (limit,),
            )
        return [loads_doc(r["doc"]) for r in rows]
