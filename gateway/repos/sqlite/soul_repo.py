"""SqliteSoulRepo — таблица `soul` (аналог SoulRepo на SQLite с оптимистической блокировкой)."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime, timezone

from ...sqlite_store import SqliteStore, dt_to_iso, dumps_doc, loads_doc

_SCHEMA = """
CREATE TABLE IF NOT EXISTS soul (
    name       TEXT PRIMARY KEY,
    ord        INTEGER NOT NULL DEFAULT 0,
    version    INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL,
    author     TEXT NOT NULL,
    doc        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_soul_order ON soul (ord, name);
"""


def _now(now: datetime | None) -> datetime:
    return now or datetime.now(timezone.utc)


class SqliteSoulRepo:
    def __init__(self, store: SqliteStore | None, history_limit: int,
                 connect: Callable[[], SqliteStore | None] | None = None) -> None:
        self._store = store
        self._history_limit = history_limit
        self._connect = connect
        self._initialized = False
        if self._store is not None:
            self._ensure()

    def _ensure(self) -> None:
        if self._store is not None and not self._initialized:
            self._store.executescript(_SCHEMA)
            self._initialized = True

    def _db(self) -> SqliteStore | None:
        if self._store is None and self._connect is not None:
            self._store = self._connect()
        if self._store is not None:
            self._ensure()
        return self._store

    @property
    def available(self) -> bool:
        return self._db() is not None

    def load(self) -> dict[str, str]:
        db = self._db()
        assert db is not None
        rows = db.fetchall("SELECT name, doc FROM soul")
        return {r["name"]: loads_doc(r["doc"]).get("text", "") for r in rows}

    def names(self) -> set[str]:
        db = self._db()
        assert db is not None
        return {r["name"] for r in db.fetchall("SELECT name FROM soul")}

    def entries(self) -> list[dict]:
        db = self._db()
        assert db is not None
        rows = db.fetchall("SELECT doc FROM soul ORDER BY ord ASC, name ASC")
        out = []
        for r in rows:
            doc = loads_doc(r["doc"])
            doc.pop("text", None)
            doc.pop("history", None)
            out.append(doc)
        return out

    def get(self, name: str) -> dict | None:
        db = self._db()
        assert db is not None
        row = db.fetchone("SELECT doc FROM soul WHERE name = ?", (name,))
        if row is None:
            return None
        doc = loads_doc(row["doc"])
        doc.pop("history", None)
        return doc

    def history(self, name: str) -> list[dict]:
        db = self._db()
        assert db is not None
        row = db.fetchone("SELECT doc FROM soul WHERE name = ?", (name,))
        if row is None:
            return []
        doc = loads_doc(row["doc"])
        current = {k: doc.get(k) for k in ("version", "text", "updated_at", "author")}
        return [current, *reversed(doc.get("history") or [])]

    def insert_missing(self, entries: Mapping[str, str], order: Mapping[str, int], author: str,
                       extra: Mapping[str, Mapping] | None = None, now: datetime | None = None) -> list[str]:
        db = self._db()
        assert db is not None
        inserted: list[str] = []
        with db.transaction() as conn:
            for name, text in entries.items():
                ts = _now(now)
                ord_val = int(order.get(name, 0))
                doc = {
                    "_id": name,
                    "text": text,
                    "order": ord_val,
                    "version": 1,
                    "updated_at": ts,
                    "author": author,
                    "history": [],
                    **((extra or {}).get(name) or {}),
                }
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO soul (name, ord, version, updated_at, author, doc)
                    VALUES (?, ?, 1, ?, ?, ?)
                    """,
                    (name, ord_val, dt_to_iso(ts), author, dumps_doc(doc)),
                )
                if cur.rowcount:
                    inserted.append(name)
        return inserted

    def version(self, name: str) -> int:
        db = self._db()
        assert db is not None
        row = db.fetchone("SELECT version FROM soul WHERE name = ?", (name,))
        return int(row["version"]) if row is not None else 0

    def seed_state(self) -> dict[str, dict]:
        db = self._db()
        assert db is not None
        rows = db.fetchall("SELECT name, doc FROM soul")
        out: dict[str, dict] = {}
        for r in rows:
            doc = loads_doc(r["doc"])
            out[r["name"]] = {
                "_id": r["name"],
                **{k: doc[k] for k in ("text", "version", "author", "seed_hash") if k in doc},
            }
        return out

    def delete(self, names: list[str]) -> list[str]:
        db = self._db()
        assert db is not None
        removed: list[str] = []
        with db.transaction() as conn:
            for name in names:
                if conn.execute("DELETE FROM soul WHERE name = ?", (name,)).rowcount:
                    removed.append(name)
        return removed

    def set_fields(self, name: str, fields: Mapping) -> None:
        db = self._db()
        assert db is not None
        with db.transaction() as conn:
            row = conn.execute("SELECT doc FROM soul WHERE name = ?", (name,)).fetchone()
            if row is None:
                return
            doc = loads_doc(row["doc"])
            doc.update(dict(fields))
            conn.execute(
                "UPDATE soul SET ord = ?, doc = ? WHERE name = ?",
                (int(doc.get("order") or 0), dumps_doc(doc), name),
            )

    def put(self, name: str, text: str, author: str, expected: int, now: datetime | None = None,
            extra: Mapping | None = None) -> int:
        db = self._db()
        assert db is not None
        with db.transaction() as conn:
            row = conn.execute("SELECT version, doc FROM soul WHERE name = ?", (name,)).fetchone()
            if row is None:
                return 0
            version = int(row["version"])
            if version != expected:
                return 0
            doc = loads_doc(row["doc"])
            previous = {
                "version": version,
                "text": doc.get("text", ""),
                "updated_at": doc.get("updated_at"),
                "author": doc.get("author", ""),
            }
            history = list(doc.get("history") or [])
            history.append(previous)
            if self._history_limit > 0:
                history = history[-self._history_limit:]
            else:
                history = []
            ts = _now(now)
            new_version = version + 1
            doc.update({
                "text": text,
                "version": new_version,
                "updated_at": ts,
                "author": author,
                "history": history,
                **(extra or {}),
            })
            cur = conn.execute(
                """
                UPDATE soul SET version = ?, updated_at = ?, author = ?, doc = ?
                WHERE name = ? AND version = ?
                """,
                (new_version, dt_to_iso(ts), author, dumps_doc(doc), name, version),
            )
            return new_version if cur.rowcount else 0
