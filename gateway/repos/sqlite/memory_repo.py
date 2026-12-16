"""SqliteMemoryRepo — таблица `memories` (аналог MemoryRepo на SQLite WAL + JSON1, ADR-029)."""
from __future__ import annotations

import re
import uuid
from datetime import datetime, timezone
from typing import Any

from ...sqlite_store import SqliteStore, dt_to_iso, dumps_doc, loads_doc

_SCHEMA = """
CREATE TABLE IF NOT EXISTS memories (
    id         TEXT PRIMARY KEY,
    archived   INTEGER NOT NULL DEFAULT 0,
    protected  INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    doc        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_memories_archived_created ON memories (archived, created_at DESC);
"""


def _norm_cmp(val: Any) -> Any:
    if isinstance(val, datetime):
        if val.tzinfo is None:
            return val.replace(tzinfo=timezone.utc)
        return val.astimezone(timezone.utc)
    return val


def _match_condition(actual: Any, cond: Any, exists: bool) -> bool:
    if isinstance(cond, dict):
        for op, expected in cond.items():
            if op == "$exists":
                if bool(expected) != exists:
                    return False
            elif op == "$ne":
                if actual == expected:
                    return False
            elif op == "$in":
                if isinstance(actual, list):
                    if not any(item in expected for item in actual):
                        return False
                elif actual not in expected:
                    return False
            elif op == "$nin":
                if isinstance(actual, list):
                    if any(item in expected for item in actual):
                        return False
                elif actual in expected:
                    return False
            elif op in ("$lt", "$lte", "$gt", "$gte"):
                if actual is None:
                    return False
                a, b = _norm_cmp(actual), _norm_cmp(expected)
                if op == "$lt" and not (a < b):
                    return False
                if op == "$lte" and not (a <= b):
                    return False
                if op == "$gt" and not (a > b):
                    return False
                if op == "$gte" and not (a >= b):
                    return False
            elif op == "$regex":
                flags = re.IGNORECASE if "i" in str(cond.get("$options", "")) else 0
                if not isinstance(actual, str) or re.search(str(expected), actual, flags) is None:
                    return False
            elif op == "$options":
                continue
        return True
    if isinstance(actual, list):
        return cond in actual
    return actual == cond


def _matches(doc: dict[str, Any], query: dict[str, Any]) -> bool:
    for key, cond in query.items():
        if key == "$or":
            if not any(_matches(doc, sub) for sub in cond):
                return False
        elif key == "$and":
            if not all(_matches(doc, sub) for sub in cond):
                return False
        else:
            exists = key in doc
            if not _match_condition(doc.get(key), cond, exists):
                return False
    return True


class SqliteMemoryRepo:
    def __init__(self, store: SqliteStore | None) -> None:
        self._store = store
        if self._store is not None:
            self._store.executescript(_SCHEMA)

    def insert(self, text: str, tags: list[str] | None = None,
               summary: str | None = None, author: str | None = None,
               questions: list[str] | None = None) -> str | None:
        if self._store is None:
            return None
        doc_id = uuid.uuid4().hex
        now = datetime.now(timezone.utc)
        doc: dict[str, Any] = {
            "_id": doc_id,
            "text": text,
            "tags": list(tags or []),
            "created_at": now,
        }
        if summary is not None:
            doc["summary"] = summary
        if author is not None:
            doc["author"] = author
        if questions:
            doc["questions"] = list(questions)
        self._store.execute(
            "INSERT INTO memories (id, archived, protected, created_at, doc) VALUES (?, 0, 0, ?, ?)",
            (doc_id, dt_to_iso(now), dumps_doc(doc)),
        )
        return doc_id

    def get_by_id(self, doc_id) -> dict | None:
        if self._store is None or not doc_id:
            return None
        row = self._store.fetchone("SELECT doc FROM memories WHERE id = ?", (str(doc_id),))
        return loads_doc(row["doc"]) if row is not None else None

    def find_many(self, query: dict | None = None, sort: list | None = None,
                  limit: int = 30) -> list[dict]:
        if self._store is None:
            return []
        rows = self._store.fetchall("SELECT doc FROM memories ORDER BY created_at DESC")
        docs = [loads_doc(r["doc"]) for r in rows]
        if query:
            docs = [d for d in docs if _matches(d, query)]
        if sort:
            for field, direction in reversed(sort):
                reverse = direction < 0
                docs.sort(key=lambda d, f=field: _norm_cmp(d.get(f)) or "", reverse=reverse)
        return docs[:limit] if limit else docs

    def find_one(self, query: dict) -> dict | None:
        found = self.find_many(query, limit=1)
        return found[0] if found else None

    def delete_by_id(self, doc_id, force: bool = False) -> bool:
        if self._store is None or not doc_id:
            return False
        if force:
            cur = self._store.execute("DELETE FROM memories WHERE id = ?", (str(doc_id),))
        else:
            cur = self._store.execute("DELETE FROM memories WHERE id = ? AND protected = 0", (str(doc_id),))
        return cur.rowcount > 0

    def update_by_id(self, doc_id, update: dict, force: bool = False) -> bool:
        if self._store is None or not doc_id:
            return False
        with self._store.transaction() as conn:
            row = conn.execute("SELECT protected, doc FROM memories WHERE id = ?", (str(doc_id),)).fetchone()
            if row is None or (not force and int(row["protected"]) != 0):
                return False
            doc = loads_doc(row["doc"])
            doc.update(update)
            archived = 1 if doc.get("archived") else 0
            protected = 1 if doc.get("protected") else 0
            cur = conn.execute(
                "UPDATE memories SET archived = ?, protected = ?, doc = ? WHERE id = ?",
                (archived, protected, dumps_doc(doc), str(doc_id)),
            )
            return cur.rowcount > 0

    def archive(self, doc_id) -> bool:
        return self.update_by_id(doc_id, {"archived": True, "archived_at": datetime.now(timezone.utc)})

    def unarchive(self, doc_id) -> bool:
        return self.update_by_id(doc_id, {"archived": False, "archived_at": None})

    def set_related(self, doc_id, related_ids: list[str]) -> bool:
        return self.update_by_id(doc_id, {"related_ids": list(related_ids)})

    def add_questions(self, doc_id, questions: list[str]) -> bool:
        if self._store is None or not doc_id or not questions:
            return False
        with self._store.transaction() as conn:
            row = conn.execute("SELECT doc FROM memories WHERE id = ?", (str(doc_id),)).fetchone()
            if row is None:
                return False
            doc = loads_doc(row["doc"])
            existing = list(doc.get("questions") or [])
            added = False
            for q in questions:
                if q not in existing:
                    existing.append(q)
                    added = True
            if not added:
                return False
            doc["questions"] = existing
            conn.execute("UPDATE memories SET doc = ? WHERE id = ?", (dumps_doc(doc), str(doc_id)))
            return True

    def add_related(self, doc_id, other_id: str) -> bool:
        if self._store is None or not doc_id:
            return False
        with self._store.transaction() as conn:
            row = conn.execute("SELECT doc FROM memories WHERE id = ?", (str(doc_id),)).fetchone()
            if row is None:
                return False
            doc = loads_doc(row["doc"])
            existing = list(doc.get("related_ids") or [])
            if other_id in existing:
                return False
            existing.append(other_id)
            doc["related_ids"] = existing
            conn.execute("UPDATE memories SET doc = ? WHERE id = ?", (dumps_doc(doc), str(doc_id)))
            return True

    def find_active(self, query: dict | None = None, **kwargs) -> list[dict]:
        q = dict(query or {})
        q["$or"] = list(q.get("$or") or []) + [
            {"archived": {"$exists": False}},
            {"archived": False},
        ]
        return self.find_many(q, **kwargs)
