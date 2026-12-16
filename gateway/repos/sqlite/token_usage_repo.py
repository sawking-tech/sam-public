"""SqliteTokenUsageRepo — таблица `token_usage` (аналог TokenUsageRepo на SQLite WAL + JSON1)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from ...sqlite_store import SqliteStore, dt_to_iso, dumps_doc, loads_doc
from ..token_usage_repo import TTL_DAYS

_SCHEMA = """
CREATE TABLE IF NOT EXISTS token_usage (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id  TEXT NOT NULL,
    role        TEXT NOT NULL,
    timestamp   TEXT NOT NULL,
    expires_at  TEXT NOT NULL,
    doc         TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_token_usage_session_role ON token_usage (session_id, role);
CREATE INDEX IF NOT EXISTS idx_token_usage_ts           ON token_usage (timestamp);
CREATE INDEX IF NOT EXISTS idx_token_usage_expires      ON token_usage (expires_at);
"""


class SqliteTokenUsageRepo:
    def __init__(self, store: SqliteStore | None, ttl_days: int = TTL_DAYS) -> None:
        self._store = store
        self._ttl_days = ttl_days
        if self._store is not None:
            self.ensure_indexes()

    def ensure_indexes(self) -> None:
        if self._store is not None:
            self._store.executescript(_SCHEMA)

    def record(self, doc: dict) -> None:
        if self._store is None:
            return
        copy = dict(doc)
        ts = copy.get("timestamp")
        if ts is None:
            ts = datetime.now(timezone.utc)
            copy["timestamp"] = ts
        ts_iso = dt_to_iso(ts) or datetime.now(timezone.utc).isoformat()
        ts_dt = ts if isinstance(ts, datetime) else datetime.fromisoformat(ts_iso)
        if ts_dt.tzinfo is None:
            ts_dt = ts_dt.replace(tzinfo=timezone.utc)
        exp_iso = (ts_dt + timedelta(days=self._ttl_days)).isoformat()
        self._store.execute(
            "INSERT INTO token_usage (session_id, role, timestamp, expires_at, doc) VALUES (?, ?, ?, ?, ?)",
            (str(copy.get("session_id") or ""), str(copy.get("role") or ""), ts_iso, exp_iso, dumps_doc(copy)),
        )

    def rows_since(self, since) -> list[dict]:
        if self._store is None:
            return []
        since_iso = dt_to_iso(since)
        rows = self._store.fetchall(
            "SELECT doc FROM token_usage WHERE timestamp >= ? ORDER BY timestamp ASC",
            (since_iso,),
        )
        return [loads_doc(r["doc"]) for r in rows]

    def rows_for_session(self, session_id: str) -> list[dict]:
        if self._store is None:
            return []
        rows = self._store.fetchall(
            "SELECT doc FROM token_usage WHERE session_id = ?",
            (session_id,),
        )
        return [loads_doc(r["doc"]) for r in rows]

    def totals_by_role(self, session_id: str) -> dict[str, dict]:
        if self._store is None:
            return {}
        rows = self._store.fetchall(
            "SELECT doc FROM token_usage WHERE session_id = ?",
            (session_id,),
        )
        out: dict[str, dict] = {}
        for r in rows:
            doc = loads_doc(r["doc"])
            row = out.setdefault(doc.get("role", ""), {
                "calls": 0, "calls_without_usage": 0,
                "input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0, "total_tokens": 0,
            })
            row["calls"] += 1
            if doc.get("total_tokens") is None:
                row["calls_without_usage"] += 1
                continue
            for key in ("input_tokens", "cached_input_tokens", "output_tokens", "total_tokens"):
                row[key] += doc.get(key) or 0
        return out

    def purge_expired(self, now: datetime | None = None) -> int:
        """Удаляет записи старше TTL (замена MongoDB TTL-индекса)."""
        if self._store is None:
            return 0
        cutoff = dt_to_iso(now or datetime.now(timezone.utc))
        cur = self._store.execute("DELETE FROM token_usage WHERE expires_at < ?", (cutoff,))
        return cur.rowcount
