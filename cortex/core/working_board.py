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

DEFAULT_BOARD_MAX_CHARS = env_int("SAM_WORKING_BOARD_MAX_CHARS", 64_000)
DEFAULT_MAX_PINNED_SLOTS = env_int("SAM_WORKING_BOARD_MAX_PINNED_SLOTS", 8)
DEFAULT_PINNED_RATIO = 0.5  # по умолчанию pinned (верх) не занимают больше 50% бюджета борды
DEFAULT_MAX_PIN_BOTTOM_SLOTS = env_int("SAM_WORKING_BOARD_MAX_PIN_BOTTOM_SLOTS", 4)
DEFAULT_PIN_BOTTOM_RATIO = 0.35  # горячий фокус внизу (pin_down) не более 35% бюджета борды
DEFAULT_BOARD_FILE = bus_health.BUS_DIR / "cortex-board.json"
BOARD_SCHEMA_VERSION = 1

PIN_NONE = ""
PIN_TOP = "top"
PIN_BOTTOM = "bottom"
VALID_PIN_ZONES = (PIN_NONE, PIN_TOP, PIN_BOTTOM)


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
    pin_zone: str = PIN_NONE
    ttl_turns: int | None = None
    revision: int = 1
    updated_by: str = ""

    def __post_init__(self) -> None:
        zone = str(self.pin_zone or PIN_NONE).strip().lower()
        if zone not in VALID_PIN_ZONES:
            raise BoardError(f"недопустимая зона закрепления: {self.pin_zone!r}")
        if zone == PIN_NONE and self.pinned:
            zone = PIN_TOP
        elif zone in (PIN_TOP, PIN_BOTTOM):
            self.pinned = True
        self.pin_zone = zone
        self.revision = max(1, int(self.revision or 1))
        self.updated_by = str(self.updated_by or "").strip()
        if self.ttl_turns is not None:
            ttl = int(self.ttl_turns)
            if ttl < 1:
                raise BoardError(f"ttl_turns должен быть >= 1, получено {self.ttl_turns!r}")
            if self.pin_zone != PIN_BOTTOM:
                raise BoardError("ttl_turns поддерживается только для PIN_BOTTOM (pin_zone='bottom')")
            self.ttl_turns = ttl

    def to_dict(self) -> dict[str, Any]:
        doc: dict[str, Any] = {
            "id": self.id,
            "content": self.content,
            "pinned": self.pinned,
            "pin_zone": self.pin_zone,
            "updated_at": self.updated_at,
            "revision": self.revision,
        }
        if self.updated_by:
            doc["updated_by"] = self.updated_by
        if self.ttl_turns is not None:
            doc["ttl_turns"] = self.ttl_turns
        return doc

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BoardSlot:
        ttl_raw = data.get("ttl_turns")
        return cls(
            id=str(data.get("id") or ""),
            content=str(data.get("content") or ""),
            pinned=bool(data.get("pinned", False)),
            updated_at=float(data.get("updated_at") or 0.0),
            pin_zone=str(data.get("pin_zone") or PIN_NONE),
            ttl_turns=int(ttl_raw) if ttl_raw is not None else None,
            revision=max(1, int(data.get("revision") or 1)),
            updated_by=str(data.get("updated_by") or ""),
        )


def _normalize_slot_id(slot_id: str) -> str:
    clean = (slot_id or "").strip()
    if not clean or len(clean) > 64 or any(ch.isspace() for ch in clean):
        raise BoardError(f"недопустимый id слота: {slot_id!r}")
    return clean


def _normalize_pin_zone(
    *,
    pinned: bool | None,
    pin_zone: str | None,
    prev: BoardSlot | None = None,
) -> tuple[bool, str]:
    """Разрешает (pinned, pin_zone) с сохранением совместимости: pinned=True без зоны остаётся PIN_TOP."""
    if pin_zone is not None:
        zone = str(pin_zone).strip().lower()
        if zone not in VALID_PIN_ZONES:
            raise BoardError(f"недопустимая зона закрепления: {pin_zone!r}")
        if zone == PIN_NONE:
            if pinned is True:
                raise BoardError("несовместимые pinned=True и pin_zone=''")
            return False, PIN_NONE
        if pinned is False:
            raise BoardError(f"несовместимые pinned=False и pin_zone={zone!r}")
        return True, zone
    if pinned is None:
        return (prev.pinned, prev.pin_zone) if prev is not None else (False, PIN_NONE)
    if pinned:
        return True, PIN_TOP
    return False, PIN_NONE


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
        max_pinned_bottom_chars: int | None = None,
        max_pinned_bottom_slots: int = DEFAULT_MAX_PIN_BOTTOM_SLOTS,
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
        self.max_pinned_bottom_chars = (
            max(128, min(int(max_pinned_bottom_chars), self.max_chars))
            if max_pinned_bottom_chars is not None
            else max(128, int(self.max_chars * DEFAULT_PIN_BOTTOM_RATIO))
        )
        self.max_pinned_bottom_slots = max(1, int(max_pinned_bottom_slots))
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

    def _check_zone_quota(self, candidate: list[BoardSlot], zone: str, max_slots: int, max_chars: int, label: str) -> None:
        zone_slots = [s for s in candidate if s.pin_zone == zone]
        zone_chars = sum(len(s.content) for s in zone_slots)
        if len(zone_slots) > max_slots or zone_chars > max_chars:
            heaviest = sorted(zone_slots, key=lambda s: len(s.content), reverse=True)[:3]
            hint = ", ".join(f"{s.id}({len(s.content)})" for s in heaviest)
            raise BoardBudgetError(
                f"превышена квота {label} ({len(zone_slots)}/{max_slots} слотов, "
                f"{zone_chars}/{max_chars} симв.); самые тяжёлые: {hint}"
            )

    def _head_of_blobs_index(self, work: list[BoardSlot]) -> int:
        """Индекс головы очереди незакреплённых слотов (первый кандидат на FIFO-вытеснение)."""
        first_blob = next((i for i, s in enumerate(work) if not s.pinned), None)
        if first_blob is not None:
            return first_blob
        first_bottom = next((i for i, s in enumerate(work) if s.pin_zone == PIN_BOTTOM), None)
        return first_bottom if first_bottom is not None else len(work)

    def _enforce_budget(self, candidate: list[BoardSlot]) -> list[BoardSlot]:
        """Проверить квоты `PIN_TOP`/`PIN_BOTTOM` и вытеснить старые `pinned=False` слоты FIFO до `max_chars`."""
        self._check_zone_quota(candidate, PIN_TOP, self.max_pinned_slots, self.max_pinned_chars, "PIN_TOP")
        self._check_zone_quota(
            candidate, PIN_BOTTOM, self.max_pinned_bottom_slots, self.max_pinned_bottom_chars, "PIN_BOTTOM"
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
        pin_zone: str | None = None,
        ttl_turns: int | None = None,
        position: str | int | None = None,
        now: float | None = None,
        updated_by: str | None = None,
    ) -> BoardSlot:
        """Положить или обновить слот в нужной позиции; при нехватке бюджета вытеснить старые unpinned."""
        clean_id = _normalize_slot_id(slot_id)
        safe_content = log_tail.scrub_log_text(content or "")
        ts = time.time() if now is None else now

        work = list(self.slots)
        existing_idx = next((i for i, s in enumerate(work) if s.id == clean_id), None)
        prev = work.pop(existing_idx) if existing_idx is not None else None
        eff_pinned, eff_zone = _normalize_pin_zone(pinned=pinned, pin_zone=pin_zone, prev=prev)
        if ttl_turns is not None and eff_zone != PIN_BOTTOM:
            raise BoardError("ttl_turns поддерживается только для PIN_BOTTOM (pin_zone='bottom')")
        eff_ttl = None if eff_zone != PIN_BOTTOM else (prev.ttl_turns if (ttl_turns is None and prev is not None and prev.pin_zone == PIN_BOTTOM) else ttl_turns)
        if prev is None:
            eff_rev = 1
            eff_ts = ts
            eff_by = (updated_by or "").strip()
        elif safe_content != prev.content:
            eff_rev = max(1, prev.revision) + 1
            eff_ts = ts
            eff_by = (updated_by if updated_by is not None else prev.updated_by).strip()
        else:
            eff_rev = prev.revision
            eff_ts = prev.updated_at if prev.updated_at > 0 else ts
            eff_by = updated_by.strip() if updated_by is not None else prev.updated_by
        slot = BoardSlot(
            id=clean_id,
            content=safe_content,
            pinned=eff_pinned,
            updated_at=eff_ts,
            pin_zone=eff_zone,
            ttl_turns=eff_ttl,
            revision=eff_rev,
            updated_by=eff_by,
        )
        idx = existing_idx if (prev is not None and position is None) else _resolve_index(position, len(work))
        work.insert(idx, slot)
        self.slots = self._enforce_budget(work)
        return slot

    def pin(
        self,
        slot_id: str,
        pinned: bool = True,
        *,
        pin_zone: str | None = None,
        ttl_turns: int | None = None,
        position: str | int | None = None,
    ) -> BoardSlot:
        """Заморозить или разморозить слот (опционально в `pin_zone='top'|'bottom'` и переставив в `position`)."""
        clean_id = _normalize_slot_id(slot_id)
        work = list(self.slots)
        idx = next((i for i, s in enumerate(work) if s.id == clean_id), None)
        if idx is None:
            raise BoardError(f"слот {clean_id!r} не найден")
        slot = work.pop(idx)
        eff_pinned, eff_zone = _normalize_pin_zone(pinned=bool(pinned), pin_zone=pin_zone, prev=slot)
        if ttl_turns is not None and eff_zone != PIN_BOTTOM:
            raise BoardError("ttl_turns поддерживается только для PIN_BOTTOM (pin_zone='bottom')")
        eff_ttl = None if eff_zone != PIN_BOTTOM else (ttl_turns if ttl_turns is not None else slot.ttl_turns)
        updated = BoardSlot(
            id=slot.id,
            content=slot.content,
            pinned=eff_pinned,
            updated_at=slot.updated_at,
            pin_zone=eff_zone,
            ttl_turns=eff_ttl,
            revision=slot.revision,
            updated_by=slot.updated_by,
        )
        if position is None:
            target_idx = self._head_of_blobs_index(work) if not eff_pinned else idx
        else:
            target_idx = _resolve_index(position, len(work))
        work.insert(target_idx, updated)
        self.slots = self._enforce_budget(work)
        return updated

    def pin_top(
        self,
        slot_id: str,
        content: str | None = None,
        *,
        position: str | int = "top",
        now: float | None = None,
        updated_by: str | None = None,
    ) -> BoardSlot:
        """Закрепить слот наверху (`PIN_TOP`, часть кэшируемого system-префикса)."""
        if content is not None:
            return self.put(
                slot_id, content, pinned=True, pin_zone=PIN_TOP, position=position, now=now, updated_by=updated_by,
            )
        return self.pin(slot_id, True, pin_zone=PIN_TOP, position=position)

    def pin_bottom(
        self,
        slot_id: str,
        content: str | None = None,
        *,
        ttl_turns: int | None = None,
        now: float | None = None,
        updated_by: str | None = None,
    ) -> BoardSlot:
        """Закрепить слот в горячем фокусе внизу (`PIN_BOTTOM`), не трогая верхний KV-кэш."""
        if content is not None:
            return self.put(
                slot_id,
                content,
                pinned=True,
                pin_zone=PIN_BOTTOM,
                ttl_turns=ttl_turns,
                position="bottom",
                now=now,
                updated_by=updated_by,
            )
        return self.pin(slot_id, True, pin_zone=PIN_BOTTOM, ttl_turns=ttl_turns, position="bottom")

    pin_down = pin_bottom

    def unpin(self, slot_id: str) -> BoardSlot:
        """Снять пин (`PIN_TOP`/`PIN_BOTTOM` -> `PIN_NONE`) и перенести слот в голову очереди `blobs`."""
        return self.pin(slot_id, False, pin_zone=PIN_NONE)

    def tick_turn(self) -> list[str]:
        """Уменьшить TTL для `PIN_BOTTOM`-слотов на 1 ход и перенести истёкшие в голову очереди `blobs`."""
        expired: list[str] = []
        expired_slots: list[BoardSlot] = []
        kept: list[BoardSlot] = []
        for s in self.slots:
            if s.pin_zone == PIN_BOTTOM and s.ttl_turns is not None:
                next_ttl = s.ttl_turns - 1
                if next_ttl <= 0:
                    expired.append(s.id)
                    expired_slots.append(
                        BoardSlot(
                            id=s.id,
                            content=s.content,
                            pinned=False,
                            updated_at=s.updated_at,
                            pin_zone=PIN_NONE,
                            revision=s.revision,
                            updated_by=s.updated_by,
                        )
                    )
                else:
                    kept.append(
                        BoardSlot(
                            id=s.id,
                            content=s.content,
                            pinned=True,
                            updated_at=s.updated_at,
                            pin_zone=PIN_BOTTOM,
                            ttl_turns=next_ttl,
                            revision=s.revision,
                            updated_by=s.updated_by,
                        )
                    )
            else:
                kept.append(s)
        if expired_slots:
            head_idx = self._head_of_blobs_index(kept)
            for offset, slot in enumerate(expired_slots):
                kept.insert(head_idx + offset, slot)
        self.slots = kept
        return expired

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
        updated_by: str | None = None,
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
            revision=1,
            updated_by=(updated_by or "").strip(),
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
        """Оперативно очистить все незакреплённые слоты доски, сохранив проверенные `PIN_TOP` и `PIN_BOTTOM`."""
        before = len(self.slots)
        self.slots = [s for s in self.slots if s.pinned]
        return before - len(self.slots)

    def clear_except_pin_top(self) -> int:
        """Очистить `blobs` и `PIN_BOTTOM`, оставив только долгосрочные якоря `PIN_TOP` (`/clear soft`)."""
        before = len(self.slots)
        self.slots = [s for s in self.slots if s.pin_zone == PIN_TOP]
        return before - len(self.slots)

    def clear_all(self) -> int:
        """Полностью очистить все слоты доски (`/clear all`)."""
        before = len(self.slots)
        self.slots = []
        return before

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
        return sum(len(s.content) for s in self.slots if s.pin_zone == PIN_TOP)

    @property
    def pinned_count(self) -> int:
        return sum(1 for s in self.slots if s.pin_zone == PIN_TOP)

    @property
    def pinned_bottom_chars(self) -> int:
        return sum(len(s.content) for s in self.slots if s.pin_zone == PIN_BOTTOM)

    @property
    def pinned_bottom_count(self) -> int:
        return sum(1 for s in self.slots if s.pin_zone == PIN_BOTTOM)

    def oldest_evictable_id(self) -> str | None:
        """ID самого старого незакреплённого слота, который первым вылетит по FIFO."""
        for s in self.slots:
            if not s.pinned:
                return s.id
        return None

    def evict_next_id(self) -> str | None:
        """Канонический алиас: следующий кандидат FIFO-вытеснения из очереди `blobs`."""
        return self.oldest_evictable_id()

    def pressure_summary(self) -> str:
        """Компактная строка давления на рабочую доску и квоты закрепления."""
        pct = int(round((self.total_chars / self.max_chars) * 100)) if self.max_chars else 0
        victim = self.evict_next_id()
        victim_part = f", под вытеснением: {victim}" if victim else ""
        return (
            f"доска {self.total_chars}/{self.max_chars} ({pct}%{victim_part}), "
            f"PIN_TOP {self.pinned_chars}/{self.max_pinned_chars} ({self.pinned_count}/{self.max_pinned_slots}), "
            f"PIN_BOTTOM {self.pinned_bottom_chars}/{self.max_pinned_bottom_chars} "
            f"({self.pinned_bottom_count}/{self.max_pinned_bottom_slots})"
        )

    @staticmethod
    def _slot_prefix(slot: BoardSlot) -> str:
        if slot.pin_zone == PIN_TOP:
            return "PIN_TOP:"
        if slot.pin_zone == PIN_BOTTOM:
            return "PIN_BOTTOM:"
        return ""

    def toc(self) -> str:
        """Компактное оглавление слотов и остаток бюджета для модели."""
        items = []
        for i, s in enumerate(self.slots):
            ttl = f",ttl={s.ttl_turns}" if s.ttl_turns is not None else ""
            items.append(f"{i}:{self._slot_prefix(s)}{s.id}({len(s.content)}{ttl})")
        body = ", ".join(items) if items else "пусто"
        return f"L1 WorkingBoard ({self.total_chars}/{self.max_chars} chars): [{body}]"

    @staticmethod
    def _format_pin_meta(slot: BoardSlot) -> str:
        """Статический маркер ревизии и UTC-времени (не сбрасывает KV-кэш без правки)."""
        parts: list[str] = []
        if slot.updated_at and slot.updated_at > 0:
            parts.append("@" + time.strftime("%H:%MZ", time.gmtime(slot.updated_at)))
        if slot.revision > 1:
            parts.append(f"v{slot.revision}")
            if slot.updated_by:
                parts.append(f"edited:{slot.updated_by}")
        return " ".join(parts)

    def render_pinned(self) -> str:
        """Рендер только закреплённых наверху слотов (блок [2] PIN_TOP, для кэшируемого system-префикса без toc)."""
        pinned = [s for s in self.slots if s.pin_zone == PIN_TOP]
        if not pinned:
            return ""
        parts = []
        for s in pinned:
            meta = self._format_pin_meta(s)
            hdr = f"{s.id} {meta}" if meta else s.id
            parts.append(f"### [PIN_TOP:{hdr}]\n{s.content}")
        return "\n\n".join(parts)

    def render_pinned_bottom(self) -> str:
        """Рендер слотов горячего фокуса внизу (блок [6b] PIN_BOTTOM, перед хвостом хода, без сдвига верхнего KV-кэша)."""
        bottom = [s for s in self.slots if s.pin_zone == PIN_BOTTOM]
        if not bottom:
            return ""
        parts = []
        for s in bottom:
            meta = self._format_pin_meta(s)
            ttl_tag = f"(ttl={s.ttl_turns})" if s.ttl_turns is not None else ""
            tail = " ".join(p for p in (s.id, meta, ttl_tag) if p)
            parts.append(f"### [PIN_BOTTOM:{tail}]\n{s.content}")
        return "\n\n".join(parts)

    def render_blobs(self) -> str:
        """Рендер только незакреплённых слотов + оглавление (блок [5], без дублирования PIN_TOP/PIN_BOTTOM)."""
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
            f"### [L1:{self._slot_prefix(s)}{s.id}]\n{s.content}"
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
    p_put.add_argument("--pin", "--pin-top", dest="pin", action="store_true", default=None)
    p_put.add_argument("--pin-bottom", "--pin-down", dest="pin_bottom", action="store_true", help="Закрепить внизу перед ходом (PIN_BOTTOM)")
    p_put.add_argument("--unpin", action="store_true")
    p_put.add_argument("--ttl", type=int, default=None, help="Число ходов до авто-разморозки PIN_BOTTOM")
    p_put.add_argument("--pos", default=None, help="top | bottom | индекс")

    p_pin = sub.add_parser("pin", help="Заморозить или разморозить слот")
    p_pin.add_argument("id")
    p_pin.add_argument("--unpin", action="store_true")
    p_pin.add_argument("--top", action="store_true", help="Закрепить наверху (PIN_TOP)")
    p_pin.add_argument("--bottom", "--down", dest="down", action="store_true", help="Перевести слот в горячий низ (PIN_BOTTOM)")
    p_pin.add_argument("--ttl", type=int, default=None, help="Число ходов до авто-разморозки PIN_BOTTOM")
    p_pin.add_argument("--pos", default=None)

    p_pin_top = sub.add_parser("pin-top", help="Закрепить слот наверху (PIN_TOP)")
    p_pin_top.add_argument("id")
    p_pin_top.add_argument("--content", default=None)
    p_pin_top.add_argument("--from", dest="from_spec", default=None)
    p_pin_top.add_argument("--snapshot", type=Path, default=None)
    p_pin_top.add_argument("--pos", default="top")

    p_pin_down = sub.add_parser("pin-bottom", aliases=["pin-down"], help="Закрепить слот в горячем фокусе внизу (PIN_BOTTOM)")
    p_pin_down.add_argument("id")
    p_pin_down.add_argument("--content", default=None)
    p_pin_down.add_argument("--from", dest="from_spec", default=None)
    p_pin_down.add_argument("--snapshot", type=Path, default=None)
    p_pin_down.add_argument("--ttl", type=int, default=None, help="Число ходов до авто-разморозки")

    p_unpin = sub.add_parser("unpin", help="Снять пин и перенести слот в голову очереди blobs")
    p_unpin.add_argument("id")

    sub.add_parser("tick", help="Уменьшить TTL PIN_BOTTOM на 1 ход и перенести истёкшие в голову blobs")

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

    def _resolve_input_text(args: argparse.Namespace) -> str:
        if args.from_spec:
            from memory.segments import SegmentIndex

            snap_path = args.snapshot or args.file.with_name("context-snapshot.json")
            needs_stdin = "stdin" in args.from_spec
            stdin_text = cli_base.read_text_arg(args.content) if (needs_stdin or args.content is not None) else ""
            try:
                return SegmentIndex.load_snapshot(snap_path).resolve_spec(args.from_spec, stdin_text)
            except (ValueError, KeyError, FileNotFoundError) as e:
                raise cli_base.CliError(str(e), code=cli_base.EXIT_USAGE) from e
        return cli_base.read_text_arg(args.content)

    def _handle(args: argparse.Namespace, ctx: cli_base.CliContext) -> int:
        board = WorkingBoard.load(args.file, max_chars=args.max_chars)
        try:
            if args.cmd == "put":
                flags_set = sum(bool(x) for x in (args.pin, args.pin_bottom, args.unpin))
                if flags_set > 1:
                    raise BoardError("флаги --pin/--pin-top, --pin-bottom/--pin-down и --unpin взаимно исключают друг друга")
                text = _resolve_input_text(args)
                if args.pin_bottom:
                    slot = board.put(
                        args.id, text, pinned=True, pin_zone=PIN_BOTTOM,
                        ttl_turns=args.ttl, position=args.pos or "bottom",
                    )
                else:
                    pinned = False if args.unpin else args.pin
                    slot = board.put(args.id, text, pinned=pinned, ttl_turns=args.ttl, position=args.pos)
                board.save()
                cli_base.emit_output(ctx, compact=board.toc(), data={"slot": slot.to_dict(), "toc": board.toc()})
            elif args.cmd == "pin":
                if args.unpin and (args.down or args.top or args.ttl is not None):
                    raise BoardError("флаг --unpin нельзя совмещать с --top, --bottom/--down или --ttl")
                if args.top and args.down:
                    raise BoardError("флаги --top и --bottom/--down взаимно исключают друг друга")
                zone = PIN_BOTTOM if args.down else (PIN_NONE if args.unpin else (PIN_TOP if args.top else None))
                slot = board.pin(
                    args.id,
                    pinned=not args.unpin,
                    pin_zone=zone,
                    ttl_turns=args.ttl,
                    position=args.pos or ("bottom" if args.down else ("top" if args.top else None)),
                )
                board.save()
                cli_base.emit_output(ctx, compact=board.toc(), data={"slot": slot.to_dict(), "toc": board.toc()})
            elif args.cmd in ("pin-top", "pin-bottom", "pin-down"):
                new_content: str | None = None
                if args.from_spec or args.content is not None:
                    new_content = _resolve_input_text(args)
                elif not sys.stdin.isatty():
                    piped = sys.stdin.read()
                    if piped:
                        new_content = piped
                if args.cmd == "pin-top":
                    slot = board.pin_top(args.id, new_content, position=args.pos or "top")
                else:
                    slot = board.pin_bottom(args.id, new_content, ttl_turns=args.ttl)
                board.save()
                cli_base.emit_output(ctx, compact=board.toc(), data={"slot": slot.to_dict(), "toc": board.toc()})
            elif args.cmd == "unpin":
                slot = board.unpin(args.id)
                board.save()
                cli_base.emit_output(ctx, compact=board.toc(), data={"slot": slot.to_dict(), "toc": board.toc()})
            elif args.cmd == "tick":
                expired = board.tick_turn()
                board.save()
                cli_base.emit_output(
                    ctx,
                    compact=f"expired={','.join(expired) or 'none'} | {board.toc()}",
                    data={"expired": expired, "toc": board.toc()},
                )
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
