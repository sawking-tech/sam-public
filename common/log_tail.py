"""Безопасное чтение хвоста логов компонентов (ADR-030).

Общий leaf-модуль для надзора (`scripts/stand_watch.py`), ручки борда (`GET /sam/stand/logs`)
и автономного восстановителя (`cortex/supervisor/runner.py`). Не зависит от `gateway/`.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

from common import privilege_key, secret_mask

REPO_ROOT = Path(__file__).resolve().parents[1]
LOGS_DIR = Path(os.getenv("SAM_LOGS_DIR", str(REPO_ROOT / "logs")))

DEFAULT_TAIL_LINES = 80
MAX_TAIL_LINES = 500
MAX_TAIL_BYTES = 32768  # 32 КБ: достаточно для среза стектрейса без перегрузки контекста LLM
SAFE_LOG_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")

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


def read_log_tail(
    name: str,
    *,
    logs_dir: Path = LOGS_DIR,
    lines: int = DEFAULT_TAIL_LINES,
    max_bytes: int = MAX_TAIL_BYTES,
    mask_secrets: bool = True,
) -> str | None:
    """Прочитать последние `lines` строк файла `logs_dir/<name>.log` (не более `max_bytes` с конца).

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
    tail_lines = text.splitlines()[-clamped_lines:]
    joined = "\n".join(tail_lines)
    return scrub_log_text(joined) if mask_secrets else joined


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
