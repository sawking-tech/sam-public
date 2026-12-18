"""Безопасное чтение хвоста логов компонентов.

Общий leaf-модуль для внешнего Надзора (`scripts/stand_watch.py`, `supervisor/`)
и ручки борда (`GET /sam/stand/logs`). Не зависит от `gateway/`.
Соответствует `docs/adr/supervisor/001-external-supervisor-and-cortex-recovery.md`.
"""
from __future__ import annotations

import os
import re
import time
from pathlib import Path

from common import privilege_key, secret_mask

REPO_ROOT = Path(__file__).resolve().parents[1]
LOGS_DIR = Path(os.getenv("SAM_LOGS_DIR", str(REPO_ROOT / "logs")))

DEFAULT_TAIL_LINES = 80
MAX_TAIL_LINES = 500
MAX_TAIL_BYTES = 32768  # 32 КБ: достаточно для среза стектрейса без перегрузки контекста LLM
LOG_ROTATE_MAX_BYTES = 20 * 1024 * 1024  # 20 МБ: порог ротации активного лога на лету
LOG_STALE_DAYS = 7  # архивные .log.1 старше недели удаляются часовой уборкой
SAFE_LOG_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")
_LINE_TS_RE = re.compile(
    r"^(?:\[?(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:\.\d+)?|\d{2}:\d{2}:\d{2})\]?\s+)"
)

# Маскировка секретов в логах перед отдачей в API или LLM (defense-in-depth).
_PEM_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.DOTALL,
)
_URI_CREDS_RE = re.compile(r"(://[^:\s/@]+:)([^@\s/]+)(@)")
_BEARER_RE = re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._\-+/=]{8,}")
_PRIV_HDR_RE = re.compile(r"(?i)(X-SAM-Privilege['\"]?\s*[:=]\s*['\"]?)([^\s'\",;]+)")
_KV_SECRET_RE = re.compile(
    r"(?i)(api[_-]?key|token|secret|password)(['\"]?\s*[:=]\s*['\"]?)([^\s'\",;}{]{6,})"
)
_PROVIDER_TOKEN_RE = re.compile(
    r"\b(?:sk-(?:ant-|proj-)?[A-Za-z0-9_\-]{16,}|AIza[0-9A-Za-z_\-]{20,}|gh[pousr]_[A-Za-z0-9_]{20,}|\d{8,10}:[A-Za-z0-9_\-]{30,})\b"
)


def sanitize_log_name(name: str) -> str:
    """Проверить имя лога без path traversal и вернуть нормализованное имя без суффикса `.log`."""
    raw = (name or "").strip()
    if raw.endswith(".log"):
        raw = raw[:-4]
    if not raw or ".." in raw or "/" in raw or "\\" in raw or not SAFE_LOG_NAME_RE.match(raw):
        raise ValueError(f"недопустимое имя лога: {name!r}")
    return raw


def _literal_runtime_secrets() -> tuple[str, ...]:
    """Литеральные секреты окружения и существующего `privilege.key` (read-only, без создания файла)."""
    values: list[str] = []
    api_key = os.getenv("SAM_API_KEY", "").strip()
    if len(api_key) >= 6:
        values.append(api_key)
    try:
        key_file = privilege_key.key_file()
        if key_file.is_file():
            raw = key_file.read_text(encoding="utf-8").strip()
            if len(raw) >= 8:
                values.append(raw)
    except OSError:
        pass
    return tuple(values)


def scrub_log_text(text: str) -> str:
    """Замаскировать командные секреты, литеральные ключи, PEM, URI с паролями и токены провайдеров."""
    if not text:
        return ""
    secrets = secret_mask.load_secrets()
    cleaned = secret_mask.scrub(text, secrets) if secrets else text
    for literal in _literal_runtime_secrets():
        if literal in cleaned:
            cleaned = cleaned.replace(literal, secret_mask.MASK)
    cleaned = _PEM_RE.sub(secret_mask.MASK, cleaned)
    cleaned = _URI_CREDS_RE.sub(rf"\1{secret_mask.MASK}\3", cleaned)
    cleaned = _BEARER_RE.sub(rf"\1{secret_mask.MASK}", cleaned)
    cleaned = _PRIV_HDR_RE.sub(rf"\1{secret_mask.MASK}", cleaned)
    cleaned = _KV_SECRET_RE.sub(rf"\1\2{secret_mask.MASK}", cleaned)
    cleaned = _PROVIDER_TOKEN_RE.sub(secret_mask.MASK, cleaned)
    return cleaned


def list_logs(logs_dir: Path = LOGS_DIR) -> list[str]:
    """Отсортированный список имён доступных `.log` файлов (без расширения, симлинки исключены)."""
    if not logs_dir.is_dir():
        return []
    names: list[str] = []
    try:
        for entry in logs_dir.iterdir():
            if (
                not entry.is_symlink()
                and entry.is_file()
                and entry.suffix == ".log"
                and SAFE_LOG_NAME_RE.match(entry.stem)
            ):
                names.append(entry.stem)
    except OSError:
        return []
    return sorted(names)


def _split_line_ts(line: str) -> tuple[str, str]:
    """Отделить префикс времени HH:MM:SS от тела строки для свёртки повторов."""
    m = _LINE_TS_RE.match(line)
    if not m:
        return "", line
    raw = m.group(1)
    hhmmss = raw[11:19] if len(raw) >= 19 else raw[:8]
    return hhmmss, line[m.end():]


def collapse_repeated_lines(lines: list[str]) -> list[str]:
    """Свернуть подряд идущие одинаковые строки (без учёта префикса времени) в одну с бейджем [×N] и интервалом."""
    if not lines:
        return []
    groups: list[list] = []  # [first_line, body, first_ts, last_ts, count]
    for line in lines:
        ts, body = _split_line_ts(line)
        if groups and groups[-1][1] == body:
            groups[-1][4] += 1
            if ts:
                groups[-1][3] = ts
        else:
            groups.append([line, body, ts, ts, 1])
    out: list[str] = []
    for first_line, _body, first_ts, last_ts, count in groups:
        if count == 1:
            out.append(first_line)
        elif first_ts and last_ts and first_ts != last_ts:
            out.append(f"{first_line}  [{first_ts}-{last_ts} · ×{count}]")
        else:
            out.append(f"{first_line}  [×{count}]")
    return out


def read_log_tail(
    name: str,
    *,
    logs_dir: Path = LOGS_DIR,
    lines: int = DEFAULT_TAIL_LINES,
    max_bytes: int = MAX_TAIL_BYTES,
    mask_secrets: bool = True,
    collapse_repeats: bool = True,
) -> str | None:
    """Прочитать последние `lines` строк файла `logs_dir/<name>.log` (не более `max_bytes` с конца).

    При `collapse_repeats=True` подряд идущие одинаковые строки сворачиваются до обрезки по `lines`,
    чтобы ИИ и UI не теряли реальные ошибки за сотнями повторов.
    Возвращает `None`, если файл не найден. Выбрасывает `ValueError` при невалидном имени или симлинке.
    """
    clean = sanitize_log_name(name)
    clamped_lines = max(1, min(int(lines), MAX_TAIL_LINES))
    clamped_bytes = max(256, min(int(max_bytes), MAX_TAIL_BYTES * 4))

    base = logs_dir.resolve()
    raw_target = base / f"{clean}.log"
    if raw_target.is_symlink():
        raise ValueError(f"симлинки в каталоге логов запрещены: {name!r}")
    target = raw_target.resolve()
    try:
        target.relative_to(base)
    except ValueError as e:
        raise ValueError(f"выход за пределы каталога логов: {name!r}") from e

    if not target.is_file():
        return None

    truncated_head = False
    try:
        size = target.stat().st_size
        read_size = min(size, clamped_bytes)
        with target.open("rb") as fh:
            if read_size < size:
                truncated_head = True
                fh.seek(size - read_size)
            raw = fh.read(read_size)
    except OSError:
        return None

    text = raw.decode("utf-8", errors="replace")
    if truncated_head:
        nl = text.find("\n")
        if nl != -1:
            text = text[nl + 1:]
    raw_lines = text.splitlines()
    processed = collapse_repeated_lines(raw_lines) if collapse_repeats else raw_lines
    tail_lines = processed[-clamped_lines:]
    joined = "\n".join(tail_lines)
    return scrub_log_text(joined) if mask_secrets else joined


def sweep_logs(
    logs_dir: Path = LOGS_DIR,
    *,
    max_bytes: int = LOG_ROTATE_MAX_BYTES,
    stale_days: int = LOG_STALE_DAYS,
    now: float | None = None,
) -> dict[str, list[str]]:
    """Ротация переросших `.log` на лету (копия хвоста/замена на `.log.1`) и чистка старых `.log.1`."""
    rotated: list[str] = []
    removed: list[str] = []
    if not logs_dir.is_dir():
        return {"rotated": rotated, "removed": removed}
    ts_now = time.time() if now is None else now
    cutoff = ts_now - max(1, stale_days) * 86400
    try:
        entries = list(logs_dir.iterdir())
    except OSError:
        return {"rotated": rotated, "removed": removed}
    for entry in entries:
        if entry.is_symlink() or not entry.is_file():
            continue
        try:
            st = entry.stat()
        except OSError:
            continue
        if entry.name.endswith(".log.1") and st.st_mtime < cutoff:
            try:
                entry.unlink()
                removed.append(entry.name)
            except OSError:
                pass
            continue
        if entry.suffix == ".log" and SAFE_LOG_NAME_RE.match(entry.stem) and st.st_size > max_bytes:
            backup = entry.with_name(entry.name + ".1")
            try:
                # Copy-truncate работает даже если файл открыт другим процессом на Windows
                keep_tail = min(st.st_size, MAX_TAIL_BYTES * 2)
                with entry.open("rb") as src:
                    src.seek(max(0, st.st_size - keep_tail))
                    tail_data = src.read()
                backup.write_bytes(tail_data)
                with entry.open("wb") as dst:
                    dst.write(tail_data)
                rotated.append(entry.name)
            except OSError:
                pass
    return {"rotated": rotated, "removed": removed}


def component_log_tail(
    component: str,
    *,
    logs_dir: Path = LOGS_DIR,
    lines: int = 40,
    max_bytes: int = 12288,
) -> str:
    """Срез хвоста лога компонента для эскалации (пробует `<component>.log` и `restart-<component>.log`)."""
    try:
        clean = sanitize_log_name(component)
    except ValueError:
        return ""
    parts: list[str] = []
    for candidate in (clean, f"restart-{clean}"):
        tail = read_log_tail(candidate, logs_dir=logs_dir, lines=lines, max_bytes=max_bytes)
        if tail:
            parts.append(f"--- {candidate}.log ---\n{tail}")
    return "\n".join(parts)
