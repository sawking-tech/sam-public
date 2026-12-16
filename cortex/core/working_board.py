"""Программируемая L1-борда (оперативная память) Cortex: единая очередь слотов с `pinned` и CLI (ADR-031).

Чистый модуль в `cortex/core/` (0 зависимостей от `gateway/` и органов):
- одна упорядоченная очередь блоков `BoardSlot(id, content, pinned, updated_at)`;
- `pinned=True` — замороженный блок, плавающее окно его не вытесняет (можно закрепить вверху ради
  стабильного prompt cache, внизу ради горячего фокуса или в произвольной позиции);
- `pinned=False` — обычные блоки, при переполнении бюджета вытесняются самые старые (FIFO);
- управление без раздувания JSON-схем tools: CLI-first интерфейс `python -m cortex.core.working_board`.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from common import bus_health, cli_base, log_tail
from common.env import env_int

DEFAULT_BOARD_MAX_CHARS = env_int("SAM_WORKING_BOARD_MAX_CHARS", 32_000)
DEFAULT_MAX_PINNED_SLOTS = env_int("SAM_WORKING_BOARD_MAX_PINNED_SLOTS", 8)
DEFAULT_PINNED_RATIO = 0.5  # по умолчанию pinned не занимают больше 50% бюджета борды
DEFAULT_BOARD_FILE = bus_health.BUS_DIR / "cortex-board.json"
BOARD_SCHEMA_VERSION = 1


class BoardError(ValueError):
    """Ошибка операции над L1 WorkingBoard (неизвестный слот, переполнение бюджета pinned и т.д.)."""


class BoardBudgetError(BoardError):
    """Запрошенная операция превышает бюджет борды даже после вытеснения всех незамороженных слотов."""


@dataclass
class BoardSlot:
    id: str
    content: str
    pinned: bool = False
    updated_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "content": self.content,
            "pinned": self.pinned,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BoardSlot:
        return cls(
            id=str(data.get("id") or ""),
            content=str(data.get("content") or ""),
            pinned=bool(data.get("pinned", False)),
            updated_at=float(data.get("updated_at") or 0.0),
        )


def _normalize_slot_id(slot_id: str) -> str:
    clean = (slot_id or "").strip()
    if not clean or len(clean) > 64 or any(ch.isspace() for ch in clean):
        raise BoardError(f"недопустимый id слота: {slot_id!r}")
    return clean


def _resolve_index(position: str | int | None, length: int) -> int:
    if position is None or position == "bottom":
        return length
    if position == "top":
        return 0
    if isinstance(position, str):
        raw = position.strip().lower()
        if raw == "top":
            return 0
        if raw == "bottom":
            return length
        try:
            idx = int(raw)
        except ValueError as e:
            raise BoardError(f"недопустимая позиция: {position!r}") from e
    else:
        idx = int(position)
    if idx < 0:
        return max(0, length + idx + 1)
    return min(idx, length)


class WorkingBoard:
    """Единая упорядоченная очередь L1-слотов с заморозкой (`pinned`) и контролем бюджета."""

    def __init__(
        self,
        *,
        path: Path | None = None,
        max_chars: int = DEFAULT_BOARD_MAX_CHARS,
        max_pinned_chars: int | None = None,
        max_pinned_slots: int = DEFAULT_MAX_PINNED_SLOTS,
        slots: Iterable[BoardSlot] = (),
    ) -> None:
        self.path = path
        self.max_chars = max(256, int(max_chars))
        self.max_pinned_chars = (
            max(128, min(int(max_pinned_chars), self.max_chars))
            if max_pinned_chars is not None
            else max(128, int(self.max_chars * DEFAULT_PINNED_RATIO))
        )
        self.max_pinned_slots = max(1, int(max_pinned_slots))
        self.slots: list[BoardSlot] = list(slots)

    @classmethod
    def load(cls, path: Path = DEFAULT_BOARD_FILE, *, max_chars: int = DEFAULT_BOARD_MAX_CHARS) -> WorkingBoard:
        doc = bus_health.read(path)
        if not isinstance(doc, dict):
            return cls(path=path, max_chars=max_chars)
        raw_slots = doc.get("slots")
        loaded = [BoardSlot.from_dict(s) for s in raw_slots if isinstance(s, dict) and s.get("id")] if isinstance(raw_slots, list) else []
        board_max = int(doc.get("max_chars") or max_chars)
        return cls(path=path, max_chars=board_max, slots=loaded)

    def save(self, path: Path | None = None) -> bool:
        target = path or self.path
        if target is None:
            return False
        doc = {
            "schema_version": BOARD_SCHEMA_VERSION,
            "max_chars": self.max_chars,
            "total_chars": self.total_chars,
            "slots": [s.to_dict() for s in self.slots],
        }
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            bus_health.write(target, doc)
            return True
        except OSError:
            return False

    @property
    def total_chars(self) -> int:
        return sum(len(s.content) for s in self.slots)

    def _find_idx(self, slot_id: str) -> int | None:
        for i, s in enumerate(self.slots):
            if s.id == slot_id:
                return i
        return None

    def _enforce_budget(self, candidate: list[BoardSlot]) -> list[BoardSlot]:
        """Проверить квоту `pinned` и вытеснить самые старые `pinned=False` слоты FIFO до `max_chars`."""
        pinned_slots = [s for s in candidate if s.pinned]
        pinned_chars = sum(len(s.content) for s in pinned_slots)
        if len(pinned_slots) > self.max_pinned_slots or pinned_chars > self.max_pinned_chars:
            heaviest = sorted(pinned_slots, key=lambda s: len(s.content), reverse=True)[:3]
            hint = ", ".join(f"{s.id}({len(s.content)})" for s in heaviest)
            raise BoardBudgetError(
                f"превышена квота pinned ({len(pinned_slots)}/{self.max_pinned_slots} слотов, "
                f"{pinned_chars}/{self.max_pinned_chars} симв.); самые тяжёлые: {hint}"
            )

        work = list(candidate)
        total = sum(len(s.content) for s in work)
        while total > self.max_chars:
            unpinned_idx = next((i for i, s in enumerate(work) if not s.pinned), None)
            if unpinned_idx is None:
                raise BoardBudgetError(
                    f"переполнение бюджета L1-борды ({total} > {self.max_chars}): "
                    f"все оставшиеся слоты заморожены (pinned=True)"
                )
            removed = work.pop(unpinned_idx)
            total -= len(removed.content)
        return work

    def put(
        self,
        slot_id: str,
        content: str,
        *,
        pinned: bool | None = None,
        position: str | int | None = None,
        now: float | None = None,
    ) -> BoardSlot:
        """Положить или обновить слот в нужной позиции; при нехватке бюджета вытеснить старые unpinned."""
        clean_id = _normalize_slot_id(slot_id)
        safe_content = log_tail.scrub_log_text(content or "")
        ts = time.time() if now is None else now

        work = list(self.slots)
        existing_idx = next((i for i, s in enumerate(work) if s.id == clean_id), None)
        if existing_idx is not None:
            prev = work.pop(existing_idx)
            slot = BoardSlot(
                id=clean_id,
                content=safe_content,
                pinned=prev.pinned if pinned is None else bool(pinned),
                updated_at=ts,
            )
            idx = existing_idx if position is None else _resolve_index(position, len(work))
        else:
            slot = BoardSlot(
                id=clean_id,
                content=safe_content,
                pinned=bool(pinned) if pinned is not None else False,
                updated_at=ts,
            )
            idx = _resolve_index(position, len(work))

        work.insert(idx, slot)
        self.slots = self._enforce_budget(work)
        return slot

    def pin(self, slot_id: str, pinned: bool = True, *, position: str | int | None = None) -> BoardSlot:
        """Заморозить или разморозить слот (опционально переставив в `position`)."""
        clean_id = _normalize_slot_id(slot_id)
        work = list(self.slots)
        idx = next((i for i, s in enumerate(work) if s.id == clean_id), None)
        if idx is None:
            raise BoardError(f"слот {clean_id!r} не найден")
        slot = work.pop(idx)
        updated = BoardSlot(id=slot.id, content=slot.content, pinned=bool(pinned), updated_at=slot.updated_at)
        target_idx = idx if position is None else _resolve_index(position, len(work))
        work.insert(target_idx, updated)
        self.slots = self._enforce_budget(work)
        return updated

    def move(self, slot_id: str, position: str | int) -> BoardSlot:
        """Переставить слот в произвольную позицию (`top`, `bottom` или индекс)."""
        clean_id = _normalize_slot_id(slot_id)
        idx = self._find_idx(clean_id)
        if idx is None:
            raise BoardError(f"слот {clean_id!r} не найден")
        slot = self.slots.pop(idx)
        target_idx = _resolve_index(position, len(self.slots))
        self.slots.insert(target_idx, slot)
        return slot

    def pack(
        self,
        slot_ids: Iterable[str],
        new_id: str,
        summary: str,
        *,
        pinned: bool = False,
        position: str | int | None = None,
        now: float | None = None,
    ) -> BoardSlot:
        """Упаковать несколько слотов в один компактный слот `new_id` на месте первого из них."""
        clean_new = _normalize_slot_id(new_id)
        targets = [_normalize_slot_id(sid) for sid in slot_ids if sid and sid.strip()]
        if not targets:
            raise BoardError("не указаны слоты для упаковки")
        target_set = set(targets)
        first_pos: int | None = None
        remaining: list[BoardSlot] = []
        found: set[str] = set()
        for i, s in enumerate(self.slots):
            if s.id in target_set:
                found.add(s.id)
                if first_pos is None:
                    first_pos = len(remaining)
            elif s.id == clean_new:
                if first_pos is None:
                    first_pos = len(remaining)
            else:
                remaining.append(s)
        missing = [sid for sid in targets if sid not in found]
        if missing:
            raise BoardError(f"слоты для упаковки не найдены: {', '.join(missing)}")

        slot = BoardSlot(
            id=clean_new,
            content=log_tail.scrub_log_text(summary or ""),
            pinned=bool(pinned),
            updated_at=time.time() if now is None else now,
        )
        insert_at = first_pos if position is None and first_pos is not None else _resolve_index(position, len(remaining))
        remaining.insert(insert_at, slot)
        self.slots = self._enforce_budget(remaining)
        return slot

    def drop(self, slot_id: str) -> bool:
        """Удалить слот и освободить бюджет L1."""
        clean_id = _normalize_slot_id(slot_id)
        idx = self._find_idx(clean_id)
        if idx is None:
            return False
        self.slots.pop(idx)
        return True

    def clear_blobs(self) -> int:
        """Оперативно очистить все незакреплённые слоты доски, сохранив проверенные `pinned`."""
        before = len(self.slots)
        self.slots = [s for s in self.slots if s.pinned]
        return before - len(self.slots)

    def purge_matching(self, needle: str, *, include_pinned: bool = False) -> list[str]:
        """Вычистить слоты, содержащие `needle` (в id или content), чтобы внешний агент мог убрать бред."""
        term = (needle or "").strip().lower()
        if not term:
            return []
        removed: list[str] = []
        kept: list[BoardSlot] = []
        for s in self.slots:
            matched = term in s.id.lower() or term in s.content.lower()
            if matched and (include_pinned or not s.pinned):
                removed.append(s.id)
            else:
                kept.append(s)
        self.slots = kept
        return removed

    @property
    def pinned_chars(self) -> int:
        return sum(len(s.content) for s in self.slots if s.pinned)

    @property
    def pinned_count(self) -> int:
        return sum(1 for s in self.slots if s.pinned)

    def oldest_evictable_id(self) -> str | None:
        """ID самого старого незакреплённого слота, который первым вылетит по FIFO."""
        for s in self.slots:
            if not s.pinned:
                return s.id
        return None

    def pressure_summary(self) -> str:
        """Компактная строка давления на рабочую доску и квоту pinned."""
        pct = int(round((self.total_chars / self.max_chars) * 100)) if self.max_chars else 0
        victim = self.oldest_evictable_id()
        victim_part = f", под вытеснением: {victim}" if victim else ""
        return (
            f"доска {self.total_chars}/{self.max_chars} ({pct}%{victim_part}), "
            f"pinned {self.pinned_chars}/{self.max_pinned_chars} ({self.pinned_count}/{self.max_pinned_slots})"
        )

    def toc(self) -> str:
        """Компактное оглавление слотов и остаток бюджета для модели."""
        items = [
            f"{i}:{'PIN:' if s.pinned else ''}{s.id}({len(s.content)})"
            for i, s in enumerate(self.slots)
        ]
        body = ", ".join(items) if items else "пусто"
        return f"L1 WorkingBoard ({self.total_chars}/{self.max_chars} chars): [{body}]"

    def render_pinned(self) -> str:
        """Рендер только закреплённых слотов (блок [2], для кэшируемого system-префикса без динамического toc)."""
        pinned = [s for s in self.slots if s.pinned]
        if not pinned:
            return ""
        return "\n\n".join(f"### [PIN:{s.id}]\n{s.content}" for s in pinned)

    def render_blobs(self) -> str:
        """Рендер только незакреплённых слотов + оглавление (блок [5], без дублирования pinned)."""
        blobs = [s for s in self.slots if not s.pinned]
        if not blobs and not self.slots:
            return ""
        parts = [f"### [BLOB:{s.id}]\n{s.content}" for s in blobs]
        parts.append(f"---\n{self.toc()}")
        return "\n\n".join(parts)

    def render(self) -> str:
        """Собрать все слоты строго в их текущем порядке + компактное оглавление внизу."""
        if not self.slots:
            return ""
        blocks = [
            f"### [L1:{'PIN:' if s.pinned else ''}{s.id}]\n{s.content}"
            for s in self.slots
        ]
        blocks.append(f"---\n{self.toc()}")
        return "\n\n".join(blocks)


def cli_main(argv: list[str] | None = None) -> int:
    parser = cli_base.make_parser(
        prog="python -m cortex.core.working_board",
        description="CLI-управление L1-бордой Cortex (ADR-031, #44)",
    )
    parser.add_argument("--file", type=Path, default=DEFAULT_BOARD_FILE, help="Путь к JSON-файлу борды")
    parser.add_argument("--max-chars", type=int, default=DEFAULT_BOARD_MAX_CHARS, help="Лимит символов борды")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_put = sub.add_parser("put", help="Добавить или обновить слот (контент из --content, --from или stdin)")
    p_put.add_argument("id")
    p_put.add_argument("--content", default=None)
    p_put.add_argument(
        "--from",
        dest="from_spec",
        default=None,
        help="Выборка сегментов контекста вида 'b1-4,stdin,b12-14,t8,a2'",
    )
    p_put.add_argument(
        "--snapshot",
        type=Path,
        default=None,
        help="Путь к JSON-сниму сегментов текущего хода (для --from)",
    )
    p_put.add_argument("--pin", action="store_true", default=None)
    p_put.add_argument("--unpin", action="store_true")
    p_put.add_argument("--pos", default=None, help="top | bottom | индекс")

    p_pin = sub.add_parser("pin", help="Заморозить или разморозить слот")
    p_pin.add_argument("id")
    p_pin.add_argument("--unpin", action="store_true")
    p_pin.add_argument("--pos", default=None)

    p_move = sub.add_parser("move", help="Переставить слот")
    p_move.add_argument("id")
    p_move.add_argument("pos", help="top | bottom | индекс")

    p_pack = sub.add_parser("pack", help="Упаковать несколько слотов в один")
    p_pack.add_argument("new_id")
    p_pack.add_argument("--ids", required=True, help="Слоты через запятую")
    p_pack.add_argument("--summary", default=None)
    p_pack.add_argument("--pin", action="store_true")
    p_pack.add_argument("--pos", default=None)

    p_drop = sub.add_parser("drop", help="Удалить слот")
    p_drop.add_argument("id")

    p_purge = sub.add_parser("purge", help="Вычистить слоты с указанным текстом/бредом")
    p_purge.add_argument("needle", help="Подстрока для поиска в id или тексте слота")
    p_purge.add_argument("--force-pinned", action="store_true", help="Вычищать также закреплённые слоты")

    sub.add_parser("clear-blobs", help="Сбросить все незакреплённые слоты доски")

    sub.add_parser("show", help="Показать оглавление слотов и бюджет")
    sub.add_parser("render", help="Вывести собранный текст борды")

    def _handle(args: argparse.Namespace, ctx: cli_base.CliContext) -> int:
        board = WorkingBoard.load(args.file, max_chars=args.max_chars)
        try:
            if args.cmd == "put":
                if args.from_spec:
                    from memory.segments import SegmentIndex

                    snap_path = args.snapshot or args.file.with_name("context-snapshot.json")
                    needs_stdin = "stdin" in args.from_spec
                    stdin_text = cli_base.read_text_arg(args.content) if (needs_stdin or args.content is not None) else ""
                    try:
                        text = SegmentIndex.load_snapshot(snap_path).resolve_spec(args.from_spec, stdin_text)
                    except (ValueError, KeyError, FileNotFoundError) as e:
                        raise cli_base.CliError(str(e), code=cli_base.EXIT_USAGE) from e
                else:
                    text = cli_base.read_text_arg(args.content)
                pinned = False if args.unpin else args.pin
                slot = board.put(args.id, text, pinned=pinned, position=args.pos)
                board.save()
                cli_base.emit_output(ctx, compact=board.toc(), data={"slot": slot.to_dict(), "toc": board.toc()})
            elif args.cmd == "pin":
                slot = board.pin(args.id, pinned=not args.unpin, position=args.pos)
                board.save()
                cli_base.emit_output(ctx, compact=board.toc(), data={"slot": slot.to_dict(), "toc": board.toc()})
            elif args.cmd == "move":
                slot = board.move(args.id, args.pos)
                board.save()
                cli_base.emit_output(ctx, compact=board.toc(), data={"slot": slot.to_dict(), "toc": board.toc()})
            elif args.cmd == "pack":
                summary = cli_base.read_text_arg(args.summary)
                ids = [s.strip() for s in args.ids.split(",") if s.strip()]
                slot = board.pack(ids, args.new_id, summary, pinned=args.pin, position=args.pos)
                board.save()
                cli_base.emit_output(ctx, compact=board.toc(), data={"slot": slot.to_dict(), "toc": board.toc()})
            elif args.cmd == "drop":
                ok = board.drop(args.id)
                board.save()
                cli_base.emit_output(
                    ctx,
                    compact=f"dropped={ok} | {board.toc()}",
                    data={"dropped": ok, "toc": board.toc()},
                )
            elif args.cmd == "purge":
                removed = board.purge_matching(args.needle, include_pinned=args.force_pinned)
                board.save()
                cli_base.emit_output(
                    ctx,
                    compact=f"purged={len(removed)} ({','.join(removed)}) | {board.toc()}",
                    data={"purged": removed, "toc": board.toc()},
                )
            elif args.cmd == "clear-blobs":
                count = board.clear_blobs()
                board.save()
                cli_base.emit_output(
                    ctx,
                    compact=f"cleared_blobs={count} | {board.toc()}",
                    data={"cleared_blobs": count, "toc": board.toc()},
                )
            elif args.cmd == "show":
                cli_base.emit_output(
                    ctx,
                    compact=board.toc(),
                    data={"toc": board.toc(), "total_chars": board.total_chars, "max_chars": board.max_chars},
                )
            elif args.cmd == "render":
                rendered = board.render()
                cli_base.emit_output(
                    ctx,
                    compact=rendered,
                    data={"rendered": rendered, "total_chars": board.total_chars, "max_chars": board.max_chars},
                )
            return cli_base.EXIT_OK
        except BoardError as e:
            raise cli_base.CliError(str(e), code=cli_base.EXIT_USAGE) from e

    return cli_base.run_cli(parser, argv, _handle)


if __name__ == "__main__":
    sys.exit(cli_main())
