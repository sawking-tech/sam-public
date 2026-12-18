"""Проверка ключей метаданных в JSON-конфигах репозитория (ADR-028).

CI зовёт скрипт на каждый PR. Проверяет все JSON-конфиги:
- любой ключ с ведущим `_` имеет форму `_<kind>` или `_<kind>_<Name>`, где kind из (`comment`, `note`);
- значение ключа метаданных — непустая строка;
- `_comment_<Name>` ссылается на существующее поле `<Name>` в том же объекте;
- в конфигах (кроме `version.json`) поле с пустой строкой `""` имеет пояснение `_comment_<Field>`.

Запуск:
  python scripts/check_json_metadata.py [--root .]
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

ALLOWED_KINDS = frozenset({"comment", "note"})
CONFIG_GLOBS = ("config/*.json", "config/supervisor.d/*.json", "gateway/*.json", "mcp/configs/*.json")
EXTRA_FILES = ("version.json",)
SKIP_EMPTY_CHECK_FILES = frozenset({"version.json"})


def _parse_meta_key(key: str) -> tuple[str | None, str | None]:
    """Разбирает `_<kind>` или `_<kind>_<Name>`. При ошибке возвращает `(None, None)`."""
    if not key.startswith("_") or len(key) < 2:
        return None, None
    rest = key[1:]
    if "_" not in rest:
        return (rest, None) if rest in ALLOWED_KINDS else (None, None)
    kind, name = rest.split("_", 1)
    if kind not in ALLOWED_KINDS or not name or any(ch.isspace() for ch in name):
        return None, None
    return kind, name


def check_object(data: Any, *, rel_path: str, require_empty_comment: bool, pointer: str = "$") -> list[str]:
    """Рекурсивно проверяет JSON-структуру и возвращает список нарушений."""
    errors: list[str] = []
    if isinstance(data, list):
        for idx, item in enumerate(data):
            errors.extend(check_object(item, rel_path=rel_path, require_empty_comment=require_empty_comment,
                                       pointer=f"{pointer}[{idx}]"))
        return errors
    if not isinstance(data, dict):
        return errors

    data_keys = {k for k in data if not k.startswith("_")}
    for key, val in data.items():
        if key.startswith("_"):
            kind, name = _parse_meta_key(key)
            if kind is None:
                errors.append(f"{rel_path}:{pointer}.{key}: недопустимый ключ метаданных "
                              f"(ожидается _comment, _comment_<Field>, _note или _note_<Topic>)")
                continue
            if not isinstance(val, str) or not val.strip():
                errors.append(f"{rel_path}:{pointer}.{key}: значение ключа метаданных должно быть непустой строкой")
            if kind == "comment" and name is not None and name not in data_keys:
                errors.append(f"{rel_path}:{pointer}.{key}: поле '{name}' отсутствует в объекте")
            continue

        if require_empty_comment and val == "" and f"_comment_{key}" not in data:
            errors.append(f"{rel_path}:{pointer}.{key}: пустое поле без пояснения '_comment_{key}'")
        errors.extend(check_object(val, rel_path=rel_path, require_empty_comment=require_empty_comment,
                                   pointer=f"{pointer}.{key}"))
    return errors


def iter_json_files(root: Path) -> list[Path]:
    """Собирает проверяемые JSON-файлы репозитория в детерминированном порядке."""
    found: list[Path] = []
    seen: set[Path] = set()
    for pattern in CONFIG_GLOBS:
        for path in sorted(root.glob(pattern)):
            if path.is_file() and path not in seen:
                seen.add(path)
                found.append(path)
    for rel in EXTRA_FILES:
        path = root / rel
        if path.is_file() and path not in seen:
            seen.add(path)
            found.append(path)
    return found


def check(root: Path) -> list[str]:
    """Проверяет все отслеживаемые JSON-конфиги под root."""
    errors: list[str] = []
    for path in iter_json_files(root):
        rel = path.relative_to(root).as_posix()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            errors.append(f"{rel}: не удалось разобрать JSON ({exc})")
            continue
        require_empty = rel not in SKIP_EMPTY_CHECK_FILES
        errors.extend(check_object(data, rel_path=rel, require_empty_comment=require_empty))
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Проверка ключей метаданных в JSON-конфигах (ADR-028)")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    args = parser.parse_args(argv)
    errors = check(args.root.resolve())
    for line in errors:
        print(line)
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
