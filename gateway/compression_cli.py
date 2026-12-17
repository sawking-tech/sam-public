"""CLI-first интерфейс инспекции матрицы бакетов и ручных правок сжатия треда SAM.

Позволяет моделям, агентам и скриптам:
- смотреть заполнение матрицы бакетов (`status`);
- инспектировать записи и смысловые подблоки `[i.j]` (`show`);
- скрывать оффтоп (`ignore`), точечно вырезать подблоки (`cut-blocks`) и объединять записи в сводку (`merge`).
"""
from __future__ import annotations

import argparse
import os
from collections.abc import Mapping
from typing import Any

from common.cli_base import (
    EXIT_OK,
    EXIT_UNAVAILABLE,
    EXIT_USAGE,
    CliContext,
    CliError,
    emit_output,
    make_parser,
    read_text_arg,
    run_cli,
)
from memory.segments import parse_index_selector

from . import compression as _compression
from . import storage as _storage

DEFAULT_MIN_ID_PREFIX = 4


def _unpack_repos(repos: Any) -> tuple[Any, Any, Any, Any]:
    """Извлечь (session_repo, archive_repo, meta_repo, closer) из DI-аргумента или открыть StorageBundle."""
    if repos is not None:
        if isinstance(repos, Mapping):
            return repos["session_repo"], repos["archive_repo"], repos.get("meta_repo"), None
        if isinstance(repos, tuple) and len(repos) == 3:
            return repos[0], repos[1], repos[2], None
        return repos.session_repo, repos.archive_repo, getattr(repos, "meta_repo", None), None

    kind = _storage.resolve_store_kind()
    if kind == _storage.STORE_MONGO:
        try:
            from pymongo import MongoClient

            client = MongoClient(
                os.getenv("MONGODB_URI", "mongodb://localhost:27017"),
                serverSelectionTimeoutMS=2000,
            )
            client.admin.command("ping")
            db = client["sam"]
            bundle = _storage.create_mongo_bundle(db)
        except Exception as e:
            raise CliError(f"MongoDB недоступна: {e}", code=EXIT_UNAVAILABLE) from e
        return bundle.session_repo, bundle.archive_repo, bundle.meta_repo, client.close

    bundle = _storage.create_sqlite_bundle()
    return bundle.session_repo, bundle.archive_repo, bundle.meta_repo, bundle.close


def _find_docs_by_ids(all_msgs: list[dict], raw_ids: str) -> list[dict]:
    """Найти записи по `id1,id2,...` (msg_id, уникальному префиксу >= 4 симв. или _id) в порядке треда."""
    tokens = [p.strip() for p in (raw_ids or "").split(",") if p.strip()]
    docs, err = _compression.resolve_target_docs(all_msgs, tokens, min_prefix=DEFAULT_MIN_ID_PREFIX)
    if err:
        raise CliError(err, code=EXIT_USAGE)
    return docs


def _specs_for_args(args: argparse.Namespace) -> tuple[_compression.BucketSpec, ...]:
    limit = getattr(args, "limit", None)
    if limit is not None:
        if limit < 2:
            raise CliError("--limit должен быть >= 2", code=EXIT_USAGE)
        return _compression.build_bucket_matrix(limit=limit)
    return _compression.build_bucket_matrix()


def _cmd_status(args: argparse.Namespace, ctx: CliContext, session_repo: Any, stdout: Any) -> int:
    msgs = session_repo.get_all_for_compression(args.session)
    specs = _specs_for_args(args)
    stats = _compression.bucket_stats(msgs, specs)
    spec_by_lvl = {s.level: s for s in specs}

    rows: list[dict[str, Any]] = []
    lines = [
        f"session={args.session} total={len(msgs)}/{sum(s.max_msgs for s in specs)} "
        f"above_ceiling={_compression.above_ceiling(msgs, buckets=specs)}"
    ]
    for st in stats:
        lvl = int(st["level"])
        cap = _compression.local_slot_cap(spec_by_lvl[lvl]) if lvl > 0 else None
        row = {**st, **({"slot_cap": cap} if cap is not None else {})}
        rows.append(row)
        flag = " [OVERFLOW]" if st["overflow"] else ""
        cap_part = f" slot_cap={cap}" if cap is not None else ""
        lines.append(
            f"  B{lvl}: {st['msgs']}/{st['max_msgs']} msgs, {st['tokens']}/{st['max_tokens']} tok"
            f"{cap_part}{flag}"
        )

    emit_output(
        ctx,
        compact="\n".join(lines),
        data={
            "session": args.session,
            "total_msgs": len(msgs),
            "history_limit": sum(s.max_msgs for s in specs),
            "above_ceiling": _compression.above_ceiling(msgs, buckets=specs),
            "buckets": rows,
        },
        stdout=stdout,
    )
    return EXIT_OK


def _cmd_show(args: argparse.Namespace, ctx: CliContext, session_repo: Any, stdout: Any) -> int:
    msgs = session_repo.get_all_for_compression(args.session)
    specs = _specs_for_args(args)
    parts = _compression.partition_buckets(msgs, specs)
    max_lines = args.block_lines if args.block_lines is not None else _compression.COMPRESS_BLOCK_MAX_LINES
    max_chars = args.block_chars if args.block_chars is not None else _compression.COMPRESS_BLOCK_MAX_CHARS
    if max_lines < 1 or max_chars < 1:
        raise CliError("--block-lines и --block-chars должны быть >= 1", code=EXIT_USAGE)

    if args.bucket is not None:
        if args.bucket not in parts:
            raise CliError(f"Неизвестный бакет B{args.bucket} (доступны 0..{specs[-1].level})", code=EXIT_USAGE)
        levels = [args.bucket]
    else:
        levels = [s.level for s in reversed(specs)]

    compact_sections: list[str] = []
    json_items: list[dict[str, Any]] = []
    for lvl in levels:
        items = parts.get(lvl, [])
        if not items and args.bucket is None:
            continue
        formatted = _compression.format_items_for_planner(items, max_lines=max_lines, max_chars=max_chars)
        compact_sections.append(f"=== B{lvl} ({len(items)} зап.) ===\n{formatted or '(пусто)'}")
        for idx, doc in enumerate(items):
            blocks = _compression.message_blocks(doc, max_lines=max_lines, max_chars=max_chars)
            tr = (
                doc.get("time_range")
                or _compression.format_time_range(doc.get("ts_from"), doc.get("ts_to"))
                or _compression._fmt_ts(doc.get("timestamp"), "%Y-%m-%d %H:%M")
            )
            json_items.append({
                "level": lvl,
                "index": idx,
                "msg_id": doc.get("msg_id") or str(doc.get("_id") or ""),
                "role": doc.get("role", "user"),
                "channel": _compression.channel_of(doc),
                "time_range": tr,
                "tokens": _compression.message_tokens(doc),
                "source_msgs": int(doc.get("source_msgs") or 1),
                "blocks": blocks,
            })

    emit_output(
        ctx,
        compact="\n\n".join(compact_sections) if compact_sections else "(тред пуст)",
        data={"session": args.session, "items": json_items},
        stdout=stdout,
    )
    return EXIT_OK


def _cmd_ignore(args: argparse.Namespace, ctx: CliContext, repos: tuple[Any, Any, Any], stdout: Any) -> int:
    session_repo, _, meta_repo = repos
    all_msgs = session_repo.get_all_for_compression(args.session)
    docs = _find_docs_by_ids(all_msgs, args.ids)
    reason = args.reason or _compression.IGNORED_OFFTOPIC
    hidden = session_repo.hide_ids([d["_id"] for d in docs], reason)
    if meta_repo is not None:
        meta_repo.delete(args.session)
    msg_ids = [d.get("msg_id") or str(d.get("_id") or "") for d in docs]
    emit_output(
        ctx,
        compact=f"Скрыто записей: {hidden} ({', '.join(msg_ids)})",
        data={"session": args.session, "hidden": hidden, "msg_ids": msg_ids, "reason": reason},
        stdout=stdout,
    )
    return EXIT_OK


def _cmd_cut_blocks(args: argparse.Namespace, ctx: CliContext, repos: tuple[Any, Any, Any], stdout: Any) -> int:
    session_repo, archive_repo, meta_repo = repos
    max_lines = args.block_lines if args.block_lines is not None else _compression.COMPRESS_BLOCK_MAX_LINES
    max_chars = args.block_chars if args.block_chars is not None else _compression.COMPRESS_BLOCK_MAX_CHARS
    if max_lines < 1 or max_chars < 1:
        raise CliError("--block-lines и --block-chars должны быть >= 1", code=EXIT_USAGE)

    all_msgs = session_repo.get_all_for_compression(args.session)
    doc = _find_docs_by_ids(all_msgs, args.id.strip())[0]
    blocks = _compression.message_blocks(doc, max_lines=max_lines, max_chars=max_chars)
    drop = parse_index_selector(args.blocks, len(blocks))
    if drop is None:
        raise CliError(
            f"Некорректный селектор подблоков {args.blocks!r} для записи из {len(blocks)} бл.",
            code=EXIT_USAGE,
        )

    replaced = _compression.cut_message_blocks(
        args.session,
        doc,
        drop,
        session_repo=session_repo,
        archive_repo=archive_repo,
        meta_repo=meta_repo,
        max_lines=max_lines,
        max_chars=max_chars,
    )
    orig_id = doc.get("msg_id") or str(doc.get("_id") or "")
    if replaced is None:
        emit_output(
            ctx,
            compact=f"Вырезаны все подблоки ({len(drop)}/{len(blocks)}): запись {orig_id} скрыта в ignore",
            data={
                "session": args.session,
                "orig_msg_id": orig_id,
                "action": "ignored",
                "dropped_blocks": drop,
                "new_msg_id": None,
            },
            stdout=stdout,
        )
    else:
        new_id = replaced.get("msg_id") or str(replaced.get("_id") or "")
        emit_output(
            ctx,
            compact=f"Вырезано блоков {len(drop)}/{len(blocks)} из {orig_id} -> {new_id}",
            data={
                "session": args.session,
                "orig_msg_id": orig_id,
                "action": "cut",
                "dropped_blocks": drop,
                "new_msg_id": new_id,
                "content": replaced.get("content", ""),
            },
            stdout=stdout,
        )
    return EXIT_OK


def _cmd_merge(
    args: argparse.Namespace,
    ctx: CliContext,
    repos: tuple[Any, Any, Any],
    *,
    stdout: Any,
    stdin: Any,
) -> int:
    session_repo, archive_repo, meta_repo = repos
    if not (1 <= args.level <= 3):
        raise CliError("--level должен быть в диапазоне 1..3", code=EXIT_USAGE)
    all_msgs = session_repo.get_all_for_compression(args.session)
    docs = _find_docs_by_ids(all_msgs, args.ids)
    if len(docs) < 2:
        raise CliError("Для merge нужно минимум 2 различные записи треда", code=EXIT_USAGE)

    text = read_text_arg(args.text, stdin=stdin).strip()
    if not text:
        raise CliError("Текст сводки пустой (--text или stdin)", code=EXIT_USAGE)

    merged = _compression.merge_items_manual(
        args.session,
        docs,
        text,
        args.level,
        session_repo=session_repo,
        archive_repo=archive_repo,
        meta_repo=meta_repo,
    )
    msg_id = merged.get("msg_id") or str(merged.get("_id") or "")
    emit_output(
        ctx,
        compact=(
            f"Объединено {len(docs)} зап. -> B{args.level} id={msg_id} "
            f"[{merged.get('time_range', '')}] ({merged.get('source_msgs', len(docs))} исходн.)"
        ),
        data={
            "session": args.session,
            "msg_id": msg_id,
            "level": args.level,
            "time_range": merged.get("time_range", ""),
            "source_msgs": merged.get("source_msgs", len(docs)),
            "merged_count": len(docs),
        },
        stdout=stdout,
    )
    return EXIT_OK


def _add_sub_common_flags(parser: argparse.ArgumentParser) -> argparse.ArgumentParser:
    """Позволяет передавать --json / --compact / --node также после имени подкоманды."""
    fmt = parser.add_mutually_exclusive_group()
    fmt.add_argument("--json", dest="as_json", action="store_true", default=argparse.SUPPRESS)
    fmt.add_argument("--compact", dest="compact", action="store_true", default=argparse.SUPPRESS)
    parser.add_argument("--node", default=argparse.SUPPRESS)
    return parser


def build_parser() -> argparse.ArgumentParser:
    parser = make_parser(
        "python -m gateway.compression_cli",
        "Инспекция матрицы бакетов сжатия SAM и ручное редактирование треда.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_status = _add_sub_common_flags(sub.add_parser("status", help="Матрица бакетов B0..B3 и квоты сессии"))
    p_status.add_argument("--session", required=True, help="Идентификатор сессии")
    p_status.add_argument("--limit", type=int, default=None, help="Переопределить L (для расчёта матрицы)")

    p_show = _add_sub_common_flags(sub.add_parser("show", help="Показать записи бакета с датами и подблоками [i.j]"))
    p_show.add_argument("--session", required=True, help="Идентификатор сессии")
    p_show.add_argument("--bucket", type=int, default=None, help="Уровень бакета (0..3)")
    p_show.add_argument("--block-lines", type=int, default=None, help="Макс. строк на подблок")
    p_show.add_argument("--block-chars", type=int, default=None, help="Макс. символов на подблок")
    p_show.add_argument("--limit", type=int, default=None, help="Переопределить L (для расчёта матрицы)")

    p_ignore = _add_sub_common_flags(sub.add_parser("ignore", help="Пометить записи как оффтоп (остаются в БД, уходят из контекста)"))
    p_ignore.add_argument("--session", required=True, help="Идентификатор сессии")
    p_ignore.add_argument("--ids", required=True, help="Список msg_id (или префиксов >=4) через запятую")
    p_ignore.add_argument("--reason", default="", help="Причина скрытия в БД")

    p_cut = _add_sub_common_flags(sub.add_parser("cut-blocks", help="Точечно вырезать подблоки из записи (архив + плейсхолдер)"))
    p_cut.add_argument("--session", required=True, help="Идентификатор сессии")
    p_cut.add_argument("--id", required=True, help="msg_id (или уникальный префикс >=4) записи")
    p_cut.add_argument("--blocks", required=True, help="Селектор подблоков, например '0-2,4'")
    p_cut.add_argument("--block-lines", type=int, default=None, help="Макс. строк на подблок")
    p_cut.add_argument("--block-chars", type=int, default=None, help="Макс. символов на подблок")

    p_merge = _add_sub_common_flags(sub.add_parser("merge", help="Объединить записи в сводку уровня 1..3"))
    p_merge.add_argument("--session", required=True, help="Идентификатор сессии")
    p_merge.add_argument("--ids", required=True, help="Список >=2 msg_id (или префиксов >=4) через запятую")
    p_merge.add_argument("--level", required=True, type=int, help="Уровень целевого бакета (1..3)")
    p_merge.add_argument("--text", required=True, help="Текст сводки или '-' для чтения из stdin")

    return parser


def main(
    argv: list[str] | None = None,
    *,
    repos: Any = None,
    stdout: Any = None,
    stderr: Any = None,
    stdin: Any = None,
) -> int:
    parser = build_parser()

    def _handler(args: argparse.Namespace, ctx: CliContext) -> int:
        session_repo, archive_repo, meta_repo, closer = _unpack_repos(repos)
        try:
            if args.command == "status":
                return _cmd_status(args, ctx, session_repo, stdout)
            if args.command == "show":
                return _cmd_show(args, ctx, session_repo, stdout)
            if args.command == "ignore":
                return _cmd_ignore(args, ctx, (session_repo, archive_repo, meta_repo), stdout)
            if args.command == "cut-blocks":
                return _cmd_cut_blocks(args, ctx, (session_repo, archive_repo, meta_repo), stdout)
            if args.command == "merge":
                return _cmd_merge(args, ctx, (session_repo, archive_repo, meta_repo), stdout=stdout, stdin=stdin)
            raise CliError(f"Неизвестная команда: {args.command}", code=EXIT_USAGE)
        finally:
            if closer is not None:
                closer()

    return run_cli(parser, argv, _handler, stderr=stderr)


if __name__ == "__main__":
    raise SystemExit(main())
