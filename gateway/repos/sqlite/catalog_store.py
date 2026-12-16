"""SQLite-хранилище каталога сущностей дома (`catalog`, ADR-029, #15)."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Optional

from ...sqlite_store import SqliteStore, dt_to_iso, dumps_doc, loads_doc

_SCHEMA = """
CREATE TABLE IF NOT EXISTS catalog (
    type TEXT NOT NULL,
    name TEXT NOT NULL,
    last_seen TEXT,
    online INTEGER NOT NULL DEFAULT 0,
    doc TEXT NOT NULL,
    PRIMARY KEY (type, name)
);
CREATE INDEX IF NOT EXISTS idx_catalog_type_seen ON catalog(type, last_seen);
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


def upsert(store: SqliteStore, entity_type: str, name: str, data: dict) -> dict:
    _ensure(store)
    key_name = name.lower()
    payload = dict(data)
    display_name = payload.pop("display_name", name)
    now = datetime.utcnow()
    with store.transaction() as conn:
        row = conn.execute(
            "SELECT doc FROM catalog WHERE type = ? AND name = ?",
            (entity_type, key_name),
        ).fetchone()
        existing = _strip_tz(loads_doc(row["doc"])) if row else {}
        created_at = existing.get("created_at", now)
        doc = {
            **existing,
            "type": entity_type,
            "name": key_name,
            "display_name": display_name,
            **payload,
            "created_at": created_at,
            "updated_at": now,
        }
        conn.execute(
            """
            INSERT INTO catalog (type, name, last_seen, online, doc)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(type, name) DO UPDATE SET
                last_seen = excluded.last_seen,
                online = excluded.online,
                doc = excluded.doc
            """,
            (
                entity_type,
                key_name,
                dt_to_iso(doc.get("last_seen")),
                1 if doc.get("online") else 0,
                dumps_doc(doc),
            ),
        )
    return doc


def get(store: SqliteStore, entity_type: str, name: str) -> Optional[dict]:
    _ensure(store)
    row = store.fetchone(
        "SELECT doc FROM catalog WHERE type = ? AND name = ?",
        (entity_type, name.lower()),
    )
    return _strip_tz(loads_doc(row["doc"])) if row else None


def delete(store: SqliteStore, entity_type: str, name: str) -> bool:
    _ensure(store)
    cur = store.execute(
        "DELETE FROM catalog WHERE type = ? AND name = ?",
        (entity_type, name.lower()),
    )
    return cur.rowcount > 0


def list_all(store: SqliteStore, entity_type: str | None = None) -> list[dict]:
    _ensure(store)
    if entity_type:
        rows = store.fetchall("SELECT doc FROM catalog WHERE type = ?", (entity_type,))
    else:
        rows = store.fetchall("SELECT doc FROM catalog")
    return [_strip_tz(loads_doc(r["doc"])) for r in rows]


def heartbeat(store: SqliteStore, name: str, presence_score: float = 0) -> None:
    _ensure(store)
    key_name = name.lower()
    now = datetime.utcnow()
    with store.transaction() as conn:
        row = conn.execute(
            "SELECT doc FROM catalog WHERE type = 'device' AND name = ?",
            (key_name,),
        ).fetchone()
        if not row:
            return
        doc = _strip_tz(loads_doc(row["doc"]))
        doc["last_seen"] = now
        doc["online"] = True
        doc["presence_score"] = presence_score
        conn.execute(
            "UPDATE catalog SET last_seen = ?, online = 1, doc = ? WHERE type = 'device' AND name = ?",
            (dt_to_iso(now), dumps_doc(doc), key_name),
        )


def mark_offline(store: SqliteStore, name: str) -> None:
    _ensure(store)
    key_name = name.lower()
    with store.transaction() as conn:
        row = conn.execute(
            "SELECT doc FROM catalog WHERE type = 'device' AND name = ?",
            (key_name,),
        ).fetchone()
        if not row:
            return
        doc = _strip_tz(loads_doc(row["doc"]))
        doc["online"] = False
        conn.execute(
            "UPDATE catalog SET online = 0, doc = ? WHERE type = 'device' AND name = ?",
            (dumps_doc(doc), key_name),
        )


def get_online_devices(store: SqliteStore, offline_after: timedelta) -> list[dict]:
    _ensure(store)
    cutoff = dt_to_iso(datetime.utcnow() - offline_after)
    rows = store.fetchall(
        "SELECT doc FROM catalog WHERE type = 'device' AND last_seen IS NOT NULL AND last_seen >= ?",
        (cutoff,),
    )
    return [_strip_tz(loads_doc(r["doc"])) for r in rows]
