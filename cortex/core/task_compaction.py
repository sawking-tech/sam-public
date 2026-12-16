"""Рабочий режим памяти задач `task:*` (`TaskCompaction`, ADR-031, #46).

Чистый модуль в `cortex/core/` (0 зависимостей от `gateway/` и БД):
- `offload_tool_result`: выгружает тяжёлый вывод инструмента в незакреплённый слот `WorkingBoard`,
  оставляя в ленте диалога только компактную ссылку с превью (в `sam.db` не попадают копии репо).
- `compact_task_messages`: срабатывает **только** при заполнении >= `trigger_ratio` (75–80%) окна
  модели и сворачивает самые старые тяжёлые `tool`-сообщения в короткие ссылки, не трогая `system`,
  `user`/`assistant` рассуждения и свежий хвост последних ходов.
- `compact_for_storage`: гарантирует, что перед сохранением в `sam.db` (`worker_sessions`)
  многокилобайтные `tool`-дампы сжаты до компактных указателей с превью.
"""
from __future__ import annotations

import json
import re
from typing import Any

from common.env import env_float, env_int
from .working_board import WorkingBoard

DEFAULT_TASK_WINDOW_CHARS = env_int("SAM_TASK_WINDOW_CHARS", 180_000)
DEFAULT_COMPACTION_TRIGGER = env_float("SAM_TASK_COMPACTION_RATIO", 0.75)
OFFLOAD_THRESHOLD_CHARS = env_int("SAM_TOOL_OFFLOAD_CHARS", 2_000)
STORAGE_TOOL_MAX_CHARS = env_int("SAM_STORAGE_TOOL_MAX_CHARS", 600)
PREVIEW_CHARS = 240
PROTECTED_TAIL_MESSAGES = 6  # последние 6 сообщений (свежие шаги) никогда не сворачиваются

_SAFE_SLOT_RE = re.compile(r"[^a-zA-Z0-9._-]+")


def _msg_size(msg: dict[str, Any]) -> int:
    total = len(str(msg.get("content") or ""))
    if msg.get("tool_calls"):
        total += len(json.dumps(msg["tool_calls"], ensure_ascii=False))
    return total


def _make_slot_id(tool_name: str, hint: str = "") -> str:
    raw = f"tool_{tool_name}_{hint}" if hint else f"tool_{tool_name}"
    cleaned = _SAFE_SLOT_RE.sub("_", raw).strip("_")[:56]
    return cleaned or "tool_output"


def _extract_hint(args: dict[str, Any] | None) -> str:
    if not isinstance(args, dict):
        return ""
    for key in ("path", "file", "name", "command", "query", "url"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            tail = val.strip().replace("\\", "/").rsplit("/", 1)[-1]
            return tail[:28]
    return ""


def _compact_tool_stub(tool_name: str, content: str, *, slot_id: str | None = None) -> str:
    preview = " ".join(content[:PREVIEW_CHARS].split())
    lines = content.count("\n") + 1
    loc = f", слот L1 `{slot_id}`" if slot_id else ""
    return f"[свёрнутый вывод {tool_name}: {len(content)} симв., {lines} стр.{loc}; превью: {preview}...]"


def offload_tool_result(
    tool_name: str,
    args: dict[str, Any] | None,
    result: str,
    board: WorkingBoard,
    *,
    threshold_chars: int = OFFLOAD_THRESHOLD_CHARS,
) -> tuple[str, str | None]:
    """Если `result` длиннее `threshold_chars`, выгрузить его в слот `WorkingBoard` и вернуть ссылку.

    Возвращает `(text_for_history, slot_id_or_None)`.
    """
    text = str(result or "")
    if len(text) <= threshold_chars:
        return text, None
    hint = _extract_hint(args)
    slot_id = _make_slot_id(tool_name, hint)
    board.put(slot_id, text, pinned=False)
    return _compact_tool_stub(tool_name, text, slot_id=slot_id), slot_id


def compact_task_messages(
    messages: list[dict[str, Any]],
    *,
    max_window_chars: int = DEFAULT_TASK_WINDOW_CHARS,
    trigger_ratio: float = DEFAULT_COMPACTION_TRIGGER,
    protected_tail: int = PROTECTED_TAIL_MESSAGES,
    min_tool_chars: int = STORAGE_TOOL_MAX_CHARS,
) -> tuple[list[dict[str, Any]], bool]:
    """Сжать старые тяжёлые `tool`-сообщения ТОЛЬКО при заполнении >= `trigger_ratio` окна.

    Не трогает `system`, `user`, `assistant` (ход мыслей и контракты) и последние `protected_tail`
    сообщений. Возвращает `(messages_copy, did_compact)`.
    """
    if not messages:
        return [], False
    total = sum(_msg_size(m) for m in messages)
    threshold = int(max(1024, max_window_chars) * max(0.1, min(trigger_ratio, 0.99)))
    if total < threshold:
        return list(messages), False

    target = int(max_window_chars * 0.6)  # сжимаем с запасом до 60%, чтобы не срабатывать на каждом шаге
    cutoff = max(1, len(messages) - max(0, protected_tail))
    out = [dict(m) for m in messages]
    compacted = False

    for i in range(cutoff):
        if total <= target:
            break
        msg = out[i]
        if msg.get("role") != "tool":
            continue
        content = str(msg.get("content") or "")
        if len(content) <= min_tool_chars or content.startswith("[свёрнутый вывод "):
            continue
        stub = _compact_tool_stub(str(msg.get("name") or "tool"), content)
        total -= len(content) - len(stub)
        msg["content"] = stub
        compacted = True

    return out, compacted


def compact_for_storage(
    messages: list[dict[str, Any]],
    *,
    max_tool_chars: int = STORAGE_TOOL_MAX_CHARS,
) -> list[dict[str, Any]]:
    """Подготовить историю `task:*` к сохранению в `sam.db`: убрать сырые многокилобайтные `tool`-дампы."""
    out: list[dict[str, Any]] = []
    for m in messages:
        copy = dict(m)
        if copy.get("role") == "tool":
            content = str(copy.get("content") or "")
            if len(content) > max_tool_chars and not content.startswith("[свёрнутый вывод "):
                copy["content"] = _compact_tool_stub(str(copy.get("name") or "tool"), content)
        out.append(copy)
    return out
