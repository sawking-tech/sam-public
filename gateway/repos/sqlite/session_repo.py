"""SqliteSessionRepo — таблица `sessions` (аналог SessionRepo на SQLite WAL + JSON1, ADR-029)."""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Iterable

from ...sqlite_store import SqliteStore, dt_to_iso, dumps_doc, iso_to_dt, loads_doc
from ..session_repo import IGNORE, SUMMARY_CHANNEL, THOUGHTS_CHANNEL

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id              TEXT PRIMARY KEY,
    session_id      TEXT NOT NULL,
    role            TEXT NOT NULL DEFAULT '',
    timestamp       TEXT NOT NULL DEFAULT '',
    is_summary      INTEGER NOT NULL DEFAULT 0,
    summary_channel TEXT NOT NULL DEFAULT '',
    ignored         INTEGER NOT NULL DEFAULT 0,
    doc             TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sessions_ts_id      ON sessions (timestamp DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_sessions_sess_ts_id ON sessions (session_id, timestamp DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_sessions_visible    ON sessions (session_id, ignored, is_summary, timestamp DESC);
"""


def _new_id() -> str:
    return uuid.uuid4().hex


def _norm_dt(val: Any) -> datetime:
    if isinstance(val, datetime):
        return val if val.tzinfo is not None else val.replace(tzinfo=timezone.utc)
    if isinstance(val, str) and val:
        dt = iso_to_dt(val)
        if dt is not None:
            return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)
    return datetime.min.replace(tzinfo=timezone.utc)


class SqliteSessionRepo:
    def __init__(self, store: SqliteStore | None, scrub: Callable[[Any], Any] | None = None) -> None:
        self._store = store
        self._scrub = scrub or (lambda doc: doc)
        if self._store is not None:
            self.ensure_indexes()

    def ensure_indexes(self) -> None:
        if self._store is not None:
            self._store.executescript(_SCHEMA)

    def insert_raw(self, doc: dict) -> str | None:
        if self._store is None:
            return None
        return self._insert_one(doc)

    def _insert_one(self, doc: dict) -> str:
        clean = dict(self._scrub(doc))
        doc_id = str(clean.get("_id") or _new_id())
        clean["_id"] = doc_id
        ts_iso = dt_to_iso(clean.get("timestamp")) or ""
        self._store.execute(
            """
            INSERT INTO sessions (id, session_id, role, timestamp, is_summary, summary_channel, ignored, doc)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                doc_id,
                str(clean.get("session_id") or ""),
                str(clean.get("role") or ""),
                ts_iso,
                1 if clean.get("is_summary") else 0,
                str(clean.get(SUMMARY_CHANNEL) or ""),
                1 if IGNORE in clean else 0,
                dumps_doc(clean),
            ),
        )
        return doc_id

    def get_recent(self, session_id: str, limit: int = 20, summaries: int | None = None,
                   thought_summaries: int = 0) -> list[dict]:
        if self._store is None:
            return []
        if summaries is None:
            rows = self._store.fetchall(
                "SELECT doc FROM sessions WHERE session_id = ? AND ignored = 0 "
                "ORDER BY timestamp DESC, rowid DESC LIMIT ?",
                (session_id, limit),
            )
            docs = [loads_doc(r["doc"]) for r in rows]
        else:
            r_msgs = self._store.fetchall(
                "SELECT rowid, doc FROM sessions WHERE session_id = ? AND ignored = 0 AND is_summary = 0 "
                "ORDER BY timestamp DESC, rowid DESC LIMIT ?",
                (session_id, limit),
            )
            r_talk = self._store.fetchall(
                "SELECT rowid, doc FROM sessions WHERE session_id = ? AND ignored = 0 AND is_summary = 1 "
                "AND summary_channel != ? ORDER BY timestamp DESC, rowid DESC LIMIT ?",
                (session_id, THOUGHTS_CHANNEL, summaries),
            )
            merged: list[tuple[int, dict]] = [
                (int(r["rowid"]), loads_doc(r["doc"])) for r in r_msgs
            ] + [
                (int(r["rowid"]), loads_doc(r["doc"])) for r in r_talk
            ]
            if thought_summaries:
                r_th = self._store.fetchall(
                    "SELECT rowid, doc FROM sessions WHERE session_id = ? AND ignored = 0 AND is_summary = 1 "
                    "AND summary_channel = ? ORDER BY timestamp DESC, rowid DESC LIMIT ?",
                    (session_id, THOUGHTS_CHANNEL, thought_summaries),
                )
                merged += [(int(r["rowid"]), loads_doc(r["doc"])) for r in r_th]
            merged.sort(key=lambda pair: (_norm_dt(pair[1].get("timestamp")), pair[0]))
            return [doc for _, doc in merged]
        return list(reversed(docs))

    def active_summaries(self, session_id: str, channel: str | None = None) -> list[dict]:
        if self._store is None:
            return []
        if channel is None:
            rows = self._store.fetchall(
                "SELECT doc FROM sessions WHERE session_id = ? AND is_summary = 1 AND ignored = 0 "
                "ORDER BY timestamp ASC, id ASC",
                (session_id,),
            )
        elif channel == THOUGHTS_CHANNEL:
            rows = self._store.fetchall(
                "SELECT doc FROM sessions WHERE session_id = ? AND is_summary = 1 AND ignored = 0 "
                "AND summary_channel = ? ORDER BY timestamp ASC, id ASC",
                (session_id, THOUGHTS_CHANNEL),
            )
        else:
            rows = self._store.fetchall(
                "SELECT doc FROM sessions WHERE session_id = ? AND is_summary = 1 AND ignored = 0 "
                "AND summary_channel != ? ORDER BY timestamp ASC, id ASC",
                (session_id, THOUGHTS_CHANNEL),
            )
        return [loads_doc(r["doc"]) for r in rows]

    def recent_for_monitor(self, limit: int, hidden_limit: int, before=None, session: str | None = None,
                           before_id=None) -> list[dict]:
        if self._store is None:
            return []
        where: list[str] = []
        params: list[Any] = []
        if session:
            where.append("session_id = ?")
            params.append(session)
        if before is not None:
            b_iso = dt_to_iso(before)
            if before_id is not None:
                where.append("(timestamp < ? OR (timestamp = ? AND id < ?))")
                params.extend([b_iso, b_iso, str(before_id)])
            else:
                where.append("timestamp < ?")
                params.append(b_iso)

        vis_where = " AND ".join(["ignored = 0", *where])
        vis_rows = self._store.fetchall(
            f"SELECT doc, timestamp, id FROM sessions WHERE {vis_where} ORDER BY timestamp DESC, id DESC LIMIT ?",
            (*params, limit),
        )
        visible = [loads_doc(r["doc"]) for r in vis_rows]

        hid_conds = ["ignored = 1", *where]
        hid_params = list(params)
        if len(vis_rows) == limit and vis_rows[-1]["timestamp"]:
            edge_ts, edge_id = vis_rows[-1]["timestamp"], vis_rows[-1]["id"]
            hid_conds.append("(timestamp > ? OR (timestamp = ? AND id >= ?))")
            hid_params.extend([edge_ts, edge_ts, edge_id])
        hid_rows = self._store.fetchall(
            f"SELECT doc FROM sessions WHERE {' AND '.join(hid_conds)} ORDER BY timestamp DESC, id DESC LIMIT ?",
            (*hid_params, hidden_limit),
        )
        return visible + [loads_doc(r["doc"]) for r in hid_rows]

    def get_all_for_compression(self, session_id: str) -> list[dict]:
        if self._store is None:
            return []
        keep = {
            "_id", "role", "content", "timestamp", "msg_id", "tool_name", "tool_args", "tool_calls", "linger",
            "is_summary", "compression_level", "summary_channel", "time_from", "time_to", "time_range",
            "ts_from", "ts_to", "source_msgs", "topics", "pinned", "ref_count", "protected",
        }
        rows = self._store.fetchall(
            "SELECT doc FROM sessions WHERE session_id = ? AND ignored = 0 ORDER BY timestamp ASC, id ASC",
            (session_id,),
        )
        return [{k: v for k, v in loads_doc(r["doc"]).items() if k in keep} for r in rows]

    def get_all_full(self, session_id: str) -> list[dict]:
        if self._store is None:
            return []
        rows = self._store.fetchall(
            "SELECT doc FROM sessions WHERE session_id = ? ORDER BY timestamp ASC, id ASC",
            (session_id,),
        )
        return [loads_doc(r["doc"]) for r in rows]

    def distinct_session_ids(self) -> list[str]:
        if self._store is None:
            return []
        rows = self._store.fetchall("SELECT DISTINCT session_id FROM sessions ORDER BY session_id ASC")
        return [r["session_id"] for r in rows]

    def sessions_summary(self) -> list[dict]:
        if self._store is None:
            return []
        rows = self._store.fetchall(
            "SELECT session_id, MAX(timestamp) AS last_ts, COUNT(*) AS cnt FROM sessions GROUP BY session_id"
        )
        return [
            {"id": r["session_id"], "last": iso_to_dt(r["last_ts"]) if r["last_ts"] else None, "count": int(r["cnt"])}
            for r in rows
        ]

    def insert(self, doc: dict) -> None:
        if self._store is None:
            return
        try:
            self._insert_one(doc)
        except Exception:
            pass

    def insert_summary(self, doc: dict) -> str:
        assert self._store is not None
        return self._insert_one(doc)

    def hide_ids(self, ids: Iterable, reason: str) -> int:
        id_list = [str(x) for x in ids]
        if self._store is None or not id_list:
            return 0
        modified = 0
        with self._store.transaction() as conn:
            for doc_id in id_list:
                row = conn.execute("SELECT doc FROM sessions WHERE id = ?", (doc_id,)).fetchone()
                if row is None:
                    continue
                doc = loads_doc(row["doc"])
                doc[IGNORE] = reason
                cur = conn.execute("UPDATE sessions SET ignored = 1, doc = ? WHERE id = ?", (dumps_doc(doc), doc_id))
                modified += cur.rowcount
        return modified

    def extend_summary(self, summary_id, time_to: str, time_range: str,
                       ts_to: str | None = None, source_msgs: int | None = None) -> None:
        if self._store is None:
            return
        with self._store.transaction() as conn:
            row = conn.execute("SELECT doc FROM sessions WHERE id = ?", (str(summary_id),)).fetchone()
            if row is None:
                return
            doc = loads_doc(row["doc"])
            doc["time_to"] = time_to
            doc["time_range"] = time_range
            if ts_to is not None:
                doc["ts_to"] = ts_to
            if source_msgs is not None:
                doc["source_msgs"] = source_msgs
            conn.execute("UPDATE sessions SET doc = ? WHERE id = ?", (dumps_doc(doc), str(summary_id)))

    def ignore_last(self, session_id: str, reason: str, roles: tuple[str, ...] = ("assistant",),
                    count: int = 1) -> list[str]:
        if self._store is None or not roles:
            return []
        placeholders = ",".join("?" for _ in roles)
        rows = self._store.fetchall(
            f"SELECT id, doc FROM sessions WHERE session_id = ? AND ignored = 0 AND role IN ({placeholders}) "
            f"ORDER BY timestamp DESC, id DESC LIMIT ?",
            (session_id, *roles, count),
        )
        if not rows:
            return []
        self.hide_ids([r["id"] for r in rows], reason)
        return [loads_doc(r["doc"]).get("msg_id", "") for r in rows]

    def ignore_reply(self, session_id: str, text: str, reason: str, lookback: int = 20) -> list[str]:
        needle = (text or "").strip()
        if self._store is None or not needle:
            return []
        rows = self._store.fetchall(
            "SELECT id, doc FROM sessions WHERE session_id = ? AND ignored = 0 AND role = 'assistant' "
            "ORDER BY timestamp DESC, id DESC LIMIT ?",
            (session_id, lookback),
        )
        for r in rows:
            doc = loads_doc(r["doc"])
            if str(doc.get("content") or "").strip() == needle:
                self.hide_ids([r["id"]], reason)
                return [doc.get("msg_id", "")]
        return []

    def upsert_summary(self, msg_id, summary_text: str, time_from: str, time_to: str, time_range: str,
                       compression_level: int = 1, channel: str | None = None,
                       ts_from: str = "", ts_to: str = "", source_msgs: int = 0) -> None:
        if self._store is None:
            return
        with self._store.transaction() as conn:
            row = conn.execute("SELECT doc FROM sessions WHERE id = ?", (str(msg_id),)).fetchone()
            if row is None:
                return
            doc = loads_doc(row["doc"])
            for k in ("linger", "tool_name", "tool_args", "tool_calls"):
                doc.pop(k, None)
            doc.update({
                "role": "summary",
                "content": self._scrub(summary_text),
                "time_from": time_from,
                "time_to": time_to,
                "time_range": time_range,
                "is_summary": True,
                "compression_level": compression_level,
                **({SUMMARY_CHANNEL: channel} if channel else {}),
                **({"ts_from": ts_from} if ts_from else {}),
                **({"ts_to": ts_to} if ts_to else {}),
                **({"source_msgs": int(source_msgs)} if source_msgs else {}),
            })
            conn.execute(
                "UPDATE sessions SET role = 'summary', is_summary = 1, summary_channel = ?, doc = ? WHERE id = ?",
                (str(channel or ""), dumps_doc(doc), str(msg_id)),
            )

    def delete_by_ids(self, ids: Iterable) -> int:
        id_list = [str(x) for x in ids]
        if self._store is None or not id_list:
            return 0
        placeholders = ",".join("?" for _ in id_list)
        cur = self._store.execute(f"DELETE FROM sessions WHERE id IN ({placeholders})", tuple(id_list))
        return cur.rowcount

    def clear_all(self) -> None:
        if self._store is not None:
            self._store.execute("DELETE FROM sessions")

    def clear_summaries(self, session_id: str) -> int:
        if self._store is None:
            return 0
        cur = self._store.execute(
            "DELETE FROM sessions WHERE session_id = ? AND role = 'summary'", (session_id,)
        )
        return cur.rowcount

    def delete_last_exchange(self, session_id: str) -> int:
        if self._store is None:
            return 0
        rows = self._store.fetchall(
            "SELECT id, role FROM sessions WHERE session_id = ? AND ignored = 0 "
            "ORDER BY timestamp DESC, id DESC LIMIT 6",
            (session_id,),
        )
        if not rows:
            return 0
        to_delete: list[str] = []
        for r in rows:
            to_delete.append(r["id"])
            if r["role"] == "user":
                break
        else:
            return 0
        return self.delete_by_ids(to_delete)

    def unignore_ids(self, ids: Iterable) -> int:
        id_list = [str(x) for x in ids]
        if self._store is None or not id_list:
            return 0
        modified = 0
        with self._store.transaction() as conn:
            for doc_id in id_list:
                row = conn.execute("SELECT doc FROM sessions WHERE id = ?", (doc_id,)).fetchone()
                if row is None:
                    continue
                doc = loads_doc(row["doc"])
                doc.pop(IGNORE, None)
                cur = conn.execute("UPDATE sessions SET ignored = 0, doc = ? WHERE id = ?", (dumps_doc(doc), doc_id))
                modified += cur.rowcount
        return modified

    def update_summary_content(self, doc_id, new_content: str) -> bool:
        if self._store is None:
            return False
        with self._store.transaction() as conn:
            row = conn.execute("SELECT doc, is_summary FROM sessions WHERE id = ?", (str(doc_id),)).fetchone()
            if row is None or not int(row["is_summary"] or 0):
                return False
            doc = loads_doc(row["doc"])
            doc["content"] = self._scrub(new_content)
            cur = conn.execute("UPDATE sessions SET doc = ? WHERE id = ?", (dumps_doc(doc), str(doc_id)))
            return cur.rowcount > 0

    def get_ignored(self, session_id: str, limit: int = 50) -> list[dict]:
        if self._store is None:
            return []
        rows = self._store.fetchall(
            "SELECT doc FROM sessions WHERE session_id = ? AND ignored = 1 ORDER BY timestamp DESC, id DESC LIMIT ?",
            (session_id, max(1, min(int(limit), 200))),
        )
        return [loads_doc(r["doc"]) for r in rows]

    def clear_session(self, session_id: str) -> int:
        if self._store is None:
            return 0
        cur = self._store.execute("DELETE FROM sessions WHERE session_id = ?", (session_id,))
        return cur.rowcount
