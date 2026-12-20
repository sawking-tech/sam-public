"""Инструмент SAM `compress_session`: сжатие, статус матрицы бакетов и ручные операции над тредом."""
from __future__ import annotations

from typing import Any, Awaitable, Callable

from memory.segments import parse_index_selector

from .. import compression

VALID_ACTIONS = ("compress", "semantic", "status", "ignore", "cut_blocks", "merge")


def _parse_targets(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    if isinstance(raw, str):
        return [p.strip() for p in raw.split(",") if p.strip()]
    return []


def _format_status(sid: str, msgs: list[dict], specs: tuple[compression.BucketSpec, ...]) -> str:
    stats = compression.bucket_stats(msgs, specs)
    total_limit = sum(s.max_msgs for s in specs)
    total_tok = sum(st["tokens"] for st in stats)
    total_max_tok = sum(s.max_tokens for s in specs)
    above = compression.above_ceiling(msgs, buckets=specs)
    lines = [
        f"Сессия {sid}: {len(msgs)}/{total_limit} записей, "
        f"{total_tok}/{total_max_tok} ток. (above_ceiling={above})",
    ]
    for st in stats:
        flag = " [overflow]" if st["overflow"] else ""
        lines.append(
            f"  B{st['level']}: {st['msgs']}/{st['max_msgs']} зап., "
            f"{st['tokens']}/{st['max_tokens']} ток.{flag}"
        )
    return "\n".join(lines)


def _format_semantic_result(res: dict | str) -> str:
    if isinstance(res, str):
        return res
    if res.get("fallback_mode") == "standard":
        return (
            f"Семантическая компрессия (откат на стандартное B0..B3): "
            f"{res.get('fallback_summary', '')} (причина: {res.get('fallback_reason', '')})"
        )
    if not res.get("ok"):
        return f"Семантическая компрессия прервана без изменений: {res.get('error', 'ошибка')}"
    src_label = "из пула (0 LLM)" if res.get("from_pool") else ("хвостовой temp-вызов" if res.get("llm_called") else "без вызова LLM")
    p = res.get("result")
    parts = [f"Семантическая компрессия ({src_label}):"]
    if p is not None:
        parts.append(
            f"{p.tokens_before} -> {p.tokens_after} ток., "
            f"эконом. {p.efficiency_before:.4f} -> {p.efficiency_after:.4f}, "
            f"применено: {len(p.applied)}"
        )
    else:
        parts.append("изменений не требуется")
    scopes = res.get("pool_scopes") or {}
    scope_txt = ", ".join(f"{k}:{v}" for k, v in scopes.items()) if scopes else "пусто"
    parts.append(f"в пуле осталось {res.get('pool_remaining', 0)} ({scope_txt})")
    audit = res.get("audit")
    if audit is not None and not audit.ok:
        parts.append("аудит: " + "; ".join(audit.warnings))
    return " | ".join(parts)


async def compress_session_impl(
    params: dict,
    *,
    default_session: str,
    session_repo: Any,
    archive_repo: Any,
    meta_repo: Any,
    compress_fn: Callable[[str, bool], Awaitable[str]],
    semantic_fn: Callable[[str, bool, bool], Awaitable[dict | str]] | None = None,
    buckets_fn: Callable[[], tuple[compression.BucketSpec, ...]] = compression.build_bucket_matrix,
) -> str:
    """Единая точка управления сжатием треда (матрица B0..B3, semantic-пул, ignore, cut_blocks, merge)."""
    sid = str(params.get("session_id") or default_session or "default").strip() or "default"
    action = str(params.get("action") or "compress").strip().lower()
    if action not in VALID_ACTIONS:
        return f"Неизвестное действие {action!r}; допустимо: {', '.join(VALID_ACTIONS)}"

    specs = buckets_fn()

    if action == "status":
        msgs = session_repo.get_all_for_compression(sid)
        return _format_status(sid, msgs, specs)

    if action == "semantic":
        if semantic_fn is None:
            return "Семантическая компрессия не подключена"
        dry_run = bool(params.get("dry_run", False))
        refresh = bool(params.get("refresh", False))
        res = await semantic_fn(sid, dry_run, refresh)
        return _format_semantic_result(res)

    if action == "compress":
        raw_force = params.get("force")
        force = True if raw_force is None else bool(raw_force)
        result = await compress_fn(sid, force)
        msgs = session_repo.get_all_for_compression(sid)
        return f"{result} | Матрица: {compression.format_bucket_brief(msgs, specs)}"

    all_msgs = session_repo.get_all_for_compression(sid)
    tokens = _parse_targets(params.get("target") or params.get("ids"))

    if action == "ignore":
        docs, err = compression.resolve_target_docs(all_msgs, tokens)
        if err:
            return err
        reason = str(params.get("reason") or "").strip() or compression.IGNORED_OFFTOPIC
        hidden = session_repo.hide_ids([d["_id"] for d in docs], reason)
        if meta_repo is not None:
            meta_repo.delete(sid)
        return f"Скрыто записей: {hidden} (причина: {reason})."

    if action == "cut_blocks":
        if len(tokens) != 1:
            return "Для cut_blocks нужен ровно 1 идентификатор в target"
        docs, err = compression.resolve_target_docs(all_msgs, tokens)
        if err:
            return err
        doc = docs[0]
        blocks_spec = params.get("blocks")
        n_blocks = len(compression.message_blocks(doc))
        drop = parse_index_selector(blocks_spec, n_blocks)
        if not drop:
            return f"Некорректный выбор подблоков {blocks_spec!r} (всего блоков: {n_blocks})"
        res = compression.cut_message_blocks(
            sid, doc, drop,
            session_repo=session_repo, archive_repo=archive_repo, meta_repo=meta_repo,
        )
        msg_id = str(doc.get("msg_id") or doc.get("_id") or "")
        if res is None:
            return f"Запись {msg_id} удалена целиком (вырезаны все {n_blocks} бл., оригинал в архиве)."
        return f"В записи {msg_id} вырезано подблоков: {len(drop)} (оригинал в архиве)."

    # action == "merge"
    docs, err = compression.resolve_target_docs(all_msgs, tokens)
    if err:
        return err
    if len(docs) < compression.GROUP_MIN:
        return f"Для merge нужно минимум {compression.GROUP_MIN} записи, выбрано {len(docs)}"
    text = str(params.get("text") or "").strip()
    if not text:
        return "Для merge нужен непустой текст сводки в text"
    try:
        level = int(params.get("level") or 1)
    except (TypeError, ValueError):
        return f"Неверный level={params.get('level')!r}; допустимо 1..{specs[-1].level}"
    if not (1 <= level <= specs[-1].level):
        return f"Уровень B{level} вне допустимого 1..{specs[-1].level}"
    merged = compression.merge_items_manual(
        sid, docs, text, dst_level=level,
        session_repo=session_repo, archive_repo=archive_repo, meta_repo=meta_repo,
    )
    return (
        f"Объединено {len(docs)} зап. в сводку B{level} "
        f"(id={merged.get('msg_id', '')}, span={merged.get('time_range', '')})."
    )
