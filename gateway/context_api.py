"""API, WebSocket и автовосстановление снимка Инспектора контекста (#86, ADR-MEM-004)."""
from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

from fastapi import APIRouter, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field

from cortex.core.working_board import (
    DEFAULT_BOARD_MAX_CHARS,
    PIN_BOTTOM,
    PIN_NONE,
    PIN_TOP,
    BoardError,
    BoardSlot,
    WorkingBoard,
)
from memory.context_builder import (
    DEFAULT_SLICE_MAX_CHARS,
    ContextInput,
    build_canonical_prompt,
    build_snapshot_state,
    compute_kv_diff,
    extract_context_slice,
    format_context_toc,
    inspect_context_frame,
)
from memory.context_snapshot import ContextSnapshotStore

from . import compression, self_config

SETTINGS_KEYS: tuple[str, ...] = (
    "context_history_limit",
    "context_window_tokens",
    "context_keep_recent",
    "context_b0_pct",
    "context_b3_max",
    "context_evict_pct",
    "context_trail_depth",
    "context_prefix_refresh_kv_pct",
)

_WS_WATCHED_EVENTS = frozenset({
    "user_message",
    "assistant_reply",
    "assistant_spoken",
    "tool_call",
    "tool_result",
    "compression_progress",
    "context_compressed",
    "context_updated",
    "history_ignored",
})
_WS_COALESCE_S = 0.12
_CLEAR_MODES = frozenset({"thread", "blobs", "soft", "all"})
IGNORED_FETCH_LIMIT = 50
ARCHIVED_FETCH_LIMIT = 20
DEFAULT_HIDDEN_PAGE_SIZE = 12
MAX_HIDDEN_PAGE_SIZE = 50


def safe_session_id(session_id: str | None) -> str:
    raw = (session_id or "default").strip()
    return raw or "default"


def _extract_doc_id(doc: dict[str, Any], *, include_orig: bool = False) -> str:
    if include_orig:
        return str(doc.get("_orig_id") or doc.get("_id") or doc.get("id") or "")
    return str(doc.get("_id") or doc.get("id") or doc.get("msg_id") or "")


def board_path_for(boards_dir: Path, session_id: str) -> Path:
    safe_sid = re.sub(r"[^a-zA-Z0-9._-]", "_", safe_session_id(session_id))
    return boards_dir / f"{safe_sid}.json"


@dataclass
class ContextApiDeps:
    get_session_repo: Callable[[], Any]
    get_archive_repo: Callable[[], Any]
    get_board: Callable[[str], WorkingBoard | None]
    save_board: Callable[[str, WorkingBoard], bool]
    boards_dir: Path
    snapshot_store: ContextSnapshotStore
    self_config: self_config.SelfConfig
    event_bus: Any
    build_context_input: Callable[[str, WorkingBoard | None, list[dict]], ContextInput]
    trigger_compress: Callable[[str, bool], Awaitable[str]]
    live_buckets: Callable[[], list[dict[str, Any]]] | None = None
    get_prefix_status: Callable[[str], dict[str, Any]] | None = None
    ws_limit: int = 20


class BoardActionBody(BaseModel):
    session_id: str = "default"
    slot_id: str = ""
    content: str | None = None
    zone: str | None = None
    ttl_turns: int | None = None
    position: str | int | None = None
    slot_ids: list[str] = Field(default_factory=list)
    new_id: str = ""
    summary: str = ""
    needle: str = ""
    include_pinned: bool = False


class ThreadActionBody(BaseModel):
    session_id: str = "default"
    ids: list[str] = Field(default_factory=list)
    doc_id: str = ""
    content: str = ""
    reason: str = ""
    slot_id: str = ""
    pin_zone: str = ""
    ttl_turns: int | None = None
    ignore_source: bool = False
    force: bool = False


class ClearContextBody(BaseModel):
    session_id: str = "default"
    mode: str = "soft"


class PrefixRefreshBody(BaseModel):
    session_id: str = "default"


class SettingsUpdateBody(BaseModel):
    session_id: str = "default"
    values: dict[str, int | float] = Field(default_factory=dict)


def _read_settings(cfg: self_config.SelfConfig) -> dict[str, int]:
    return {k: int(cfg.get(k, self_config.DEFAULTS[k])) for k in SETTINGS_KEYS}


def _serialize_buckets(settings: dict[str, int], custom_live: Callable[[], Any] | None = None) -> list[dict[str, Any]]:
    specs = (
        custom_live()
        if custom_live is not None
        else compression.build_bucket_matrix(
            limit=settings["context_history_limit"],
            b3_max=settings["context_b3_max"],
            b0_pct=settings["context_b0_pct"],
            evict_pct=settings["context_evict_pct"],
        )
    )
    out: list[dict[str, Any]] = []
    for s in specs:
        if isinstance(s, dict):
            out.append(dict(s))
        else:
            out.append({
                "level": int(s.level),
                "max_msgs": int(s.max_msgs),
                "max_tokens": int(s.max_tokens),
                "evict_pct": int(s.evict_pct),
            })
    return out


def _restore_board_from_snapshot(
    deps: ContextApiDeps, session_id: str
) -> tuple[WorkingBoard | None, dict[str, Any] | None, bool]:
    """Вернуть (board, restored_state, restored_from_snapshot)."""
    sid = safe_session_id(session_id)
    board = deps.get_board(sid)
    if board is not None:
        return board, None, False
    restored = deps.snapshot_store.restore_context(sid)
    if restored and restored.get("board_slots"):
        max_chars = max(256, int((restored.get("board_meta") or {}).get("max_chars") or DEFAULT_BOARD_MAX_CHARS))
        slots = [BoardSlot.from_dict(s) for s in restored["board_slots"] if isinstance(s, dict) and s.get("id")]
        restored_board = WorkingBoard(path=board_path_for(deps.boards_dir, sid), max_chars=max_chars, slots=slots)
        deps.save_board(sid, restored_board)
        return restored_board, restored, True
    return None, restored, False


def _ensure_mutable_board(deps: ContextApiDeps, session_id: str) -> WorkingBoard:
    sid = safe_session_id(session_id)
    board, _, _ = _restore_board_from_snapshot(deps, sid)
    if board is not None:
        return board
    return WorkingBoard(path=board_path_for(deps.boards_dir, sid), max_chars=DEFAULT_BOARD_MAX_CHARS)


def _load_thread_and_dropped(
    deps: ContextApiDeps,
    sid: str,
    history_limit: int,
    restored_state: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], bool, list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], str, int]:
    """Загрузить активный тред (с fallback на снимок) и отфильтрованные относительно опорного снимка ignored/archived записи."""
    srepo = deps.get_session_repo()
    arepo = deps.get_archive_repo()
    thread_docs = compression.fetch_recent_with_summaries(srepo, sid, history_limit)
    restored_thread = False
    if not thread_docs and restored_state and restored_state.get("thread_items"):
        thread_docs = [
            {
                "_id": it["id"],
                "role": it.get("role", "user"),
                "is_summary": int(it.get("compression_level") or 0) > 0,
                "compression_level": int(it.get("compression_level") or 0),
                "content": it.get("preview", ""),
            }
            for it in restored_state["thread_items"]
        ]
        restored_thread = True
    thread_docs = compression.order_thread_by_buckets(thread_docs)

    ref_items, ref_source, ref_seq = deps.snapshot_store.get_reference_thread_items(sid)
    curr_ids = {
        doc_id
        for d in thread_docs
        if isinstance(d, dict) and (doc_id := _extract_doc_id(d))
    }
    missing_ref_ids = {
        str(it.get("id") or "")
        for it in ref_items
        if it.get("id") and str(it.get("id") or "") not in curr_ids
    }
    raw_ignored = (
        list(srepo.get_ignored(sid, limit=IGNORED_FETCH_LIMIT))
        if (srepo is not None and hasattr(srepo, "get_ignored") and missing_ref_ids)
        else []
    )
    ignored_docs = [d for d in raw_ignored if isinstance(d, dict) and _extract_doc_id(d) in missing_ref_ids]
    raw_archived = (
        list(arepo.search("", sid, ARCHIVED_FETCH_LIMIT))
        if (arepo is not None and missing_ref_ids)
        else []
    )
    archived_docs = [
        d for d in raw_archived if isinstance(d, dict) and _extract_doc_id(d, include_orig=True) in missing_ref_ids
    ]
    return thread_docs, restored_thread, ignored_docs, archived_docs, ref_items, ref_source, ref_seq


def build_dry_run_frame(deps: ContextApiDeps, session_id: str) -> dict[str, Any]:
    """Собрать будущий кадр контекста без мутации состояния (0 side effects)."""
    sid = safe_session_id(session_id)
    settings = _read_settings(deps.self_config)

    board, restored_state, restored_flag = _restore_board_from_snapshot(deps, sid)
    thread_docs, restored_thread, ignored_docs, archived_docs, ref_items, ref_source, ref_seq = (
        _load_thread_and_dropped(deps, sid, settings["context_history_limit"], restored_state=restored_state)
    )
    restored_flag = restored_flag or restored_thread

    view_board = board if board is not None else WorkingBoard(path=board_path_for(deps.boards_dir, sid))
    inp = deps.build_context_input(sid, view_board, thread_docs)
    bucket_specs = _serialize_buckets(settings, deps.live_buckets)
    frame = inspect_context_frame(
        inp,
        thread_docs=thread_docs,
        ignored_docs=ignored_docs,
        archived_docs=archived_docs,
        bucket_specs=bucket_specs,
        keep_recent=settings["context_keep_recent"],
        window_limit_tokens=settings["context_window_tokens"],
    )
    curr_text, spans = build_canonical_prompt(frame["sections"])
    base_text, base_src, base_seq = deps.snapshot_store.get_kv_baseline(sid, curr_text)
    frame["section_spans"] = spans
    frame["kv_diff"] = compute_kv_diff(
        base_text,
        curr_text,
        spans,
        baseline_source=base_src,
        baseline_seq=base_seq,
    )
    frame["ghost_blocks"] = _build_ghost_blocks(frame, ref_items, ref_source, ref_seq)
    frame["dropped"]["snapshot_hidden"] = list(frame["ghost_blocks"])
    frame["dropped"]["snapshot_seq"] = ref_seq
    frame["prefix_freeze"] = (
        deps.get_prefix_status(sid)
        if deps.get_prefix_status is not None
        else {
            "state": "fresh",
            "stale": False,
            "frozen_hash": (frame.get("totals") or {}).get("prefix_hash", ""),
            "live_hash": (frame.get("totals") or {}).get("prefix_hash", ""),
            "threshold_pct": settings["context_prefix_refresh_kv_pct"],
        }
    )
    trail = deps.snapshot_store.list_trail(sid)
    return {
        "ok": True,
        "session_id": sid,
        "restored_from_snapshot": restored_flag,
        "frame": frame,
        "trail": trail,
        "settings": settings,
        "buckets": bucket_specs,
    }


def _seed_baseline_if_missing(deps: ContextApiDeps, sid: str, before_payload: dict[str, Any]) -> None:
    """Зафиксировать исходный кадр в snapshot_store перед первой ручной правкой, если снимка ещё нет."""
    if deps.snapshot_store.restore_context(sid) is not None:
        return
    state = build_snapshot_state(before_payload["frame"], before_payload["settings"])
    prompt_text, _ = build_canonical_prompt(before_payload["frame"]["sections"])
    deps.snapshot_store.record_state(
        sid,
        state,
        actor="system",
        action="baseline",
        summary="исходный кадр до правки",
        max_deltas=before_payload["settings"]["context_trail_depth"],
        prompt_text=prompt_text,
    )


def _build_ghost_blocks(
    frame: dict[str, Any],
    ref_items: list[dict[str, Any]],
    ref_source: str,
    ref_seq: int,
) -> list[dict[str, Any]]:
    """Собрать скрытые/удалённые относительно прошлого хода блоки для показа призраков в [4] Тред."""
    curr_ids = {
        str(it.get("id") or "")
        for bkt in ((frame.get("thread") or {}).get("buckets") or [])
        for it in (bkt.get("items") or [])
        if it.get("id")
    }
    dropped = frame.get("dropped") or {}
    ignored_by_id = {str(it.get("id") or ""): it for it in (dropped.get("ignored") or []) if it.get("id")}
    archived_by_id = {
        str(it.get("orig_id") or it.get("id") or ""): it
        for it in (dropped.get("archived_recent") or [])
        if (it.get("orig_id") or it.get("id"))
    }
    ghosts: list[dict[str, Any]] = []
    seen: set[str] = set()
    for idx, ref_it in enumerate(ref_items):
        rid = str(ref_it.get("id") or "")
        if not rid or rid in curr_ids or rid in seen:
            continue
        seen.add(rid)
        anchor_before_id = next(
            (str(x.get("id") or "") for x in ref_items[idx + 1:] if str(x.get("id") or "") in curr_ids),
            None,
        )
        anchor_after_id = next(
            (str(x.get("id") or "") for x in reversed(ref_items[:idx]) if str(x.get("id") or "") in curr_ids),
            None,
        )
        if rid in ignored_by_id:
            ign = ignored_by_id[rid]
            status = "ignored"
            reason = str(ign.get("reason") or "ignore")
            can_restore = True
            preview = str(ign.get("preview") or ref_it.get("preview") or "")
            chars = int(ign.get("chars") or ref_it.get("chars") or 0)
        else:
            arch = archived_by_id.get(rid) or {}
            status = "deleted"
            reason = str(arch.get("reason") or "removed")
            can_restore = False
            preview = str(arch.get("preview") or ref_it.get("preview") or "")
            chars = int(arch.get("chars") or ref_it.get("chars") or 0)
        ghosts.append({
            "id": rid,
            "role": ref_it.get("role", "user"),
            "compression_level": int(ref_it.get("compression_level") or 0),
            "chars": chars,
            "preview": preview,
            "status": status,
            "reason": reason,
            "can_restore": can_restore,
            "anchor_before_id": anchor_before_id,
            "anchor_after_id": anchor_after_id,
            "ref_source": ref_source,
            "ref_seq": ref_seq,
        })
    return ghosts


def _paginate_items(
    items: list[dict[str, Any]], page: int, page_size: int
) -> tuple[list[dict[str, Any]], int, int, int, int]:
    """Разбить список элементов на страницы с нормализацией границ `page` и `page_size`."""
    eff_page_size = max(1, min(MAX_HIDDEN_PAGE_SIZE, int(page_size)))
    total = len(items)
    total_pages = max(1, (total + eff_page_size - 1) // eff_page_size)
    eff_page = min(max(1, int(page)), total_pages)
    start = (eff_page - 1) * eff_page_size
    return items[start : start + eff_page_size], total, eff_page, eff_page_size, total_pages


def load_hidden_page(
    deps: ContextApiDeps,
    sid: str,
    *,
    seq: int | None = None,
    page: int = 1,
    page_size: int = DEFAULT_HIDDEN_PAGE_SIZE,
) -> dict[str, Any] | None:
    """Загрузить страницу скрытых блоков для текущего кадра или исторического снимка `seq`."""
    snap: dict[str, Any] | None = None
    if seq is not None:
        snap = deps.snapshot_store.get_snapshot_hidden(sid, seq)
        if snap is None:
            return None

    live_payload = build_dry_run_frame(deps, sid)
    live_items = list(live_payload["frame"].get("ghost_blocks") or [])
    all_items = live_items if seq is None else list(snap["items"])
    items, total, eff_page, eff_page_size, total_pages = _paginate_items(all_items, page, page_size)
    trail = live_payload["trail"]
    snapshots = [{"seq": None, "label": "Текущий снимок", "count": len(live_items)}] + [
        {
            "seq": s["seq"],
            "label": f"#{s['seq']} · {s['actor']} · {s['action']}",
            "count": int(s.get("hidden_count") or 0),
        }
        for s in trail["steps"]
    ]
    return {
        "ok": True,
        "session_id": sid,
        "seq": seq,
        "items": items,
        "total": total,
        "page": eff_page,
        "page_size": eff_page_size,
        "total_pages": total_pages,
        "snapshots": snapshots,
    }


def record_session_snapshot(
    deps: ContextApiDeps,
    session_id: str,
    *,
    actor: str,
    action: str,
    summary: str = "",
) -> dict[str, Any] | None:
    """Снять текущее каноническое состояние и сохранить в Base+10 дельт."""
    sid = safe_session_id(session_id)
    settings = _read_settings(deps.self_config)
    payload = build_dry_run_frame(deps, sid)
    state = build_snapshot_state(payload["frame"], settings)
    curr_text, _ = build_canonical_prompt(payload["frame"]["sections"])
    return deps.snapshot_store.record_state(
        sid,
        state,
        actor=actor,
        action=action,
        summary=summary,
        max_deltas=settings["context_trail_depth"],
        prompt_text=curr_text,
    )


def restore_all_boards_from_snapshots(deps: ContextApiDeps) -> list[str]:
    """При старте SAM восстановить недостающие файлы WorkingBoard из SQLite-снимков."""
    restored: list[str] = []
    for sid in deps.snapshot_store.sessions():
        if deps.get_board(sid) is not None:
            continue
        _, _, did_restore = _restore_board_from_snapshot(deps, sid)
        if did_restore:
            restored.append(sid)
    return restored


def _emit_context_updated(deps: ContextApiDeps, session_id: str, action: str) -> None:
    if deps.event_bus is not None:
        deps.event_bus.emit("context_updated", {"session": safe_session_id(session_id), "action": action})


def _list_sessions(deps: ContextApiDeps) -> list[dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {}
    srepo = deps.get_session_repo()
    if srepo is not None:
        for row in srepo.sessions_summary():
            sid = str(row.get("id") or "").strip()
            if not sid:
                continue
            last_dt = row.get("last")
            by_id[sid] = {
                "id": sid,
                "count": int(row.get("count") or 0),
                "last": last_dt.isoformat() if hasattr(last_dt, "isoformat") else (str(last_dt) if last_dt else None),
                "has_snapshot": False,
                "has_board": False,
            }
    if deps.boards_dir.is_dir():
        for p in deps.boards_dir.glob("*.json"):
            sid = p.stem
            item = by_id.setdefault(sid, {"id": sid, "count": 0, "last": None, "has_snapshot": False, "has_board": True})
            item["has_board"] = True
    for sid in deps.snapshot_store.sessions():
        item = by_id.setdefault(sid, {"id": sid, "count": 0, "last": None, "has_snapshot": True, "has_board": False})
        item["has_snapshot"] = True
    by_id.setdefault("default", {"id": "default", "count": 0, "last": None, "has_snapshot": False, "has_board": False})
    ordered = sorted(by_id.values(), key=lambda r: (0 if r["id"] == "default" else 1, r["id"]))
    return ordered


def make_router(deps: ContextApiDeps) -> APIRouter:
    router = APIRouter()

    @router.get("/sam/context/sessions")
    async def context_sessions():
        items = await asyncio.to_thread(_list_sessions, deps)
        return JSONResponse({"ok": True, "sessions": items}, headers={"Cache-Control": "no-store"})

    @router.get("/sam/context/frame")
    async def context_frame(session: str = "default"):
        payload = await asyncio.to_thread(build_dry_run_frame, deps, session)
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})

    @router.get("/sam/context/text")
    async def context_text(
        session: str = "default",
        section: str = "",
        block: str = "",
        bucket: str = "",
        toc: bool = False,
        offset: int = 0,
        max_chars: int = DEFAULT_SLICE_MAX_CHARS,
        headers: bool = True,
    ):
        sid = safe_session_id(session)

        def _slice() -> tuple[int, dict[str, Any], dict[str, Any], str]:
            payload = build_dry_run_frame(deps, sid)
            frame = payload["frame"]
            try:
                res = extract_context_slice(
                    frame,
                    session_id=sid,
                    sections=[x.strip() for x in section.split(",") if x.strip()],
                    blocks=[x.strip() for x in block.split(",") if x.strip()],
                    buckets=[x.strip() for x in bucket.split(",") if x.strip()],
                    toc=toc,
                    offset=offset,
                    max_chars=max_chars,
                    include_headers=headers,
                )
                return 200, frame, res, ""
            except ValueError as err:
                err_body = f"ERROR: {err}\n\n{format_context_toc(frame, sid)}"
                return 400, frame, {}, err_body

        status_code, frame, res, err_body = await asyncio.to_thread(_slice)
        if status_code != 200:
            return PlainTextResponse(err_body, status_code=status_code, headers={"Cache-Control": "no-store"})
        kv_hit = (frame.get("kv_diff") or {}).get("hit_pct", 0.0)
        return PlainTextResponse(
            res["text"],
            headers={
                "Cache-Control": "no-store",
                "X-SAM-Session": sid,
                "X-SAM-Total-Chars": str(res["total_chars"]),
                "X-SAM-Offset": str(res["offset"]),
                "X-SAM-Truncated": "true" if res["truncated"] else "false",
                "X-SAM-KV-Hit-Pct": str(kv_hit),
            },
        )

    @router.get("/sam/context/diff")
    async def context_diff(session: str = "default", seq: int = 1):
        step = await asyncio.to_thread(deps.snapshot_store.get_step_diff, safe_session_id(session), seq)
        if step is None:
            raise HTTPException(status_code=404, detail=f"Дельта #{seq} не найдена для сессии {session!r}")
        return JSONResponse({"ok": True, **step}, headers={"Cache-Control": "no-store"})

    @router.get("/sam/context/hidden")
    async def context_hidden(
        session: str = "default",
        seq: int | None = None,
        page: int = 1,
        page_size: int = DEFAULT_HIDDEN_PAGE_SIZE,
    ):
        sid = safe_session_id(session)
        data = await asyncio.to_thread(load_hidden_page, deps, sid, seq=seq, page=page, page_size=page_size)
        if data is None:
            raise HTTPException(status_code=404, detail=f"Снимок #{seq} не найден для сессии {sid!r}")
        return JSONResponse(data, headers={"Cache-Control": "no-store"})

    @router.get("/sam/context/compare")
    async def context_compare(session: str = "default", seq: int | None = None):
        sid = safe_session_id(session)
        if seq is not None and seq > 0:
            step = await asyncio.to_thread(deps.snapshot_store.get_step_diff, sid, seq)
            if step is None:
                raise HTTPException(status_code=404, detail=f"Дельта #{seq} не найдена для сессии {session!r}")
            before_text = step.get("before_prompt") or ""
            after_text = step.get("after_prompt") or ""
            return JSONResponse(
                {
                    "ok": True,
                    "session_id": sid,
                    "mode": "step",
                    "seq": seq,
                    "before_text": before_text,
                    "after_text": after_text,
                    "before_label": f"До #{seq} ({step['actor']} · {step['action']})",
                    "after_label": f"После #{seq}",
                    "step": {
                        "seq": step["seq"],
                        "ts": step["ts"],
                        "actor": step["actor"],
                        "action": step["action"],
                        "summary": step["summary"],
                    },
                    "has_changes": before_text != after_text,
                },
                headers={"Cache-Control": "no-store"},
            )

        def _live_compare() -> dict[str, Any]:
            payload = build_dry_run_frame(deps, sid)
            curr_text, _ = build_canonical_prompt(payload["frame"]["sections"])
            base_text, base_src, base_seq = deps.snapshot_store.get_kv_baseline(sid, curr_text)
            before_str = base_text or ""
            if base_text is None:
                before_lbl = "Нет сохранённой базы"
            elif base_src == "last_llm_request":
                before_lbl = f"Прошлый LLM-запрос (seq #{base_seq})"
            elif base_src == "prev_snapshot":
                before_lbl = f"Предыдущий снимок (seq #{base_seq})"
            else:
                before_lbl = f"Базовый снимок (seq #{base_seq})"
            return {
                "ok": True,
                "session_id": sid,
                "mode": "live",
                "seq": base_seq,
                "before_text": before_str,
                "after_text": curr_text,
                "before_label": before_lbl,
                "after_label": "Текущий кадр",
                "kv_diff": payload["frame"]["kv_diff"],
                "has_changes": before_str != curr_text,
            }

        data = await asyncio.to_thread(_live_compare)
        return JSONResponse(data, headers={"Cache-Control": "no-store"})

    @router.post("/sam/context/board/{action}")
    async def context_board_action(action: str, body: BoardActionBody):
        sid = safe_session_id(body.session_id)

        def _apply() -> dict[str, Any]:
            before = build_dry_run_frame(deps, sid)
            prev_prefix = before["frame"]["totals"]["prefix_hash"]
            board = _ensure_mutable_board(deps, sid)
            detail = ""

            if action == "put":
                if not body.slot_id.strip():
                    raise BoardError("не указан slot_id")
                zone = (body.zone or PIN_NONE).strip().lower()
                if zone == PIN_TOP:
                    slot = board.pin_top(body.slot_id, body.content or "", position=body.position or "top", updated_by="human")
                elif zone == PIN_BOTTOM:
                    slot = board.pin_bottom(body.slot_id, body.content or "", ttl_turns=body.ttl_turns, updated_by="human")
                else:
                    slot = board.put(body.slot_id, body.content or "", pinned=False, pin_zone=PIN_NONE, position=body.position, updated_by="human")
                detail = f"put {slot.id}"
            elif action == "pin_top":
                slot = board.pin_top(body.slot_id, body.content, position=body.position or "top", updated_by="human")
                detail = f"pin_top {slot.id}"
            elif action == "pin_bottom":
                slot = board.pin_bottom(body.slot_id, body.content, ttl_turns=body.ttl_turns, updated_by="human")
                detail = f"pin_bottom {slot.id}"
            elif action == "unpin":
                slot = board.unpin(body.slot_id)
                detail = f"unpin {slot.id} -> blobs head"
            elif action == "move":
                pos = body.position if body.position is not None else "top"
                slot = board.move(body.slot_id, pos)
                detail = f"move {slot.id} -> {pos}"
            elif action == "pack":
                if not body.new_id.strip() or not body.slot_ids:
                    raise BoardError("нужны new_id и непустой список slot_ids")
                pinned = (body.zone or "").strip().lower() in (PIN_TOP, PIN_BOTTOM)
                slot = board.pack(body.slot_ids, body.new_id, body.summary, pinned=pinned, position=body.position, updated_by="human")
                detail = f"pack -> {slot.id}"
            elif action == "drop":
                ok = board.drop(body.slot_id)
                if not ok:
                    raise BoardError(f"слот {body.slot_id!r} не найден")
                detail = f"drop {body.slot_id}"
            elif action == "clear_blobs":
                removed = board.clear_blobs()
                detail = f"clear_blobs ({removed})"
            elif action == "purge_matching":
                removed_ids = board.purge_matching(body.needle, include_pinned=body.include_pinned)
                detail = f"purge_matching {body.needle!r} ({len(removed_ids)})"
            else:
                raise HTTPException(status_code=404, detail=f"Неизвестное действие доски: {action!r}")

            deps.save_board(sid, board)
            record_session_snapshot(deps, sid, actor="human", action=f"board.{action}", summary=detail)
            after = build_dry_run_frame(deps, sid)
            kv_warn = after["frame"]["totals"]["prefix_hash"] != prev_prefix
            return {
                **after,
                "action": action,
                "detail": detail,
                "kv_cache_warning": kv_warn,
            }

        try:
            res = await asyncio.to_thread(_apply)
        except BoardError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        _emit_context_updated(deps, sid, f"board.{action}")
        return JSONResponse(res, headers={"Cache-Control": "no-store"})

    @router.post("/sam/context/thread/{action}")
    async def context_thread_action(action: str, body: ThreadActionBody):
        sid = safe_session_id(body.session_id)
        if action in ("move", "reorder"):
            raise HTTPException(
                status_code=400,
                detail="Перестановка сообщений в треде запрещена инвариантом хронологии (ADR-MEM-004)",
            )

        if action == "compress":
            before = await asyncio.to_thread(build_dry_run_frame, deps, sid)
            prev_prefix = before["frame"]["totals"]["prefix_hash"]
            msg = await deps.trigger_compress(sid, bool(body.force))
            await asyncio.to_thread(
                record_session_snapshot, deps, sid, actor="compressor", action="thread.compress", summary=msg
            )
            _emit_context_updated(deps, sid, "thread.compress")
            after = await asyncio.to_thread(build_dry_run_frame, deps, sid)
            return JSONResponse(
                {
                    **after,
                    "action": action,
                    "detail": msg,
                    "kv_cache_warning": after["frame"]["totals"]["prefix_hash"] != prev_prefix,
                },
                headers={"Cache-Control": "no-store"},
            )

        def _apply() -> dict[str, Any]:
            srepo = deps.get_session_repo()
            arepo = deps.get_archive_repo()
            if srepo is None:
                raise HTTPException(status_code=503, detail="Хранилище треда недоступно")
            before = build_dry_run_frame(deps, sid)
            if action in ("ignore", "delete_ids", "delete_last_exchange", "extract_to_board"):
                _seed_baseline_if_missing(deps, sid, before)
            prev_prefix = before["frame"]["totals"]["prefix_hash"]
            detail = ""

            if action == "ignore":
                cnt = srepo.hide_ids(body.ids, body.reason.strip() or "manual_inspector")
                detail = f"Скрыто блоков: {cnt}"
            elif action == "unignore":
                cnt = srepo.unignore_ids(body.ids)
                detail = f"Возвращено блоков: {cnt}"
            elif action == "delete_ids":
                if arepo is not None and body.ids:
                    all_docs = srepo.get_all_full(sid)
                    id_set = {str(x) for x in body.ids}
                    to_arch = [d for d in all_docs if isinstance(d, dict) and _extract_doc_id(d) in id_set]
                    if to_arch:
                        arepo.archive_messages(sid, to_arch, "inspector_delete")
                cnt = srepo.delete_by_ids(body.ids)
                detail = f"Удалено блоков: {cnt}"
            elif action == "delete_last_exchange":
                cnt = srepo.delete_last_exchange(sid)
                detail = f"delete_last_exchange ({cnt})"
            elif action == "edit_summary":
                if not body.doc_id.strip():
                    raise HTTPException(status_code=400, detail="Нужен doc_id сводки")
                ok = srepo.update_summary_content(body.doc_id, body.content)
                if not ok:
                    raise HTTPException(status_code=404, detail="Сводка не найдена")
                detail = f"edit_summary {body.doc_id[:8]}"
            elif action == "clear_summaries":
                cnt = srepo.clear_summaries(sid)
                detail = f"clear_summaries ({cnt})"
            elif action == "extract_to_board":
                if not body.doc_id.strip():
                    raise HTTPException(status_code=400, detail="Нужен doc_id записи")
                all_docs = srepo.get_all_full(sid)
                doc = next(
                    (d for d in all_docs if isinstance(d, dict) and _extract_doc_id(d) == body.doc_id),
                    None,
                )
                if doc is None:
                    raise HTTPException(status_code=404, detail="Запись не найдена в треде")
                board = _ensure_mutable_board(deps, sid)
                slot_id = (body.slot_id or f"note_{body.doc_id[:8]}").strip()
                content = body.content.strip() if body.content.strip() else str(doc.get("content") or "")
                zone = (body.pin_zone or PIN_NONE).strip().lower()
                if zone == PIN_TOP:
                    board.pin_top(slot_id, content, updated_by="human")
                elif zone == PIN_BOTTOM:
                    board.pin_bottom(slot_id, content, ttl_turns=body.ttl_turns, updated_by="human")
                else:
                    board.put(slot_id, content, pinned=False, pin_zone=PIN_NONE, updated_by="human")
                deps.save_board(sid, board)
                if body.ignore_source:
                    srepo.hide_ids([doc.get("_id") or body.doc_id], f"moved_to_board:{slot_id}")
                detail = f"extract_to_board -> {slot_id}"
            else:
                raise HTTPException(status_code=404, detail=f"Неизвестное действие треда: {action!r}")

            record_session_snapshot(deps, sid, actor="human", action=f"thread.{action}", summary=detail)
            after = build_dry_run_frame(deps, sid)
            return {
                **after,
                "action": action,
                "detail": detail,
                "kv_cache_warning": after["frame"]["totals"]["prefix_hash"] != prev_prefix,
            }

        try:
            res = await asyncio.to_thread(_apply)
        except BoardError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        _emit_context_updated(deps, sid, f"thread.{action}")
        return JSONResponse(res, headers={"Cache-Control": "no-store"})

    @router.post("/sam/context/clear")
    async def context_clear(body: ClearContextBody):
        sid = safe_session_id(body.session_id)
        mode = (body.mode or "").strip().lower()
        if mode not in _CLEAR_MODES:
            raise HTTPException(status_code=400, detail=f"Недопустимый режим /clear: {mode!r} (допустимо: thread, blobs, soft, all)")

        def _apply() -> dict[str, Any]:
            srepo = deps.get_session_repo()
            arepo = deps.get_archive_repo()
            board = _ensure_mutable_board(deps, sid)

            if mode in ("thread", "soft", "all") and srepo is not None:
                if arepo is not None:
                    docs = [d for d in srepo.get_all_full(sid) if d.get("role") != "summary"]
                    if docs:
                        arepo.archive_messages(sid, docs, f"manual_clear:{mode}")
                srepo.clear_session(sid)

            if mode == "blobs":
                board.clear_blobs()
                deps.save_board(sid, board)
            elif mode == "soft":
                board.clear_except_pin_top()
                deps.save_board(sid, board)
            elif mode == "all":
                board.clear_all()
                deps.save_board(sid, board)
                deps.snapshot_store.clear_session(sid, drop_all=True)

            if mode in ("thread", "soft", "all"):
                deps.snapshot_store.clear_frozen_prefix(sid)
            if mode != "all":
                record_session_snapshot(deps, sid, actor="human", action=f"clear.{mode}", summary=f"/clear {mode}")
            after = build_dry_run_frame(deps, sid)
            return {**after, "mode": mode}

        res = await asyncio.to_thread(_apply)
        _emit_context_updated(deps, sid, f"clear.{mode}")
        return JSONResponse(res, headers={"Cache-Control": "no-store"})

    @router.post("/sam/context/prefix/refresh")
    async def context_prefix_refresh(body: PrefixRefreshBody):
        sid = safe_session_id(body.session_id)

        def _apply() -> dict[str, Any]:
            deps.snapshot_store.clear_frozen_prefix(sid)
            record_session_snapshot(deps, sid, actor="human", action="prefix.refresh", summary="обновлён статический префикс")
            after = build_dry_run_frame(deps, sid)
            return {**after, "action": "prefix.refresh"}

        res = await asyncio.to_thread(_apply)
        _emit_context_updated(deps, sid, "prefix.refresh")
        return JSONResponse(res, headers={"Cache-Control": "no-store"})

    @router.get("/sam/context/settings")
    async def get_context_settings():
        settings = _read_settings(deps.self_config)
        buckets = _serialize_buckets(settings, deps.live_buckets)
        return JSONResponse({"ok": True, "settings": settings, "buckets": buckets}, headers={"Cache-Control": "no-store"})

    @router.post("/sam/context/settings")
    async def update_context_settings(body: SettingsUpdateBody):
        sid = safe_session_id(body.session_id)
        for key, val in body.values.items():
            if key not in SETTINGS_KEYS:
                raise HTTPException(status_code=400, detail=f"Ключ {key!r} не относится к настройкам контекста")
            ok, msg = deps.self_config.tune(key, val)
            if not ok:
                raise HTTPException(status_code=400, detail=msg)
        await asyncio.to_thread(
            record_session_snapshot,
            deps,
            sid,
            actor="human",
            action="settings.update",
            summary="обновлены настройки контекста",
        )
        _emit_context_updated(deps, sid, "settings.update")
        after = await asyncio.to_thread(build_dry_run_frame, deps, sid)
        return JSONResponse(after, headers={"Cache-Control": "no-store"})

    @router.websocket("/ws/context")
    async def context_ws(ws: WebSocket):
        await ws.accept()
        active_session = safe_session_id(ws.query_params.get("session"))
        q = deps.event_bus.subscribe() if deps.event_bus is not None else asyncio.Queue()

        async def _send_frame(reason: str = "init") -> None:
            payload = await asyncio.to_thread(build_dry_run_frame, deps, active_session)
            await ws.send_text(json.dumps({"type": "context_frame", "reason": reason, **payload}, ensure_ascii=False))

        try:
            await _send_frame("init")
        except Exception:
            if deps.event_bus is not None:
                deps.event_bus.unsubscribe(q)
            return

        async def _recv() -> None:
            nonlocal active_session
            try:
                while True:
                    raw = await ws.receive_text()
                    data = json.loads(raw)
                    if data.get("type") == "subscribe":
                        active_session = safe_session_id(data.get("session"))
                        await _send_frame("subscribe")
            except Exception:
                pass

        recv_task = asyncio.create_task(_recv())
        try:
            while True:
                getter = asyncio.ensure_future(q.get())
                done, _ = await asyncio.wait({getter, recv_task}, return_when=asyncio.FIRST_COMPLETED)
                if getter not in done:
                    getter.cancel()
                    break
                raw_ev = getter.result()
                if raw_ev == "__subscriber_dropped__":
                    await ws.close(code=1013, reason="context inspector fell behind")
                    break
                try:
                    ev = json.loads(raw_ev)
                except Exception:
                    continue
                ev_type = str(ev.get("type") or "")
                ev_sess = safe_session_id(ev.get("session")) if ev.get("session") else active_session
                should_push = ev_type in _WS_WATCHED_EVENTS and (
                    ev_sess == active_session or ev_type == "settings.update"
                )
                if not should_push:
                    continue
                # Сглаживаем пачку событий (например, серия tool_call + reply) в один кадр
                await asyncio.sleep(_WS_COALESCE_S)
                while not q.empty():
                    try:
                        q.get_nowait()
                    except asyncio.QueueEmpty:
                        break
                await _send_frame(ev_type)
        except (WebSocketDisconnect, Exception):
            pass
        finally:
            recv_task.cancel()
            if deps.event_bus is not None:
                deps.event_bus.unsubscribe(q)

    return router
