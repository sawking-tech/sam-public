"""Изолированное хранилище браузерного приложения: JSON (`state.json`) и файлы/бинари (`files/<path>`).

Файлы лежат в `SAM_APPS_DIR/<id>/data/`:
- `data/state.json` — JSON-состояние (`sam-state.json`, до 1 МБ, без `NaN`/`Infinity`);
- `data/files/<path>` — универсальные файлы и бинари (`sam-data/<path>`, до 10 МБ на файл);
- общий потолок `data/` — 50 МБ на приложение.

Вся запись и удаление идут под `apps.app_lock(m.id)` с проверкой наличия `app.json` (защита от
гонки с `apps.delete`), временные файлы пишутся в `data/.tmp/` с уникальным именем и заменяются
атомарно через `os.replace`.
"""
from __future__ import annotations

import json
import os
import re
import urllib.parse
import uuid
from pathlib import Path
from typing import Any

from . import apps

STATE_FILE = "state.json"
FILES_DIR = "files"
TMP_DIR = ".tmp"
PAGE_PATH = "sam-state.json"
DATA_PREFIX = "sam-data/"
DATA_INDEX = "sam-data"
MAX_BYTES = 1_048_576                 # 1 МБ для state.json
MAX_FILE_BYTES = 10 * 1024 * 1024     # 10 МБ на один файл в sam-data/
MAX_APP_BYTES = 50 * 1024 * 1024      # 50 МБ на всю папку data/ приложения
MAX_SEGMENT_LEN = 200

# Allowlist безопасных inline-типов для GET sam-data/*; всё остальное уходит как attachment
SAFE_INLINE_DATA_MIMES = frozenset({
    "image/png",
    "image/jpeg",
    "image/webp",
    "image/gif",
    "text/plain",
    "application/json",
})
SAFE_INLINE_PREFIXES = ("audio/", "video/")

_BAD_CHARS_RE = re.compile(r'[\x00-\x1f\x7f<>:"\\|?*]')
_WINDOWS_RESERVED = frozenset({
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
})


def _manifest_exists(root: Path, m: apps.Manifest) -> bool:
    base = apps.app_dir(root, m.id)
    return base is not None and (base / apps.MANIFEST).is_file()


def data_root(root: Path, m: apps.Manifest) -> Path | None:
    base = apps.app_dir(root, m.id)
    return (base / apps.DATA) if base is not None else None


def files_root(root: Path, m: apps.Manifest) -> Path | None:
    droot = data_root(root, m)
    return (droot / FILES_DIR) if droot is not None else None


def state_path(root: Path, m: apps.Manifest) -> Path | None:
    droot = data_root(root, m)
    return (droot / STATE_FILE) if droot is not None else None


def _valid_segment(seg: str) -> bool:
    if not seg or seg in (".", "..") or len(seg) > MAX_SEGMENT_LEN:
        return False
    if seg.endswith((" ", ".")) or _BAD_CHARS_RE.search(seg):
        return False
    stem = seg.split(".", 1)[0].lower()
    if stem in _WINDOWS_RESERVED:
        return False
    return True


def resolve_data_file(root: Path, m: apps.Manifest, rel_path: str) -> Path | None:
    """Путь к файлу внутри `data/files/`; пустой, `..`, спецсимволы, имена Windows -> None."""
    froot = files_root(root, m)
    if froot is None:
        return None
    raw = (rel_path or "").strip()
    if not raw or raw.startswith("/") or raw.endswith("/") or "\\" in raw:
        return None
    parts = raw.split("/")
    if not all(_valid_segment(p) for p in parts):
        return None
    resolved_root = froot.resolve()
    target = (resolved_root.joinpath(*parts)).resolve()
    if target == resolved_root or not target.is_relative_to(resolved_root):
        return None
    return target


def is_safe_inline_mime(media_type: str) -> bool:
    mt = (media_type or "").split(";", 1)[0].strip().lower()
    return mt in SAFE_INLINE_DATA_MIMES or mt.startswith(SAFE_INLINE_PREFIXES)


def content_disposition_attachment(filename: str) -> str:
    """RFC 5987 заголовок `Content-Disposition: attachment` без падения latin-1 на кириллице."""
    ascii_fallback = re.sub(r'[^A-Za-z0-9._-]', "_", filename or "file").strip("._") or "file"
    quoted_utf8 = urllib.parse.quote(filename or "file", safe="")
    return f"attachment; filename=\"{ascii_fallback}\"; filename*=UTF-8''{quoted_utf8}"


def _dir_bytes(droot: Path) -> int:
    if not droot.is_dir():
        return 0
    total = 0
    for p in droot.rglob("*"):
        if TMP_DIR in p.parts:
            continue
        try:
            if p.is_file() and not p.is_symlink():
                total += p.stat().st_size
        except OSError:
            continue
    return total


def list_files(root: Path, m: apps.Manifest) -> list[dict[str, Any]]:
    froot = files_root(root, m)
    if froot is None or not froot.is_dir():
        return []
    resolved_root = froot.resolve()
    out = []
    for p in sorted(resolved_root.rglob("*")):
        try:
            if not p.is_file() or p.is_symlink():
                continue
            size = p.stat().st_size
        except OSError:
            continue
        rel = p.relative_to(resolved_root).as_posix()
        out.append({"path": rel, "size": size})
    return out


def read_file(root: Path, m: apps.Manifest, rel_path: str) -> Path | None:
    target = resolve_data_file(root, m, rel_path)
    if target is None:
        return None
    try:
        return target if target.is_file() and not target.is_symlink() else None
    except OSError:
        return None


def read_file_bytes(root: Path, m: apps.Manifest, rel_path: str) -> tuple[Path | None, bytes | None]:
    """Потокобезопасное чтение файла через `apps._shared`; при пропаже возвращает (None, None)."""
    target = read_file(root, m, rel_path)
    if target is None:
        return None, None
    try:
        return target, apps._shared(target.read_bytes)
    except OSError:
        return None, None


def _atomic_write_bytes(droot: Path, target: Path, raw: bytes) -> None:
    tmp_dir = droot / TMP_DIR
    tmp_dir.mkdir(parents=True, exist_ok=True)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = tmp_dir / f"{uuid.uuid4().hex}{apps.TMP_SUFFIX}"
    tmp.write_bytes(raw)
    try:
        apps._shared(lambda: os.replace(tmp, target))
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


def write_file(root: Path, m: apps.Manifest, rel_path: str, raw: bytes) -> tuple[bool, int, str | None]:
    """Сохранить сырые байты (текст или бинарь) в `data/files/<rel_path>`. (ok, http_status, error)."""
    if len(raw) > MAX_FILE_BYTES:
        return False, 413, f"файл больше {MAX_FILE_BYTES} байт"
    target = resolve_data_file(root, m, rel_path)
    if target is None:
        return False, 400, "некорректный путь файла в sam-data/"
    droot = data_root(root, m)
    froot = files_root(root, m)
    assert droot is not None and froot is not None
    with apps.app_lock(m.id):
        if not _manifest_exists(root, m):
            return False, 404, "приложение удалено"
        # Проверка коллизий файл/папка: предок уже файл, либо сама цель уже папка
        resolved_froot = froot.resolve()
        for parent in target.parents:
            if parent == resolved_froot:
                break
            if parent.is_file():
                return False, 409, "конфликт пути: один из сегментов уже существует как файл"
        if target.is_dir():
            return False, 409, "конфликт пути: по этому пути уже существует папка"
        existing_size = target.stat().st_size if target.is_file() else 0
        if _dir_bytes(droot) - existing_size + len(raw) > MAX_APP_BYTES:
            return False, 413, f"превышена квота хранилища приложения ({MAX_APP_BYTES} байт)"
        try:
            _atomic_write_bytes(droot, target, raw)
        except OSError as e:
            return False, 409, f"не удалось записать файл: {e.strerror or type(e).__name__}"
    return True, 200, None


def delete_file(root: Path, m: apps.Manifest, rel_path: str) -> bool:
    target = resolve_data_file(root, m, rel_path)
    froot = files_root(root, m)
    if target is None or froot is None:
        return False
    resolved_froot = froot.resolve()
    with apps.app_lock(m.id):
        if not _manifest_exists(root, m) or not target.is_file():
            return False
        try:
            target.unlink()
        except OSError:
            return False
        # Подчищаем пустые родительские директории до data/files/
        parent = target.parent
        while parent != resolved_froot and parent.is_relative_to(resolved_froot):
            try:
                parent.rmdir()
            except OSError:
                break
            parent = parent.parent
        return True


def _reject_json_constant(token: str) -> None:
    raise ValueError(f"недопустимая JSON-константа: {token}")


def load(root: Path, m: apps.Manifest) -> Any:
    """Текущее состояние приложения; если файла нет или он битый — пустой объект `{}`."""
    path = state_path(root, m)
    if path is None or not path.is_file():
        return {}
    try:
        return json.loads(apps._shared(lambda: path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return {}


def save_raw(root: Path, m: apps.Manifest, raw: bytes) -> tuple[bool, int, str | None]:
    """Проверить размер, строгий JSON (без NaN/Infinity), квоту приложения и атомарно записать `state.json`."""
    if len(raw) > MAX_BYTES:
        return False, 413, f"состояние больше {MAX_BYTES} байт"
    try:
        parsed = json.loads(raw.decode("utf-8"), parse_constant=_reject_json_constant)
        encoded = json.dumps(parsed, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (UnicodeDecodeError, ValueError):
        return False, 400, "состояние должно быть валидным UTF-8 JSON без NaN/Infinity"
    if len(encoded) > MAX_BYTES:
        return False, 413, f"сериализованное состояние больше {MAX_BYTES} байт"
    path = state_path(root, m)
    droot = data_root(root, m)
    if path is None or droot is None:
        return False, 400, "некорректный id приложения"
    with apps.app_lock(m.id):
        if not _manifest_exists(root, m):
            return False, 404, "приложение удалено"
        existing_size = path.stat().st_size if path.is_file() else 0
        if _dir_bytes(droot) - existing_size + len(encoded) > MAX_APP_BYTES:
            return False, 413, f"превышена квота хранилища приложения ({MAX_APP_BYTES} байт)"
        _atomic_write_bytes(droot, path, encoded)
    return True, 200, None
