"""Зональная разметка смысловых сегментов контекста и точечный выбор диапазонов (`--from`).

Модуль решает две задачи (ADR-031, #49):
1. Разбивает длинные документы/блоки на смысловые абзацы (или чанки кода по ~35 строк) и нумерует их
   **внутри зоны** (`t` - тред, `b` - WorkingBoard Blob, `a` - система ассоциаций), чтобы изменения в `b`
   или `a` никогда не сдвигали номера в `t` и не ломали KV-кэш.
2. Разбирает компактный селектор вида `"b1-4,stdin,b12-14,t8,a2"` (или `stdin:1`, `stdin:2` через `---`)
   строго по снимку текущего контекста хода - без походов в БД и без перепечатки текста моделью.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Sequence

from common.env import env_int

ZONE_THREAD = "t"
ZONE_BOARD = "b"
ZONE_ASSOCIATIONS = "a"
VALID_ZONES = frozenset({ZONE_THREAD, ZONE_BOARD, ZONE_ASSOCIATIONS})

DEFAULT_MAX_BLOCK_LINES = env_int("SAM_BLOCK_MAX_LINES", 35)
DEFAULT_MAX_BLOCK_CHARS = env_int("SAM_BLOCK_MAX_CHARS", 1600)
STDIN_SPLIT_MARKER = "\n---\n"

_RANGE_RE = re.compile(r"^([a-z]+)(\d+)(?:-(\d+))?$")
_INDEX_RANGE_RE = re.compile(r"^(\d+)(?:\s*-\s*(\d+))?$")
_STDIN_RE = re.compile(r"^stdin(?::(\d+))?$")


def parse_index_selector(spec: str | Sequence[int | str], total: int | None = None) -> list[int] | None:
    """Разобрать 0-based селектор индексов/диапазонов ('0-2,4' или [0, '2-3']) -> sorted list[int] | None."""
    if total is not None and total <= 0:
        return None
    if isinstance(spec, str):
        tokens: list[int | str] = [t.strip() for t in spec.split(",") if t.strip()]
    elif isinstance(spec, (list, tuple)):
        tokens = list(spec)
    else:
        return None
    if not tokens:
        return None

    picked: list[int] = []
    seen: set[int] = set()
    for item in tokens:
        if isinstance(item, int) and not isinstance(item, bool):
            indices = [item]
        elif isinstance(item, str):
            m = _INDEX_RANGE_RE.match(item.strip())
            if not m:
                return None
            start = int(m.group(1))
            end = int(m.group(2)) if m.group(2) is not None else start
            if end < start:
                return None
            indices = list(range(start, end + 1))
        else:
            return None

        for idx in indices:
            if idx < 0 or (total is not None and idx >= total) or idx in seen:
                return None
            seen.add(idx)
            picked.append(idx)

    return sorted(picked) if picked else None


def split_semantic_blocks(
    text: str,
    *,
    max_lines: int = DEFAULT_MAX_BLOCK_LINES,
    max_chars: int = DEFAULT_MAX_BLOCK_CHARS,
) -> list[str]:
    """Разбить текст на смысловые блоки (абзацы или чанки кода), не дробя на каждую строку."""
    if not text or not text.strip():
        return []
    raw_paragraphs = re.split(r"\n\s*\n+", text.strip())
    blocks: list[str] = []
    for para in raw_paragraphs:
        chunk = para.strip()
        if not chunk:
            continue
        lines = chunk.splitlines()
        if len(lines) <= max_lines and len(chunk) <= max_chars:
            blocks.append(chunk)
            continue
        # Длинный сплошной блок (например код без пустых строк) режем по строкам в пределах лимитов
        buf: list[str] = []
        buf_chars = 0
        for line in lines:
            projected = buf_chars + len(line) + (1 if buf else 0)
            if buf and (len(buf) >= max_lines or projected > max_chars):
                blocks.append("\n".join(buf))
                buf = [line]
                buf_chars = len(line)
            else:
                buf.append(line)
                buf_chars = projected
        if buf:
            blocks.append("\n".join(buf))
    return blocks


@dataclass
class SegmentIndex:
    """Снимок пронумерованных по зонам сегментов одного хода модели."""

    zones: dict[str, list[str]] = field(default_factory=dict)

    def add_zone_texts(
        self,
        zone: str,
        texts: Sequence[str],
        *,
        split: bool = True,
        max_lines: int = DEFAULT_MAX_BLOCK_LINES,
        max_chars: int = DEFAULT_MAX_BLOCK_CHARS,
    ) -> list[tuple[str, str]]:
        """Пронумеровать смысловые блоки зоны `zone` (`t`/`b`/`a`) и вернуть список `(ref_id, text)`."""
        if zone not in VALID_ZONES:
            raise ValueError(f"Unknown segment zone: {zone!r} (expected one of {sorted(VALID_ZONES)})")
        bucket = self.zones.setdefault(zone, [])
        added: list[tuple[str, str]] = []
        for raw in texts:
            parts = (
                split_semantic_blocks(raw, max_lines=max_lines, max_chars=max_chars)
                if split
                else ([raw.strip()] if raw and raw.strip() else [])
            )
            for part in parts:
                bucket.append(part)
                added.append((f"{zone}{len(bucket)}", part))
        return added

    def format_zone(self, zone: str) -> str:
        """Отформатировать зону с короткими метками `[b1] ...`, готовыми для подстановки в контекст."""
        bucket = self.zones.get(zone, [])
        return "\n\n".join(f"[{zone}{i}] {text}" for i, text in enumerate(bucket, start=1))

    def get(self, zone: str, index: int) -> str:
        bucket = self.zones.get(zone)
        if not bucket or index < 1 or index > len(bucket):
            raise KeyError(f"Segment {zone}{index} not found (zone {zone!r} has {len(bucket or [])} items)")
        return bucket[index - 1]

    def resolve_spec(self, spec: str, stdin_text: str = "") -> str:
        """Собрать итоговый текст по селектору вида `'b1-4,stdin,b12-14,t8,a2'`."""
        tokens = [t.strip() for t in (spec or "").split(",") if t.strip()]
        if not tokens:
            raise ValueError("Empty --from selector")

        stdin_parts = [p.strip() for p in stdin_text.split(STDIN_SPLIT_MARKER)] if stdin_text.strip() else []
        stdin_cursor = 0
        out: list[str] = []

        for tok in tokens:
            m_stdin = _STDIN_RE.match(tok)
            if m_stdin:
                if not stdin_parts:
                    raise ValueError(f"Selector {tok!r} requires non-empty stdin")
                if m_stdin.group(1) is not None:
                    idx = int(m_stdin.group(1))
                    if idx < 1 or idx > len(stdin_parts):
                        raise ValueError(f"stdin:{idx} out of range (got {len(stdin_parts)} part(s))")
                    out.append(stdin_parts[idx - 1])
                else:
                    if stdin_cursor >= len(stdin_parts):
                        raise ValueError("Not enough stdin parts separated by '---' for selector")
                    out.append(stdin_parts[stdin_cursor])
                    stdin_cursor += 1
                continue

            m_range = _RANGE_RE.match(tok)
            if not m_range:
                raise ValueError(f"Invalid selector token: {tok!r} (expected e.g. b1-4, t8, a2, stdin)")
            zone, start_s, end_s = m_range.group(1), m_range.group(2), m_range.group(3)
            if zone not in VALID_ZONES:
                raise ValueError(f"Unknown zone in {tok!r}: expected one of {sorted(VALID_ZONES)}")
            start = int(start_s)
            end = int(end_s) if end_s is not None else start
            if start < 1 or end < start:
                raise ValueError(f"Invalid range {tok!r}: start must be >= 1 and end >= start")
            for idx in range(start, end + 1):
                out.append(self.get(zone, idx))

        return "\n\n".join(out)

    def to_dict(self) -> dict[str, list[str]]:
        return {k: list(v) for k, v in self.zones.items()}

    @classmethod
    def from_dict(cls, data: dict[str, Iterable[str]]) -> "SegmentIndex":
        zones: dict[str, list[str]] = {}
        for k, v in (data or {}).items():
            if k in VALID_ZONES and isinstance(v, list):
                zones[k] = [str(item) for item in v]
        return cls(zones=zones)

    def save_snapshot(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(self.to_dict(), ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, path)

    @classmethod
    def load_snapshot(cls, path: Path) -> "SegmentIndex":
        if not path.exists():
            raise FileNotFoundError(f"Context snapshot not found: {path}")
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError(f"Invalid context snapshot format: {path}")
        return cls.from_dict(raw)
