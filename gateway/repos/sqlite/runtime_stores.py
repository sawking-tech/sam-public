"""SQLite-хранилища служебного runtime-состояния: SelfConfig, DreamLock, WorkflowStore (ADR-029, #15)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from ...sqlite_store import SqliteStore, dt_to_iso, dumps_doc, iso_to_dt, loads_doc

_SCHEMA = """
CREATE TABLE IF NOT EXISTS self_config (
    id TEXT PRIMARY KEY,
    doc TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS dream_lock (
    id TEXT PRIMARY KEY,
    until TEXT,
    last_run TEXT
);
CREATE TABLE IF NOT EXISTS workflows_state (
    id TEXT PRIMARY KEY,
    doc TEXT NOT NULL
);
"""


def _ensure(store: SqliteStore) -> None:
    store.executescript(_SCHEMA)


def load_self_config(store: SqliteStore) -> dict[str, Any] | None:
    _ensure(store)
    row = store.fetchone("SELECT doc FROM self_config WHERE id = 'current'")
    return loads_doc(row["doc"]) if row else None


def save_self_config(store: SqliteStore, values: dict[str, Any]) -> None:
    _ensure(store)
    store.execute(
        "INSERT OR REPLACE INTO self_config (id, doc) VALUES ('current', ?)",
        (dumps_doc({"_id": "current", **values}),),
    )


class SqliteDreamLock:
    """Блокировка ночной консолидации памяти в SQLite — аналог `dream.MongoLock`."""

    LOCK_ID = "lock"

    def __init__(self, store: SqliteStore, lock_ttl: timedelta = timedelta(hours=1)) -> None:
        self._store = store
        self._ttl = lock_ttl
        _ensure(store)

    def last_run(self) -> datetime | None:
        row = self._store.fetchone("SELECT last_run FROM dream_lock WHERE id = ?", (self.LOCK_ID,))
        if not row or not row["last_run"]:
            return None
        dt = iso_to_dt(row["last_run"])
        return dt.replace(tzinfo=None) if dt and dt.tzinfo is not None else dt

    def acquire(self, now: datetime) -> bool:
        now_iso = dt_to_iso(now)
        until_iso = dt_to_iso(now + self._ttl)
        with self._store.transaction(immediate=True) as conn:
            row = conn.execute("SELECT until FROM dream_lock WHERE id = ?", (self.LOCK_ID,)).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO dream_lock (id, until, last_run) VALUES (?, ?, NULL)",
                    (self.LOCK_ID, until_iso),
                )
                return True
            if row["until"] is not None and row["until"] >= now_iso:
                return False
            conn.execute(
                "UPDATE dream_lock SET until = ? WHERE id = ?",
                (until_iso, self.LOCK_ID),
            )
            return True

    def release(self, now: datetime) -> None:
        self._store.execute(
            """
            INSERT INTO dream_lock (id, until, last_run) VALUES (?, NULL, ?)
            ON CONFLICT(id) DO UPDATE SET until = NULL, last_run = excluded.last_run
            """,
            (self.LOCK_ID, dt_to_iso(now)),
        )


def _aware(value: Any) -> Any:
    if isinstance(value, datetime) and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc).astimezone()
    if isinstance(value, datetime):
        return value.astimezone()
    return value


class SqliteWorkflowStore:
    """Хранилище расписания и аренды тика workflow в SQLite — аналог `workflows.MongoStore`."""

    LEASE_ID = "_lease"

    def __init__(self, store: SqliteStore) -> None:
        self._store = store
        _ensure(store)

    def acquire_lease(self, owner: str, now: datetime, ttl_s: float) -> bool:
        now_iso = dt_to_iso(now)
        until_iso = dt_to_iso(now + timedelta(seconds=ttl_s))
        with self._store.transaction(immediate=True) as conn:
            row = conn.execute("SELECT doc FROM workflows_state WHERE id = ?", (self.LEASE_ID,)).fetchone()
            if row is not None:
                doc = loads_doc(row["doc"])
                until = dt_to_iso(doc.get("until"))
                if doc.get("owner") != owner and until is not None and until >= now_iso:
                    return False
            conn.execute(
                "INSERT OR REPLACE INTO workflows_state (id, doc) VALUES (?, ?)",
                (self.LEASE_ID, dumps_doc({"_id": self.LEASE_ID, "owner": owner, "until": until_iso})),
            )
            return True

    def get(self, name: str) -> dict[str, Any]:
        row = self._store.fetchone("SELECT doc FROM workflows_state WHERE id = ?", (name,))
        if not row:
            return {}
        return {k: _aware(v) for k, v in loads_doc(row["doc"]).items()}

    def advance(self, name: str, next_run: datetime | None, last_run: datetime | None) -> None:
        with self._store.transaction(immediate=True) as conn:
            row = conn.execute("SELECT doc FROM workflows_state WHERE id = ?", (name,)).fetchone()
            doc = loads_doc(row["doc"]) if row else {"_id": name}
            doc["next_run"] = next_run
            doc["last_run"] = last_run
            conn.execute(
                "INSERT OR REPLACE INTO workflows_state (id, doc) VALUES (?, ?)",
                (name, dumps_doc(doc)),
            )

    def set_gate(self, name: str, digest: str) -> None:
        with self._store.transaction(immediate=True) as conn:
            row = conn.execute("SELECT doc FROM workflows_state WHERE id = ?", (name,)).fetchone()
            doc = loads_doc(row["doc"]) if row else {"_id": name}
            doc["gate"] = digest
            conn.execute(
                "INSERT OR REPLACE INTO workflows_state (id, doc) VALUES (?, ?)",
                (name, dumps_doc(doc)),
            )

    def load_all(self) -> dict[str, dict[str, Any]]:
        rows = self._store.fetchall(
            "SELECT id, doc FROM workflows_state WHERE id != ?",
            (self.LEASE_ID,),
        )
        return {r["id"]: {k: _aware(v) for k, v in loads_doc(r["doc"]).items()} for r in rows}

    def advance_many(self, items: list[tuple[str, Any, Any]]) -> None:
        if not items:
            return
        with self._store.transaction(immediate=True) as conn:
            for name, next_run, last_run in items:
                row = conn.execute("SELECT doc FROM workflows_state WHERE id = ?", (name,)).fetchone()
                doc = loads_doc(row["doc"]) if row else {"_id": name}
                doc["next_run"] = next_run
                doc["last_run"] = last_run
                conn.execute(
                    "INSERT OR REPLACE INTO workflows_state (id, doc) VALUES (?, ?)",
                    (name, dumps_doc(doc)),
                )
