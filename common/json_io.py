"""Чтение и запись JSON-конфигов с поддержкой ключей метаданных (ADR-028).

Ключи, начинающиеся с `_` (`_comment`, `_comment_<Field>`, `_note`, `_note_<Topic>`),
являются документацией внутри JSON и отбрасываются при загрузке. При записи порядок ключей
сохраняется (`sort_keys=False`), чтобы `_comment_<Field>` оставался рядом со своим полем.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

META_PREFIX = "_"
JSON_INDENT = 2


def strip_metadata(value: Any) -> Any:
    """Рекурсивно убирает ключи метаданных (начинающиеся с `_`) из словарей."""
    if isinstance(value, dict):
        return {k: strip_metadata(v) for k, v in value.items() if not k.startswith(META_PREFIX)}
    if isinstance(value, list):
        return [strip_metadata(item) for item in value]
    return value


def load_json_config(path: Path) -> Any:
    """Читает JSON-файл в UTF-8 и возвращает данные без ключей метаданных."""
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    return strip_metadata(raw)


def dump_json_config(path: Path, data: Any) -> None:
    """Записывает JSON в UTF-8 с сохранением порядка ключей (`sort_keys=False`)."""
    text = json.dumps(data, ensure_ascii=False, indent=JSON_INDENT, sort_keys=False) + "\n"
    Path(path).write_text(text, encoding="utf-8")
