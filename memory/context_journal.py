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
import time
import uuid
from pathlib import Path
from typing import Any

from common import bus_health, log_tail
from common.env import env_int

SHORT_MEMORY_FILE = "cortex-short-memory.jsonl"
DEFAULT_WINDOW_CHARS = env_int("SAM_RECOVERY_WINDOW_CHARS", 240_000)
SHORT_MEMORY_WINDOW_CHARS = env_int("SAM_CORTEX_SHORT_MEMORY_CHARS", 32_000)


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
        self.max_chars = max_chars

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
        """Дописать новые сообщения в JSONL (с автогенерацией `id`, `at` и маскировкой секретов)."""
        if not messages:
            return []
        ids: list[str] = []
        now = time.time()
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as fh:
                for msg in messages:
                    clean = _scrub_obj(dict(msg))
                    entry_id = str(clean.get("id") or uuid.uuid4().hex[:12])
                    clean["id"] = entry_id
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

    def evict_acked(self, acked_ids: Any) -> int:
        """Pre-turn вырезание подтверждённых `ACK(msg_id)` записей из любой глубины журнала.

        Возвращает количество удалённых записей. Если совпадений нет — файл не перезаписывается.
        """
        targets = {str(x) for x in (acked_ids or ()) if x}
        if not targets:
            return 0
        entries = self._read_raw()
        if not entries:
            return 0
        kept = [e for e in entries if str(e.get("id") or "") not in targets]
        removed = len(entries) - len(kept)
        if removed == 0:
            return 0
        return removed if self._write_raw_atomic(kept) else 0
