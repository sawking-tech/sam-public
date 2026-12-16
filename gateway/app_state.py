"""Изолированное хранилище браузерного приложения: JSON (`sam-state.json`) и любые файлы/бинари (`sam-data/<path>`).

Файлы лежат в `SAM_APPS_DIR/<id>/data/` — отдельно от кода `src/`, поэтому правки
`app_update` / `rebuild` не стирают пользовательские данные, а удаление приложения убирает
их целиком. Приложение в жёстком `CSP: sandbox allow-scripts allow-downloads` (без
`allow-same-origin` и без `localStorage`) работает со своими данными через:
- `sam-state.json`: `GET` / `POST` / `PUT` JSON-состояния (до 1 МБ);
- `sam-data/` (`GET` списка файлов) и `sam-data/<path>` (`GET` / `PUT` / `POST` / `DELETE`
  любых файлов — текст, JSON, изображения, бинари; до 10 МБ на файл, 50 МБ на приложение).
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from . import apps

STATE_FILE = "state.json"
PAGE_PATH = "sam-state.json"
DATA_PREFIX = "sam-data/"
DATA_INDEX = "sam-data"
MAX_BYTES = 1_048_576           # 1 МБ для sam-state.json
MAX_FILE_BYTES = 10 * 1024 * 1024    # 10 МБ на один файл в sam-data/
MAX_APP_BYTES = 50 * 1024 * 1024     # 50 МБ на всю папку data/ приложения


def data_root(root: Path, m: apps.Manifest) -> Path | None:
    base = apps.app_dir(root, m.id)
    return (base / apps.DATA) if base is not None else None


def state_path(root: Path, m: apps.Manifest) -> Path | None:
    droot = data_root(root, m)
    return (droot / STATE_FILE) if droot is not None else None


def resolve_data_file(root: Path, m: apps.Manifest, rel_path: str) -> Path | None:
    """Путь к файлу внутри `data/` приложения; пустой, `..` или выход за пределы `data/` -> None."""
    droot = data_root(root, m)
    if droot is None:
        return None
    clean = (rel_path or "").strip().lstrip("/")
    if not clean or clean.endswith("/"):
        return None
    resolved_root = droot.resolve()
    target = (resolved_root / clean).resolve()
    if target == resolved_root or not target.is_relative_to(resolved_root):
        return None
    return target


def _dir_bytes(droot: Path) -> int:
    if not droot.is_dir():
        return 0
    total = 0
    for p in droot.rglob("*"):
        if p.is_file():
            try:
                total += p.stat().st_size
            except OSError:
                pass
    return total


def list_files(root: Path, m: apps.Manifest) -> list[dict[str, Any]]:
    droot = data_root(root, m)
    if droot is None or not droot.is_dir():
        return []
    resolved_root = droot.resolve()
    out = []
    for p in sorted(resolved_root.rglob("*")):
        if p.is_file() and not p.name.endswith(apps.TMP_SUFFIX):
            rel = p.relative_to(resolved_root).as_posix()
            out.append({"path": rel, "size": p.stat().st_size})
    return out


def read_file(root: Path, m: apps.Manifest, rel_path: str) -> Path | None:
    target = resolve_data_file(root, m, rel_path)
    return target if target is not None and target.is_file() else None


def write_file(root: Path, m: apps.Manifest, rel_path: str, raw: bytes) -> tuple[bool, int, str | None]:
    """Сохранить сырые байты (текст или бинарь) в `data/<rel_path>`. Возвращает (ok, http_status, error)."""
    if len(raw) > MAX_FILE_BYTES:
        return False, 413, f"файл больше {MAX_FILE_BYTES} байт"
    target = resolve_data_file(root, m, rel_path)
    if target is None:
        return False, 400, "некорректный путь файла в sam-data/"
    droot = data_root(root, m)
    assert droot is not None
    existing_size = target.stat().st_size if target.is_file() else 0
    if _dir_bytes(droot) - existing_size + len(raw) > MAX_APP_BYTES:
        return False, 413, f"превышена квота хранилища приложения ({MAX_APP_BYTES} байт)"
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + apps.TMP_SUFFIX)
    tmp.write_bytes(raw)
    try:
        apps._shared(lambda: os.replace(tmp, target))
    except OSError:
        tmp.unlink(missing_ok=True)
        raise
    return True, 200, None


def delete_file(root: Path, m: apps.Manifest, rel_path: str) -> bool:
    target = resolve_data_file(root, m, rel_path)
    if target is None or not target.is_file():
        return False
    target.unlink()
    return True


def load(root: Path, m: apps.Manifest) -> Any:
    """Текущее состояние приложения; если файла нет или он битый — пустой объект `{}`."""
    path = state_path(root, m)
    if path is None or not path.is_file():
        return {}
    try:
        return json.loads(apps._shared(lambda: path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return {}


def save_raw(root: Path, m: apps.Manifest, raw: bytes) -> tuple[bool, str | None]:
    """Проверить размер и JSON и атомарно записать состояние на диск."""
    if len(raw) > MAX_BYTES:
        return False, f"состояние больше {MAX_BYTES} байт"
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return False, "состояние должно быть валидным UTF-8 JSON"
    path = state_path(root, m)
    if path is None:
        return False, "некорректный id приложения"
    path.parent.mkdir(parents=True, exist_ok=True)
    apps.write_atomic(path, json.dumps(parsed, ensure_ascii=False, separators=(",", ":")))
    return True, None
