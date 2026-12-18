"""Read-only доступ к файлам репозитория для главной модели SAM (без repo_edit/repo_exec).

Позволяет главной модели читать, искать и перечислять файлы внутри `repo_root` напрямую
за один ход под политиками и фильтром секретов `RepoToolbox`, с выгрузкой крупных ответов
`repo_read` в `WorkingBoard` и возвратом компактного превью со ссылкой на слот.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import hashlib
import re
from pathlib import Path
from typing import Any, Callable

from cortex.core.repo_tools import READ_TOOLS, RepoToolbox
from cortex.core.tool_policy import DENY, ToolPolicy
from cortex.core.working_board import BoardBudgetError, WorkingBoard

READONLY_TOOL_NAMES: tuple[str, ...] = READ_TOOLS
LARGE_READ_BOARD_CHARS = 2000
MAX_INLINE_READ_CHARS = 4000
PREVIEW_HEAD_CHARS = 900
PREVIEW_TAIL_CHARS = 300
BOARD_SLOT_PREFIX = "file:"
_MAX_SLOT_ID_LEN = 64
_SAFE_SLOT_CHARS_RE = re.compile(r"[^A-Za-z0-9._/-]+")


def _run_coro_sync(coro) -> str:
    """Выполнить корутину синхронно как в обычном потоке, так и внутри запущенного loop."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


def _parse_line_bound(value: Any, default: int | None) -> int | None:
    if value is None or value == "":
        return default
    try:
        return max(1, int(value))
    except (TypeError, ValueError):
        return default


def board_slot_id_for_read(rel_path: str, start_line: int = 1, end_line: int | None = None) -> str:
    """Построить детерминированный компактный id слота WorkingBoard для фрагмента `repo_read`."""
    norm_path = str(rel_path or "").replace("\\", "/").strip("/") or "file"
    range_tag = f"{max(1, int(start_line))}-{end_line if end_line is not None else 'end'}"
    digest = hashlib.sha1(f"{norm_path}:{range_tag}".encode("utf-8")).hexdigest()[:8]
    sanitized = _SAFE_SLOT_CHARS_RE.sub("_", norm_path).strip("_") or "file"
    reserved = len(BOARD_SLOT_PREFIX) + 1 + len(digest)
    max_slug_len = _MAX_SLOT_ID_LEN - reserved
    if len(sanitized) > max_slug_len:
        sanitized = sanitized[-max_slug_len:]
    return f"{BOARD_SLOT_PREFIX}{sanitized}:{digest}"


def _ro_fallback_slot_id(base_id: str) -> str:
    suffix = ":ro"
    max_base = _MAX_SLOT_ID_LEN - len(suffix)
    return f"{base_id[:max_base]}{suffix}"


def _format_preview(output: str, header: str, body_note: str) -> str:
    if len(output) <= PREVIEW_HEAD_CHARS + PREVIEW_TAIL_CHARS + 120:
        return f"{header}\n{output}"
    head = output[:PREVIEW_HEAD_CHARS].rstrip()
    tail = output[-PREVIEW_TAIL_CHARS:].lstrip()
    omitted = max(0, len(output) - len(head) - len(tail))
    return f"{header}\n{head}\n\n... [скрыто {omitted} симв. {body_note}]\n\n{tail}"


def _store_large_read(
    output: str,
    raw_path: str,
    params: dict[str, Any],
    *,
    ensure_board: Callable[[], WorkingBoard] | None,
    save_board: Callable[[WorkingBoard], bool] | None,
    inline_limit: int,
) -> str:
    start_line = _parse_line_bound(params.get("start_line"), 1) or 1
    end_line = _parse_line_bound(params.get("end_line"), None)
    slot_id = board_slot_id_for_read(raw_path, start_line, end_line)
    target_id = slot_id
    next_hint = (
        f"Для дочитывания по строкам вызови repo_read(path={raw_path!r}, start_line=..., end_line=...) "
        f"или смотри слот {target_id} в WorkingBoard."
    )

    if ensure_board is None or save_board is None:
        if len(output) <= inline_limit:
            return output
        return _format_preview(
            output,
            f"[repo_read ({len(output)} chars)]",
            f"Для чтения фрагмента вызови repo_read(path={raw_path!r}, start_line=..., end_line=...).",
        )

    board = ensure_board()
    existing = next((s for s in board.slots if s.id == slot_id), None)
    if existing is not None and existing.pinned:
        if existing.content == output:
            header = f"[WorkingBoard slot={slot_id} ({len(output)} chars)]"
            return f"{header}\n{output}" if len(output) <= inline_limit else _format_preview(output, header, next_hint)
        target_id = _ro_fallback_slot_id(slot_id)
        alt_existing = next((s for s in board.slots if s.id == target_id), None)
        if alt_existing is not None and alt_existing.pinned:
            header = f"[WorkingBoard: слот {target_id} закреплён (pinned=True) — фрагмент без записи на доску]"
            return f"{header}\n{output}" if len(output) <= inline_limit else _format_preview(output, header, next_hint)

    try:
        board.put(target_id, output, pinned=False, updated_by="repo_read")
    except BoardBudgetError as exc:
        header = f"[WorkingBoard: нет свободного бюджета ({exc}) — фрагмент выдан без записи на доску]"
        return f"{header}\n{output}" if len(output) <= inline_limit else _format_preview(output, header, next_hint)

    if not any(s.id == target_id for s in board.slots):
        pinned_chars = sum(len(s.content) for s in board.slots if s.pinned)
        avail = max(0, board.max_chars - pinned_chars)
        header = (
            f"[WorkingBoard: нет свободного бюджета ({len(output)} симв. > доступных {avail}) "
            "— фрагмент выдан без записи на доску]"
        )
        return f"{header}\n{output}" if len(output) <= inline_limit else _format_preview(output, header, next_hint)

    saved = save_board(board)

    if not saved:
        header = "[WorkingBoard: не удалось сохранить слот — фрагмент выдан напрямую]"
        return f"{header}\n{output}" if len(output) <= inline_limit else _format_preview(output, header, next_hint)

    header = f"[WorkingBoard slot={target_id} ({len(output)} chars)]"
    next_hint = (
        f"Полный текст в WorkingBoard slot={target_id}; для дочитывания по строкам вызови "
        f"repo_read(path={raw_path!r}, start_line=..., end_line=...)."
    )
    if len(output) <= inline_limit:
        return f"{header}\n{output}"
    return _format_preview(output, header, next_hint)


def call_readonly_repo_tool(
    name: str,
    params: dict[str, Any] | None,
    *,
    repo_root: Path,
    policy: ToolPolicy | None = None,
    ensure_board: Callable[[], WorkingBoard] | None = None,
    save_board: Callable[[WorkingBoard], bool] | None = None,
    board_threshold: int = LARGE_READ_BOARD_CHARS,
    inline_limit: int = MAX_INLINE_READ_CHARS,
) -> str:
    """Выполнить один read-only инструмент репозитория (`repo_list`, `repo_search`, `repo_read`)."""
    if name not in READONLY_TOOL_NAMES:
        return f"Ошибка: инструмент {name} недоступен (разрешено только чтение: {', '.join(READONLY_TOOL_NAMES)})"
    args = params if isinstance(params, dict) else {}
    if policy is not None and policy.decide(name, args) == DENY:
        return f"Ошибка: вызов {name} запрещён политикой tool_policy"

    toolbox = RepoToolbox(Path(repo_root), policy=policy, allowed_names=READONLY_TOOL_NAMES)
    output = _run_coro_sync(toolbox.call(name, args))
    if name != "repo_read" or output.startswith("Ошибка:") or len(output) < max(0, int(board_threshold)):
        return output

    return _store_large_read(
        output,
        str(args.get("path") or ""),
        args,
        ensure_board=ensure_board,
        save_board=save_board,
        inline_limit=max(1, int(inline_limit)),
    )


async def async_call_readonly_repo_tool(
    name: str,
    params: dict[str, Any] | None,
    *,
    repo_root: Path,
    policy: ToolPolicy | None = None,
    ensure_board: Callable[[], WorkingBoard] | None = None,
    save_board: Callable[[WorkingBoard], bool] | None = None,
    board_threshold: int = LARGE_READ_BOARD_CHARS,
    inline_limit: int = MAX_INLINE_READ_CHARS,
) -> str:
    """Неблокирующая обёртка для вызова read-only инструментов репозитория в event loop шлюза."""
    return await asyncio.to_thread(
        call_readonly_repo_tool,
        name,
        params,
        repo_root=repo_root,
        policy=policy,
        ensure_board=ensure_board,
        save_board=save_board,
        board_threshold=board_threshold,
        inline_limit=inline_limit,
    )
