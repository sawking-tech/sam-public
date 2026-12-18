"""Персистентные снимки контекста и 10-ходовый шлейф дельт на SQLite (#86, ADR-MEM-004).

Чистый модуль в `memory/` (0 зависимостей от `gateway/`):
- 1 базовый снимок (`context_snapshots`) на сессию;
- до `DEFAULT_TRAIL_DEPTH` (10) инкрементальных дельт (`context_deltas`) с актором (`model` | `compressor` | `human`);
- на 11-й дельте старейшие дельты в одной транзакции сворачиваются в базу (`apply_delta`);
- `restore_context(session_id)` при старте SAM склеивает `base + deltas` в готовый контекст без пересборки истории.
"""
from __future__ import annotations

import copy
import hashlib
import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

DEFAULT_TRAIL_DEPTH = 10
DEFAULT_PREFIX_REFRESH_KV_PCT = 50
BUSY_TIMEOUT_MS = 5000

_SCHEMA = """
CREATE TABLE IF NOT EXISTS context_snapshots (
    session_id       TEXT PRIMARY KEY,
    base_seq         INTEGER NOT NULL DEFAULT 0,
    base_json        TEXT NOT NULL,
    updated_at       TEXT NOT NULL,
    last_turn_prompt TEXT NOT NULL DEFAULT '',
    last_turn_seq    INTEGER NOT NULL DEFAULT 0,
    prev_prompt      TEXT NOT NULL DEFAULT '',
    prev_seq         INTEGER NOT NULL DEFAULT 0,
    curr_prompt      TEXT NOT NULL DEFAULT '',
    curr_seq         INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS context_deltas (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    seq        INTEGER NOT NULL,
    ts         TEXT NOT NULL,
    actor      TEXT NOT NULL,
    action     TEXT NOT NULL,
    summary       TEXT NOT NULL DEFAULT '',
    delta_json    TEXT NOT NULL,
    before_prompt TEXT NOT NULL DEFAULT '',
    after_prompt  TEXT NOT NULL DEFAULT '',
    UNIQUE (session_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_context_deltas_sess_seq ON context_deltas (session_id, seq ASC);
CREATE TABLE IF NOT EXISTS context_static_prefixes (
    session_id         TEXT PRIMARY KEY,
    frozen_prefix_json TEXT NOT NULL DEFAULT '',
    updated_at         TEXT NOT NULL DEFAULT ''
);
"""

_MIGRATION_COLUMNS: tuple[tuple[str, str], ...] = (
    ("last_turn_prompt", "TEXT NOT NULL DEFAULT ''"),
    ("last_turn_seq", "INTEGER NOT NULL DEFAULT 0"),
    ("prev_prompt", "TEXT NOT NULL DEFAULT ''"),
    ("prev_seq", "INTEGER NOT NULL DEFAULT 0"),
    ("curr_prompt", "TEXT NOT NULL DEFAULT ''"),
    ("curr_seq", "INTEGER NOT NULL DEFAULT 0"),
)

_DELTA_MIGRATION_COLUMNS: tuple[tuple[str, str], ...] = (
    ("before_prompt", "TEXT NOT NULL DEFAULT ''"),
    ("after_prompt", "TEXT NOT NULL DEFAULT ''"),
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _norm_session_id(session_id: str) -> str:
    return (session_id or "default").strip() or "default"


def _replay_state(
    base_json: str,
    deltas: Sequence[sqlite3.Row],
    *,
    max_seq: int | None = None,
) -> dict[str, Any]:
    """Склеить каноническое состояние из `base_json` и дельт до `max_seq` включительно."""
    state = json.loads(base_json)
    for row in deltas:
        if max_seq is not None and int(row["seq"]) > max_seq:
            continue
        state = apply_delta(state, json.loads(row["delta_json"]))
    return state


def compute_static_prefix_hash(prefix: dict[str, Any]) -> str:
    """Стабильный 12-символьный хэш статического префикса (`1a..1e`)."""
    canonical = {
        "identity": str(prefix.get("identity") or ""),
        "rules": [str(r) for r in (prefix.get("rules") or ())],
        "household": str(prefix.get("household") or ""),
        "infra": str(prefix.get("infra") or ""),
        "tools": list(prefix.get("tools") or ()),
    }
    raw = json.dumps(canonical, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def _prefix_match_pct(prev_text: str, curr_text: str) -> float | None:
    if not prev_text or not curr_text:
        return None
    limit = min(len(prev_text), len(curr_text))
    matched = limit
    for i in range(limit):
        if prev_text[i] != curr_text[i]:
            matched = i
            break
    return round((matched / max(1, len(curr_text))) * 100.0, 1)


def resolve_static_prefix(
    live_prefix: dict[str, Any],
    frozen_prefix: dict[str, Any] | None,
    *,
    kv_hit_pct: float | None = None,
    refresh_threshold_pct: int = DEFAULT_PREFIX_REFRESH_KV_PCT,
    force_refresh: bool = False,
) -> tuple[dict[str, Any], dict[str, Any], bool]:
    """Вернуть `(active_prefix, status_dict, should_persist)` по политике заморозки префикса (ADR-MEM-004)."""
    threshold = max(0, min(100, int(refresh_threshold_pct)))
    live_hash = compute_static_prefix_hash(live_prefix)
    frozen_hash = str((frozen_prefix or {}).get("hash") or "")
    if frozen_prefix is not None and not frozen_hash:
        frozen_hash = compute_static_prefix_hash(frozen_prefix)

    in_kv_reset_window = kv_hit_pct is not None and float(kv_hit_pct) <= float(threshold)
    should_refresh = frozen_prefix is None or bool(force_refresh) or (
        frozen_hash != live_hash and in_kv_reset_window
    )
    if should_refresh:
        if force_refresh:
            reason = "manual_refresh"
        elif frozen_prefix is None:
            reason = "initial_freeze"
        else:
            reason = "kv_reset_window"
        active = {
            "identity": str(live_prefix.get("identity") or ""),
            "rules": [str(r) for r in (live_prefix.get("rules") or ())],
            "household": str(live_prefix.get("household") or ""),
            "infra": str(live_prefix.get("infra") or ""),
            "tools": copy.deepcopy(list(live_prefix.get("tools") or ())),
            "hash": live_hash,
            "frozen_at": _now_iso(),
        }
        status = {
            "state": "fresh",
            "stale": False,
            "frozen_hash": live_hash,
            "live_hash": live_hash,
            "frozen_at": active["frozen_at"],
            "reason": reason,
            "threshold_pct": threshold,
            "kv_hit_pct": kv_hit_pct,
        }
        return active, status, (frozen_prefix is None or frozen_hash != live_hash or bool(force_refresh))

    stale = frozen_hash != live_hash
    status = {
        "state": "frozen_pending_update" if stale else "frozen_synced",
        "stale": stale,
        "frozen_hash": frozen_hash,
        "live_hash": live_hash,
        "frozen_at": str((frozen_prefix or {}).get("frozen_at") or ""),
        "reason": "kv_above_threshold" if stale else "unchanged",
        "threshold_pct": threshold,
        "kv_hit_pct": kv_hit_pct,
    }
    return dict(frozen_prefix or {}), status, False


def _slot_map(slots: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {str(s["id"]): dict(s) for s in slots if isinstance(s, dict) and s.get("id")}


def _thread_map(items: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {str(t["id"]): dict(t) for t in items if isinstance(t, dict) and t.get("id")}


def diff_states(prev: dict[str, Any], curr: dict[str, Any]) -> dict[str, Any]:
    """Вычислить структурированную дельту между двумя каноническими состояниями контекста."""
    prev_slots = prev.get("board_slots") or []
    curr_slots = curr.get("board_slots") or []
    prev_smap = _slot_map(prev_slots)
    curr_smap = _slot_map(curr_slots)
    prev_sorder = [str(s["id"]) for s in prev_slots if isinstance(s, dict) and s.get("id")]
    curr_sorder = [str(s["id"]) for s in curr_slots if isinstance(s, dict) and s.get("id")]

    slots_added = [dict(curr_smap[sid]) for sid in curr_sorder if sid not in prev_smap]
    slots_removed = [
        {"id": sid, "pin_zone": prev_smap[sid].get("pin_zone", ""), "chars": len(prev_smap[sid].get("content", ""))}
        for sid in prev_sorder
        if sid not in curr_smap
    ]
    slots_modified: list[dict[str, Any]] = []
    for sid in curr_sorder:
        if sid not in prev_smap:
            continue
        old, new = prev_smap[sid], curr_smap[sid]
        if old != new:
            slots_modified.append({
                "id": sid,
                "from_zone": old.get("pin_zone", ""),
                "to_zone": new.get("pin_zone", ""),
                "from_ttl": old.get("ttl_turns"),
                "to_ttl": new.get("ttl_turns"),
                "from_chars": len(old.get("content", "")),
                "to_chars": len(new.get("content", "")),
                "content_changed": old.get("content") != new.get("content"),
                "slot": dict(new),
            })

    prev_thread = prev.get("thread_items") or []
    curr_thread = curr.get("thread_items") or []
    prev_tmap = _thread_map(prev_thread)
    curr_tmap = _thread_map(curr_thread)
    prev_torder = [str(t["id"]) for t in prev_thread if isinstance(t, dict) and t.get("id")]
    curr_torder = [str(t["id"]) for t in curr_thread if isinstance(t, dict) and t.get("id")]

    thread_added = [dict(curr_tmap[tid]) for tid in curr_torder if tid not in prev_tmap]
    thread_removed = [
        {"id": tid, "role": prev_tmap[tid].get("role", ""), "chars": prev_tmap[tid].get("chars", 0)}
        for tid in prev_torder
        if tid not in curr_tmap
    ]
    thread_modified: list[dict[str, Any]] = []
    for tid in curr_torder:
        if tid not in prev_tmap:
            continue
        old, new = prev_tmap[tid], curr_tmap[tid]
        if old != new:
            thread_modified.append({
                "id": tid,
                "role": new.get("role", ""),
                "from_chars": old.get("chars", 0),
                "to_chars": new.get("chars", 0),
                "from_level": old.get("compression_level", 0),
                "to_level": new.get("compression_level", 0),
                "item": dict(new),
            })

    prev_settings = prev.get("settings") or {}
    curr_settings = curr.get("settings") or {}
    settings_changed = {
        k: {"from": prev_settings.get(k), "to": curr_settings.get(k)}
        for k in sorted(set(prev_settings) | set(curr_settings))
        if prev_settings.get(k) != curr_settings.get(k)
    }

    prev_ignored = list(prev.get("ignored_ids") or [])
    curr_ignored = list(curr.get("ignored_ids") or [])
    ignored_changed = prev_ignored != curr_ignored

    prev_hidden = list(prev.get("hidden_items") or [])
    curr_hidden = list(curr.get("hidden_items") or [])
    hidden_changed = prev_hidden != curr_hidden

    prev_hash = str(prev.get("prefix_hash") or "")
    curr_hash = str(curr.get("prefix_hash") or "")
    prefix_changed = prev_hash != curr_hash
    board_order_changed = prev_sorder != curr_sorder
    thread_order_changed = prev_torder != curr_torder

    added_cnt = len(slots_added) + len(thread_added)
    removed_cnt = len(slots_removed) + len(thread_removed)
    modified_cnt = len(slots_modified) + len(thread_modified) + len(settings_changed)
    if board_order_changed and not (slots_added or slots_removed or slots_modified):
        modified_cnt += 1

    has_changes = bool(
        slots_added
        or slots_removed
        or slots_modified
        or thread_added
        or thread_removed
        or thread_modified
        or settings_changed
        or ignored_changed
        or hidden_changed
        or prefix_changed
        or board_order_changed
        or thread_order_changed
        or (prev.get("board_meta") or {}) != (curr.get("board_meta") or {})
        or (prev.get("totals") or {}) != (curr.get("totals") or {})
    )

    return {
        "has_changes": has_changes,
        "prefix_changed": prefix_changed,
        "prefix_hash_from": prev_hash,
        "prefix_hash_to": curr_hash,
        "counts": {"added": added_cnt, "removed": removed_cnt, "modified": modified_cnt},
        "board": {
            "added": slots_added,
            "removed": slots_removed,
            "modified": slots_modified,
            "order": curr_sorder,
            "meta": dict(curr.get("board_meta") or {}),
        },
        "thread": {
            "added": thread_added,
            "removed": thread_removed,
            "modified": thread_modified,
            "order": curr_torder,
        },
        "ignored_ids": curr_ignored if ignored_changed else None,
        "hidden_items": copy.deepcopy(curr_hidden) if hidden_changed else None,
        "settings": settings_changed,
        "totals": dict(curr.get("totals") or {}),
    }


def apply_delta(state: dict[str, Any], delta: dict[str, Any]) -> dict[str, Any]:
    """Детерминированно применить дельту к каноническому состоянию контекста."""
    next_state = copy.deepcopy(state)
    if not delta:
        return next_state

    board_d = delta.get("board") or {}
    smap = _slot_map(next_state.get("board_slots") or [])
    for item in board_d.get("removed") or []:
        smap.pop(str(item["id"]), None)
    for slot in board_d.get("added") or []:
        if isinstance(slot, dict) and slot.get("id"):
            smap[str(slot["id"])] = copy.deepcopy(slot)
    for mod in board_d.get("modified") or []:
        slot = mod.get("slot") if isinstance(mod, dict) else None
        if isinstance(slot, dict) and slot.get("id"):
            smap[str(slot["id"])] = copy.deepcopy(slot)
    order = board_d.get("order") or list(smap.keys())
    next_state["board_slots"] = [smap[sid] for sid in order if sid in smap]
    if "meta" in board_d and board_d["meta"] is not None:
        next_state["board_meta"] = copy.deepcopy(board_d["meta"])

    thread_d = delta.get("thread") or {}
    tmap = _thread_map(next_state.get("thread_items") or [])
    for item in thread_d.get("removed") or []:
        tmap.pop(str(item["id"]), None)
    for item in thread_d.get("added") or []:
        if isinstance(item, dict) and item.get("id"):
            tmap[str(item["id"])] = copy.deepcopy(item)
    for mod in thread_d.get("modified") or []:
        item = mod.get("item") if isinstance(mod, dict) else None
        if isinstance(item, dict) and item.get("id"):
            tmap[str(item["id"])] = copy.deepcopy(item)
    torder = thread_d.get("order") or list(tmap.keys())
    next_state["thread_items"] = [tmap[tid] for tid in torder if tid in tmap]

    if delta.get("ignored_ids") is not None:
        next_state["ignored_ids"] = list(delta["ignored_ids"])
    if delta.get("hidden_items") is not None:
        next_state["hidden_items"] = copy.deepcopy(delta["hidden_items"])

    settings_d = delta.get("settings") or {}
    if settings_d:
        merged_settings = dict(next_state.get("settings") or {})
        for k, pair in settings_d.items():
            if isinstance(pair, dict):
                if pair.get("to") is None and k in merged_settings:
                    merged_settings.pop(k, None)
                else:
                    merged_settings[k] = pair.get("to")
        next_state["settings"] = merged_settings

    if delta.get("prefix_hash_to"):
        next_state["prefix_hash"] = str(delta["prefix_hash_to"])
    if "totals" in delta and delta["totals"]:
        next_state["totals"] = copy.deepcopy(delta["totals"])
    return next_state


def _summarize_delta(action: str, delta: dict[str, Any]) -> str:
    counts = delta.get("counts") or {}
    parts: list[str] = []
    if counts.get("added"):
        parts.append(f"+{counts['added']}")
    if counts.get("removed"):
        parts.append(f"-{counts['removed']}")
    if counts.get("modified"):
        parts.append(f"~{counts['modified']}")
    if delta.get("prefix_changed"):
        parts.append("KV-reset")
    tail = " ".join(parts) if parts else "без изменений"
    return f"{action}: {tail}" if action else tail


# TODO(kv-provider-usage-telemetry): store provider prompt_tokens/cached_tokens/model per snapshot for 1:1 KV-cache audit and cold-routing detection.
class ContextSnapshotStore:
    """Хранилище базового снимка контекста + шлейфа до N дельт в SQLite."""

    def __init__(self, db_path: Path | str, *, max_deltas: int = DEFAULT_TRAIL_DEPTH) -> None:
        self._path = str(db_path)
        self._max_deltas = max(1, int(max_deltas))
        self._lock = threading.RLock()
        if self._path != ":memory:":
            Path(self._path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self._path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS}")
            if self._path != ":memory:":
                self._conn.execute("PRAGMA journal_mode = WAL")
                self._conn.execute("PRAGMA synchronous = NORMAL")
            self._conn.executescript(_SCHEMA)
            cols = {
                str(r["name"])
                for r in self._conn.execute("PRAGMA table_info(context_snapshots)").fetchall()
            }
            for col_name, col_def in _MIGRATION_COLUMNS:
                if col_name not in cols:
                    self._conn.execute(
                        f"ALTER TABLE context_snapshots ADD COLUMN {col_name} {col_def}"
                    )
            delta_cols = {
                str(r["name"])
                for r in self._conn.execute("PRAGMA table_info(context_deltas)").fetchall()
            }
            for col_name, col_def in _DELTA_MIGRATION_COLUMNS:
                if col_name not in delta_cols:
                    self._conn.execute(
                        f"ALTER TABLE context_deltas ADD COLUMN {col_name} {col_def}"
                    )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _load_base_and_deltas_locked(self, session_id: str) -> tuple[sqlite3.Row | None, list[sqlite3.Row]]:
        base_row = self._conn.execute(
            "SELECT base_seq, base_json, last_turn_seq FROM context_snapshots WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if base_row is None:
            return None, []
        deltas = self._conn.execute(
            "SELECT id, seq, ts, actor, action, summary, delta_json FROM context_deltas "
            "WHERE session_id = ? ORDER BY seq ASC",
            (session_id,),
        ).fetchall()
        return base_row, deltas

    def _stitch_locked(self, session_id: str) -> tuple[dict[str, Any] | None, int, list[sqlite3.Row]]:
        base_row, deltas = self._load_base_and_deltas_locked(session_id)
        if base_row is None:
            return None, 0, []
        return _replay_state(base_row["base_json"], deltas), int(base_row["base_seq"]), deltas

    def restore_context(self, session_id: str) -> dict[str, Any] | None:
        """Склеить `base + deltas` и вернуть готовое восстановленное состояние контекста."""
        sid = _norm_session_id(session_id)
        with self._lock:
            state, _, _ = self._stitch_locked(sid)
            return state

    def record_state(
        self,
        session_id: str,
        new_state: dict[str, Any],
        *,
        actor: str = "model",
        action: str = "turn",
        summary: str = "",
        max_deltas: int | None = None,
        prompt_text: str | None = None,
    ) -> dict[str, Any] | None:
        """Сохранить первый базовый снимок либо очередную дельту (со свёрткой сверх max_deltas)."""
        sid = _norm_session_id(session_id)
        depth = max(1, int(max_deltas if max_deltas is not None else self._max_deltas))
        now = _now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                prev, base_seq, delta_rows = self._stitch_locked(sid)
                if prev is None:
                    curr_p = prompt_text or ""
                    last_turn_p = curr_p if (actor == "model" and prompt_text is not None) else ""
                    self._conn.execute(
                        "INSERT INTO context_snapshots "
                        "(session_id, base_seq, base_json, updated_at, last_turn_prompt, last_turn_seq, prev_prompt, prev_seq, curr_prompt, curr_seq) "
                        "VALUES (?, 0, ?, ?, ?, 0, '', 0, ?, 0)",
                        (sid, json.dumps(new_state, ensure_ascii=False, separators=(",", ":")), now, last_turn_p, curr_p),
                    )
                    self._conn.execute("COMMIT")
                    return {"kind": "base", "session_id": sid, "seq": 0, "ts": now}

                snap_row = self._conn.execute(
                    "SELECT last_turn_prompt, last_turn_seq, prev_prompt, prev_seq, curr_prompt, curr_seq "
                    "FROM context_snapshots WHERE session_id = ?",
                    (sid,),
                ).fetchone()
                old_last_p = str(snap_row["last_turn_prompt"] or "") if snap_row else ""
                old_last_seq = int(snap_row["last_turn_seq"] or 0) if snap_row else 0
                old_prev_p = str(snap_row["prev_prompt"] or "") if snap_row else ""
                old_prev_seq = int(snap_row["prev_seq"] or 0) if snap_row else 0
                old_curr_p = str(snap_row["curr_prompt"] or "") if snap_row else ""
                old_curr_seq = int(snap_row["curr_seq"] or 0) if snap_row else 0

                delta = diff_states(prev, new_state)
                if not delta.get("has_changes"):
                    if actor == "model" and prompt_text is not None:
                        self._conn.execute(
                            "UPDATE context_snapshots SET last_turn_prompt = ?, last_turn_seq = ?, updated_at = ? "
                            "WHERE session_id = ?",
                            (prompt_text, old_curr_seq, now, sid),
                        )
                        self._conn.execute("COMMIT")
                    else:
                        self._conn.execute("ROLLBACK")
                    return None

                next_seq = (int(delta_rows[-1]["seq"]) if delta_rows else base_seq) + 1
                eff_summary = summary.strip() if summary and summary.strip() else _summarize_delta(action, delta)
                before_p = old_curr_p or ""
                after_p = prompt_text if prompt_text is not None else before_p
                self._conn.execute(
                    "INSERT INTO context_deltas "
                    "(session_id, seq, ts, actor, action, summary, delta_json, before_prompt, after_prompt) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        sid,
                        next_seq,
                        now,
                        actor,
                        action,
                        eff_summary,
                        json.dumps(delta, ensure_ascii=False, separators=(",", ":")),
                        before_p,
                        after_p,
                    ),
                )

                new_prev_p, new_prev_seq = old_prev_p, old_prev_seq
                new_curr_p, new_curr_seq = old_curr_p, old_curr_seq
                new_last_p, new_last_seq = old_last_p, old_last_seq
                if prompt_text is not None:
                    if old_curr_p and old_curr_p != prompt_text:
                        new_prev_p, new_prev_seq = old_curr_p, old_curr_seq
                    new_curr_p, new_curr_seq = prompt_text, next_seq
                    if actor == "model":
                        new_last_p, new_last_seq = prompt_text, next_seq

                # Если дельт больше depth, сворачиваем старейшие дельты прямо в базу в той же транзакции
                all_rows = list(delta_rows) + [{
                    "seq": next_seq,
                    "delta_json": json.dumps(delta, ensure_ascii=False, separators=(",", ":")),
                }]
                overflow = len(all_rows) - depth
                if overflow > 0:
                    base_row = self._conn.execute(
                        "SELECT base_json FROM context_snapshots WHERE session_id = ?",
                        (sid,),
                    ).fetchone()
                    base_state = json.loads(base_row["base_json"])
                    new_base_seq = base_seq
                    folded_seqs: list[int] = []
                    for r in all_rows[:overflow]:
                        base_state = apply_delta(base_state, json.loads(r["delta_json"]))
                        new_base_seq = int(r["seq"])
                        folded_seqs.append(new_base_seq)
                    self._conn.execute(
                        "UPDATE context_snapshots "
                        "SET base_seq = ?, base_json = ?, updated_at = ?, "
                        "last_turn_prompt = ?, last_turn_seq = ?, prev_prompt = ?, prev_seq = ?, curr_prompt = ?, curr_seq = ? "
                        "WHERE session_id = ?",
                        (
                            new_base_seq,
                            json.dumps(base_state, ensure_ascii=False, separators=(",", ":")),
                            now,
                            new_last_p,
                            new_last_seq,
                            new_prev_p,
                            new_prev_seq,
                            new_curr_p,
                            new_curr_seq,
                            sid,
                        ),
                    )
                    placeholders = ",".join("?" for _ in folded_seqs)
                    self._conn.execute(
                        f"DELETE FROM context_deltas WHERE session_id = ? AND seq IN ({placeholders})",
                        (sid, *folded_seqs),
                    )
                elif prompt_text is not None:
                    self._conn.execute(
                        "UPDATE context_snapshots "
                        "SET updated_at = ?, last_turn_prompt = ?, last_turn_seq = ?, "
                        "prev_prompt = ?, prev_seq = ?, curr_prompt = ?, curr_seq = ? "
                        "WHERE session_id = ?",
                        (
                            now,
                            new_last_p,
                            new_last_seq,
                            new_prev_p,
                            new_prev_seq,
                            new_curr_p,
                            new_curr_seq,
                            sid,
                        ),
                    )

                self._conn.execute("COMMIT")
                return {
                    "kind": "delta",
                    "session_id": sid,
                    "seq": next_seq,
                    "ts": now,
                    "actor": actor,
                    "action": action,
                    "summary": eff_summary,
                    "counts": delta["counts"],
                    "prefix_changed": delta["prefix_changed"],
                }
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise

    def list_trail(self, session_id: str) -> dict[str, Any]:
        """Вернуть метаданные базового снимка и список последних дельт (до max_deltas)."""
        sid = _norm_session_id(session_id)
        with self._lock:
            base = self._conn.execute(
                "SELECT base_seq, base_json, updated_at FROM context_snapshots WHERE session_id = ?",
                (sid,),
            ).fetchone()
            rows = self._conn.execute(
                "SELECT seq, ts, actor, action, summary, delta_json FROM context_deltas "
                "WHERE session_id = ? ORDER BY seq ASC",
                (sid,),
            ).fetchall()
        hidden_count = len((json.loads(base["base_json"]) if base is not None else {}).get("hidden_items") or [])
        steps_asc: list[dict[str, Any]] = []
        for r in rows:
            d = json.loads(r["delta_json"])
            if d.get("hidden_items") is not None:
                hidden_count = len(d["hidden_items"])
            steps_asc.append({
                "seq": int(r["seq"]),
                "ts": r["ts"],
                "actor": r["actor"],
                "action": r["action"],
                "summary": r["summary"],
                "counts": d.get("counts") or {"added": 0, "removed": 0, "modified": 0},
                "prefix_changed": bool(d.get("prefix_changed")),
                "hidden_count": hidden_count,
            })
        steps = list(reversed(steps_asc))
        return {
            "session_id": sid,
            "has_base": base is not None,
            "base_seq": int(base["base_seq"]) if base is not None else 0,
            "base_updated_at": base["updated_at"] if base is not None else None,
            "max_deltas": self._max_deltas,
            "steps": steps,
        }

    def get_snapshot_hidden(self, session_id: str, seq: int | None = None) -> dict[str, Any] | None:
        """Вернуть скрытые/удалённые блоки, привязанные к снимку `seq` (или к последнему снимку)."""
        sid = _norm_session_id(session_id)
        with self._lock:
            base, deltas = self._load_base_and_deltas_locked(sid)
        if base is None:
            if seq is not None:
                return None
            return {"session_id": sid, "seq": 0, "items": [], "has_base": False}

        base_seq = int(base["base_seq"])
        delta_seqs = {int(r["seq"]) for r in deltas}
        if seq is not None:
            target_seq = int(seq)
            if target_seq != base_seq and target_seq not in delta_seqs:
                return None
        else:
            target_seq = int(deltas[-1]["seq"]) if deltas else base_seq

        state = _replay_state(base["base_json"], deltas, max_seq=target_seq)
        return {
            "session_id": sid,
            "seq": target_seq,
            "items": list(state.get("hidden_items") or []),
            "has_base": True,
        }

    def get_step_diff(self, session_id: str, seq: int) -> dict[str, Any] | None:
        """Вернуть полную структурированную дельту для шага `seq`."""
        sid = _norm_session_id(session_id)
        with self._lock:
            row = self._conn.execute(
                "SELECT seq, ts, actor, action, summary, delta_json, before_prompt, after_prompt "
                "FROM context_deltas WHERE session_id = ? AND seq = ?",
                (sid, int(seq)),
            ).fetchone()
        if row is None:
            return None
        return {
            "session_id": sid,
            "seq": int(row["seq"]),
            "ts": row["ts"],
            "actor": row["actor"],
            "action": row["action"],
            "summary": row["summary"],
            "delta": json.loads(row["delta_json"]),
            "before_prompt": str(row["before_prompt"] or ""),
            "after_prompt": str(row["after_prompt"] or ""),
        }

    def clear_session(self, session_id: str, *, drop_all: bool = False) -> None:
        """Очистить историю снимков сессии (`drop_all=True` стирает базовый снимок и весь шлейф дельт)."""
        sid = _norm_session_id(session_id)
        if not drop_all:
            return
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute("DELETE FROM context_deltas WHERE session_id = ?", (sid,))
                self._conn.execute("DELETE FROM context_snapshots WHERE session_id = ?", (sid,))
                self._conn.execute("DELETE FROM context_static_prefixes WHERE session_id = ?", (sid,))
                self._conn.execute("COMMIT")
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise

    def get_frozen_prefix(self, session_id: str) -> dict[str, Any] | None:
        """Вернуть замороженный статический префикс (`1a..1e`) сессии или `None`."""
        sid = _norm_session_id(session_id)
        with self._lock:
            row = self._conn.execute(
                "SELECT frozen_prefix_json FROM context_static_prefixes WHERE session_id = ?",
                (sid,),
            ).fetchone()
        if row is None or not str(row["frozen_prefix_json"] or "").strip():
            return None
        try:
            data = json.loads(row["frozen_prefix_json"])
            return data if isinstance(data, dict) else None
        except json.JSONDecodeError:
            return None

    def set_frozen_prefix(self, session_id: str, prefix: dict[str, Any]) -> None:
        """Сохранить замороженный статический префикс (`1a..1e`) сессии."""
        sid = _norm_session_id(session_id)
        payload = json.dumps(prefix, ensure_ascii=False, separators=(",", ":"))
        now = _now_iso()
        with self._lock:
            self._conn.execute(
                "INSERT INTO context_static_prefixes (session_id, frozen_prefix_json, updated_at) "
                "VALUES (?, ?, ?) "
                "ON CONFLICT(session_id) DO UPDATE SET frozen_prefix_json = excluded.frozen_prefix_json, "
                "updated_at = excluded.updated_at",
                (sid, payload, now),
            )

    def clear_frozen_prefix(self, session_id: str) -> bool:
        """Снять замороженный префикс сессии (окно обновления после `/clear`, `B3` или ручного сброса)."""
        sid = _norm_session_id(session_id)
        with self._lock:
            cur = self._conn.execute("DELETE FROM context_static_prefixes WHERE session_id = ?", (sid,))
            return cur.rowcount > 0

    def estimate_last_kv_hit_pct(self, session_id: str) -> float | None:
        """Оценить долю совпадения прошлого перехода `prev_prompt -> curr_prompt` (%)."""
        sid = _norm_session_id(session_id)
        with self._lock:
            row = self._conn.execute(
                "SELECT prev_prompt, curr_prompt FROM context_snapshots WHERE session_id = ?",
                (sid,),
            ).fetchone()
        if row is None:
            return None
        return _prefix_match_pct(str(row["prev_prompt"] or ""), str(row["curr_prompt"] or ""))

    def get_kv_baseline(self, session_id: str, current_prompt_text: str) -> tuple[str | None, str, int]:
        """Вернуть (baseline_text, source, seq) для реального 1-в-1 сравнения KV-префикса."""
        sid = _norm_session_id(session_id)
        with self._lock:
            row = self._conn.execute(
                "SELECT last_turn_prompt, last_turn_seq, prev_prompt, prev_seq, curr_prompt, curr_seq "
                "FROM context_snapshots WHERE session_id = ?",
                (sid,),
            ).fetchone()
        if row is None:
            return None, "", 0
        last_turn_p = str(row["last_turn_prompt"] or "")
        if last_turn_p:
            return last_turn_p, "last_llm_request", int(row["last_turn_seq"] or 0)
        curr_p = str(row["curr_prompt"] or "")
        if curr_p and curr_p != current_prompt_text:
            return curr_p, "last_snapshot", int(row["curr_seq"] or 0)
        prev_p = str(row["prev_prompt"] or "")
        if prev_p:
            return prev_p, "prev_snapshot", int(row["prev_seq"] or 0)
        if curr_p:
            return curr_p, "last_snapshot", int(row["curr_seq"] or 0)
        return None, "", 0

    def get_reference_thread_items(self, session_id: str) -> tuple[list[dict[str, Any]], str, int]:
        """Вернуть (thread_items, source, seq) опорного кадра (последний ход модели или исходный baseline до ручных правок)."""
        sid = _norm_session_id(session_id)
        with self._lock:
            row, deltas = self._load_base_and_deltas_locked(sid)
        if row is None:
            return [], "", 0

        last_turn_seq = int(row["last_turn_seq"] or 0)
        base_seq = int(row["base_seq"] or 0)
        if last_turn_seq > 0:
            ref_seq = last_turn_seq
            ref_source = "last_llm_request"
        else:
            non_human = [int(d["seq"]) for d in deltas if str(d["actor"] or "") != "human"]
            ref_seq = max(non_human) if non_human else base_seq
            ref_source = "baseline"

        state = _replay_state(row["base_json"], deltas, max_seq=ref_seq)
        return list(state.get("thread_items") or []), ref_source, ref_seq

    def sessions(self) -> list[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT session_id FROM context_snapshots ORDER BY session_id ASC"
            ).fetchall()
        return [str(r["session_id"]) for r in rows]
