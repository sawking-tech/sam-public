"""ContextJournal — первичный локальный опорный журнал ходов (Write-Ahead Log, ADR-031, #56).

Фундаментальный слой на самом дне харнеса: работает локально на диске (`cortex-short-memory.jsonl`)
даже при полном отказе БД и шлюза. Принимает вывод модели первым, хранит записи с `id` и `at`,
поддерживает плавающее окно (`32K` в норме, до `240K` при аварии), `peek_tail`, оптимистичный
CAS-откат `pop_tail(count, expected_last_id)` и pre-turn вычистку подтверждённых `ACK` записей
(`evict_acked`).
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from common import bus_health, log_tail
from common.env import env_int

SHORT_MEMORY_FILE = "cortex-short-memory.jsonl"
CHECKPOINT_FILE = "cortex-checkpoint.json"
DEFAULT_WINDOW_CHARS = env_int("SAM_RECOVERY_WINDOW_CHARS", 240_000)
SHORT_MEMORY_WINDOW_CHARS = env_int("SAM_CORTEX_SHORT_MEMORY_CHARS", 32_000)

_JOURNAL_ROLES = {
    "user_message": "user",
    "assistant_reply": "assistant",
    "assistant_spoken": "assistant",
}


def _scrub_obj(obj: Any) -> Any:
    if isinstance(obj, str):
        return log_tail.scrub_log_text(obj)
    if isinstance(obj, dict):
        return {k: _scrub_obj(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_scrub_obj(v) for v in obj]
    return obj


def _msg_char_len(msg: dict[str, Any]) -> int:
    total = len(str(msg.get("content") or ""))
    if msg.get("tool_calls"):
        total += len(json.dumps(msg["tool_calls"], ensure_ascii=False))
    if msg.get("reasoning_content"):
        total += len(str(msg["reasoning_content"]))
    return total


def trim_sliding_window(messages: list[dict[str, Any]], max_chars: int = DEFAULT_WINDOW_CHARS) -> list[dict[str, Any]]:
    """Простое плавающее окно без компрессии: сохраняет ведущий system и последние сообщения до `max_chars`.

    Не оставляет «сиротские» сообщения `role == 'tool'` в начале хвоста после обрезки.
    """
    if not messages:
        return []
    head: list[dict[str, Any]] = []
    body = list(messages)
    if body and body[0].get("role") == "system":
        head = [body[0]]
        body = body[1:]

    budget = max(1024, max_chars - sum(_msg_char_len(m) for m in head))
    kept: list[dict[str, Any]] = []
    used = 0
    for msg in reversed(body):
        size = _msg_char_len(msg)
        if kept and used + size > budget:
            break
        kept.append(msg)
        used += size
    kept.reverse()

    # Не начинать окно с оторванного ответа `tool` без предшествующего `assistant(tool_calls)`.
    while kept and kept[0].get("role") == "tool":
        kept.pop(0)

    return head + kept


class ContextJournal:
    """Первичный локальный опорный журнал ходов (`cortex-short-memory.jsonl`) с окном, CAS-откатом и `evict_acked`."""

    _LLM_FIELDS = ("role", "content", "tool_calls", "tool_call_id", "name", "reasoning_content")

    def __init__(
        self,
        base_dir: Path,
        incident_id: str = "",
        *,
        max_chars: int = SHORT_MEMORY_WINDOW_CHARS,
    ) -> None:
        self.incident_id = incident_id
        self.path = base_dir / SHORT_MEMORY_FILE
        self.checkpoint_path = base_dir / CHECKPOINT_FILE
        self.max_chars = max_chars
        self._lock = threading.RLock()
        self._seq = self._init_seq()

    def _init_seq(self) -> int:
        cp_seq = int(self.load_checkpoint().get("watermark_seq") or 0)
        wal_seq = max((int(e.get("seq") or 0) for e in self._read_raw()), default=0)
        return max(cp_seq, wal_seq)

    @property
    def current_seq(self) -> int:
        with self._lock:
            return self._seq

    def _read_raw(self) -> list[dict[str, Any]]:
        if not self.path.is_file():
            return []
        raw_msgs: list[dict[str, Any]] = []
        try:
            for line in self.path.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                    if isinstance(item, dict) and item.get("role"):
                        raw_msgs.append(item)
                except ValueError:
                    continue
        except OSError:
            return []
        return raw_msgs

    def _write_raw_atomic(self, entries: list[dict[str, Any]]) -> bool:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(self.path.suffix + ".tmp")
            content = "".join(json.dumps(it, ensure_ascii=False) + "\n" for it in entries)
            tmp.write_text(content, encoding="utf-8")
            for attempt in range(bus_health.REPLACE_TRIES):
                try:
                    os.replace(tmp, self.path)
                    return True
                except PermissionError:
                    if attempt == bus_health.REPLACE_TRIES - 1:
                        raise
                    time.sleep(bus_health.REPLACE_PAUSE_S)
            return True
        except OSError:
            return False

    def load(self) -> list[dict[str, Any]]:
        """Загрузить журнал для LLM (только поля протокола) и обрезать простым плавающим окном."""
        cleaned = [
            {k: v for k, v in item.items() if k in self._LLM_FIELDS}
            for item in self._read_raw()
        ]
        return trim_sliding_window(cleaned, self.max_chars)

    def peek_tail(self, count: int = 10) -> list[dict[str, Any]]:
        """Вернуть последние `count` записей вместе с метаданными (`id`, `at`) для инспекции и CAS."""
        if count <= 0:
            return []
        return self._read_raw()[-int(count):]

    def append(self, messages: list[dict[str, Any]]) -> list[str]:
        """Дописать новые сообщения в JSONL (с монотонным `seq`, `id`, `at` и маскировкой секретов)."""
        if not messages:
            return []
        ids: list[str] = []
        now = time.time()
        with self._lock:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with self.path.open("a", encoding="utf-8") as fh:
                    for msg in messages:
                        clean = _scrub_obj(dict(msg))
                        entry_id = str(clean.get("id") or uuid.uuid4().hex[:12])
                        self._seq += 1
                        clean["id"] = entry_id
                        clean["seq"] = self._seq
                        clean.setdefault("at", now)
                        ids.append(entry_id)
                        fh.write(json.dumps(clean, ensure_ascii=False) + "\n")
                    fh.flush()
            except OSError:
                return []
        return ids

    def pop_tail(self, count: int, expected_last_id: str) -> tuple[bool, list[dict[str, Any]]]:
        """Оптимистичный CAS-откат последних `count` записей, только если последняя запись имеет `expected_last_id`.

        При несовпадении `expected_last_id` ничего не меняет и возвращает `(False, [])`.
        """
        if count <= 0 or not expected_last_id:
            return False, []
        entries = self._read_raw()
        if not entries or entries[-1].get("id") != expected_last_id:
            return False, []
        cut = min(int(count), len(entries))
        kept = entries[:-cut]
        removed = entries[-cut:]
        if not self._write_raw_atomic(kept):
            return False, []
        return True, removed

    def evict_acked(self, acked_ids: Any, *, max_seq: int | None = None) -> int:
        """Pre-turn вырезание подтверждённых `ACK(msg_id)` записей из WAL (опционально не выше `max_seq`).

        Если задан `max_seq`, записи с `seq > max_seq` никогда не удаляются - защита от гонки
        между формированием `thread_checkpoint` и параллельным `thread_ack`.
        """
        targets = {str(x) for x in (acked_ids or ()) if x}
        if not targets and max_seq is None:
            return 0
        with self._lock:
            entries = self._read_raw()
            if not entries:
                return 0
            kept: list[dict[str, Any]] = []
            for e in entries:
                eid = str(e.get("id") or "")
                eseq = int(e.get("seq") or 0)
                if max_seq is not None and eseq > max_seq:
                    kept.append(e)
                    continue
                if eid in targets or (max_seq is not None and eseq > 0 and eseq <= max_seq and (not targets or e.get("acked"))):
                    continue
                kept.append(e)
            removed = len(entries) - len(kept)
            if removed == 0:
                return 0
            return removed if self._write_raw_atomic(kept) else 0

    def mark_acked(self, acked_ids: Any) -> int:
        """Пометить записи `acked=True` без удаления тех, что ещё не покрыты `checkpoint` (watermark_seq)."""
        targets = {str(x) for x in (acked_ids or ()) if x}
        if not targets:
            return 0
        with self._lock:
            cp = self.load_checkpoint()
            watermark = int(cp.get("watermark_seq") or 0)
            cp_ids = {str(t.get("id") or t.get("msg_id") or "") for t in cp.get("turns") or ()}
            entries = self._read_raw()
            if not entries:
                return 0
            changed = 0
            kept: list[dict[str, Any]] = []
            for e in entries:
                eid = str(e.get("id") or "")
                eseq = int(e.get("seq") or 0)
                if eid in targets:
                    covered = (eid in cp_ids) or (watermark > 0 and eseq > 0 and eseq <= watermark)
                    if covered:
                        changed += 1
                        continue
                    if not e.get("acked"):
                        e = {**e, "acked": True}
                        changed += 1
                kept.append(e)
            if changed == 0:
                return 0
            return changed if self._write_raw_atomic(kept) else 0

    # ── Checkpoint (последнее известное состояние ContextThread, #59) ────────

    def save_checkpoint(
        self,
        summaries: list[str],
        turns: list[dict[str, Any]],
        *,
        thread_rev: str = "",
        acked_ids: Any = (),
        watermark_seq: int | None = None,
    ) -> bool:
        """Атомарно сохранить снимок `ContextThread` и вырезать из WAL только покрытый префикс (`<= watermark_seq`).

        Записи, прилетевшие в WAL во время формирования снапшота (`seq > watermark_seq`), не удаляются,
        даже если по ним уже пришёл `thread_ack` - они дождутся следующего чекпоинта.
        """
        with self._lock:
            prev = self.load_checkpoint()
            prev_wm = int(prev.get("watermark_seq") or 0)
            turn_ids = {str(t.get("id") or t.get("msg_id") or "") for t in (turns or ()) if isinstance(t, dict)}
            if watermark_seq is None:
                # Вычислить верхний seq среди записей WAL, реально попавших в этот снимок
                matched_seqs = [
                    int(e.get("seq") or 0)
                    for e in self._read_raw()
                    if str(e.get("id") or "") in turn_ids
                ]
                eff_watermark = max([prev_wm, *matched_seqs]) if matched_seqs else prev_wm
            else:
                eff_watermark = max(prev_wm, int(watermark_seq))

            payload = {
                "thread_rev": str(thread_rev or ""),
                "watermark_seq": eff_watermark,
                "updated_at": time.time(),
                "summaries": [_scrub_obj(str(s)) for s in (summaries or []) if str(s).strip()],
                "turns": [_scrub_obj(dict(t)) for t in (turns or []) if isinstance(t, dict) and t.get("role")],
            }
            try:
                self.checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.checkpoint_path.with_suffix(self.checkpoint_path.suffix + ".tmp")
                tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
                for attempt in range(bus_health.REPLACE_TRIES):
                    try:
                        os.replace(tmp, self.checkpoint_path)
                        break
                    except PermissionError:
                        if attempt == bus_health.REPLACE_TRIES - 1:
                            raise
                        time.sleep(bus_health.REPLACE_PAUSE_S)
            except OSError:
                return False

            # Вырезаем из WAL строго покрытое этим чекпоинтом: id в turns/acked_ids с seq <= eff_watermark
            covered = turn_ids | {str(x) for x in (acked_ids or ()) if x}
            if covered or eff_watermark > 0:
                self.evict_acked(covered, max_seq=eff_watermark if eff_watermark > 0 else None)
            return True

    def load_checkpoint(self) -> dict[str, Any]:
        """Загрузить последний сохранённый снимок `ContextThread` (или пустую структуру при его отсутствии)."""
        empty = {"thread_rev": "", "watermark_seq": 0, "updated_at": 0.0, "summaries": [], "turns": []}
        if not self.checkpoint_path.is_file():
            return empty
        try:
            raw = json.loads(self.checkpoint_path.read_text(encoding="utf-8", errors="replace"))
            if not isinstance(raw, dict):
                return empty
            return {
                "thread_rev": str(raw.get("thread_rev") or ""),
                "watermark_seq": int(raw.get("watermark_seq") or 0),
                "updated_at": float(raw.get("updated_at") or 0.0),
                "summaries": [str(s) for s in (raw.get("summaries") or []) if str(s).strip()],
                "turns": [dict(t) for t in (raw.get("turns") or []) if isinstance(t, dict) and t.get("role")],
            }
        except (OSError, ValueError, TypeError):
            return empty

    def load_with_checkpoint(self) -> tuple[list[str], list[dict[str, Any]]]:
        """Собрать непрерывный контекст `Checkpoint + unacked_tail` без дублирования по `id`/`msg_id`."""
        with self._lock:
            cp = self.load_checkpoint()
            seen_ids: set[str] = set()
            merged: list[dict[str, Any]] = []

            for item in cp["turns"]:
                item_id = str(item.get("id") or item.get("msg_id") or "")
                if item_id:
                    seen_ids.add(item_id)
                merged.append({k: v for k, v in item.items() if k in self._LLM_FIELDS})

            for item in self._read_raw():
                item_id = str(item.get("id") or item.get("msg_id") or "")
                if item_id and item_id in seen_ids:
                    continue
                if item_id:
                    seen_ids.add(item_id)
                merged.append({k: v for k, v in item.items() if k in self._LLM_FIELDS})

            return cp["summaries"], trim_sliding_window(merged, self.max_chars)

    def on_bus_event(self, event_type: str, data: dict[str, Any]) -> None:
        """Независимый подписчик `EventBus`: принимает события с `msg_id`, `thread_ack` и `thread_checkpoint`."""
        if not isinstance(data, dict):
            return
        if event_type == "thread_ack":
            acked = data.get("acked_id") or data.get("msg_id")
            if acked:
                self.mark_acked([acked])
            return
        if event_type == "thread_checkpoint":
            wm = data.get("watermark_seq")
            self.save_checkpoint(
                summaries=list(data.get("summaries") or ()),
                turns=list(data.get("turns") or ()),
                thread_rev=str(data.get("thread_rev") or ""),
                acked_ids=list(data.get("acked_ids") or ()),
                watermark_seq=int(wm) if wm is not None else None,
            )
            return
        if event_type not in _JOURNAL_ROLES or data.get("system") or data.get("ignore"):
            return
        content = data.get("content") or data.get("voice") or ""
        if not str(content).strip():
            return
        entry: dict[str, Any] = {
            "role": _JOURNAL_ROLES[event_type],
            "content": str(content),
        }
        if data.get("msg_id"):
            entry["id"] = str(data["msg_id"])
        self.append([entry])
