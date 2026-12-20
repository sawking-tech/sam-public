"""Встроенные инструменты работы с репозиторием для Cortex (без MCP, только в пределах repo_root).

Даёт Cortex и автономному восстановлению набор операций над существующим кодом и тестами:
`repo_list`, `repo_search`, `repo_read`, `repo_edit`, `repo_exec`.

Безопасность держится кодом (без импортов `gateway/`):
- строгий jail по `repo_root.resolve()` с разрешением симлинков/junction и запретом traversal;
- блокировка секретов (`.env`, `data/secrets`, `privilege.key`, `*.key`, `*.pem`, и т.д.) на чтение, поиск и запись;
- создание новых файлов/скриптов отключено (`repo_edit` меняет только существующие файлы);
- файлы тулбокса, `cortex/acp/`, `supervisor/`, `gateway/acp/`, политик и гардов строго read-only;
- санитайзинг окружения и маскировка вывода подпроцессов через `common.log_tail.scrub_log_text`;
- запрет создания/перезаписи файлов через редиректы и запись в `repo_exec`, фильтрация опасных паттернов и `ToolPolicy`.
"""
from __future__ import annotations

import asyncio
import fnmatch
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

from common import log_tail
from common.env import env_int
from cortex.core.guard_patterns import DANGEROUS_PATTERNS
from cortex.core.readonly_command import is_read_only
from cortex.core.tool_policy import DENY, ToolPolicy

READ_TOOLS = ("repo_list", "repo_search", "repo_read")
EDIT_TOOLS = ("repo_edit",)
EXEC_TOOLS = ("repo_exec",)
ALL_REPO_TOOLS = READ_TOOLS + EDIT_TOOLS + EXEC_TOOLS
MUTATING_REPO_TOOLS = frozenset(EDIT_TOOLS + EXEC_TOOLS)

DEFAULT_READ_LINES = 250
MAX_READ_LINES = 400
MAX_READ_CHARS = 20_000
DEFAULT_LIST_ENTRIES = 200
MAX_LIST_ENTRIES = 500
DEFAULT_SEARCH_MATCHES = 80
MAX_SEARCH_MATCHES = 200
MAX_SEARCH_FILE_BYTES = 512_000
DEFAULT_EXEC_TIMEOUT_S = env_int("SAM_CORTEX_EXEC_TIMEOUT_S", 60)
MAX_EXEC_TIMEOUT_S = 120
MAX_EXEC_OUTPUT_CHARS = 12_000

IGNORED_DIRS = frozenset({
    ".git", "__pycache__", ".pytest_cache", "node_modules",
    ".venv", "venv", ".mypy_cache", ".ruff_cache",
})
ENV_PUBLIC = frozenset({".env.example", ".env.sample", ".env.template"})
SECRET_SUFFIXES = (".key", ".pem", ".pfx", ".p12")
SECRET_EXACT_NAMES = frozenset({"id_rsa", "id_ed25519", "privilege.key"})
SECRET_DIR_PREFIXES = ("data/secrets",)
WRITE_PROTECTED_PREFIXES = (
    "cortex/acp",
    "supervisor",
    "gateway/acp",
    ".git",
    ".agents/session-context/raw",
    ".claude/session-context/raw",
)
WRITE_PROTECTED_FILES = frozenset({
    "cortex/core/repo_tools.py",
    "cortex/core/acp_config.py",
    "cortex/core/tool_policy.py",
    "cortex/core/guard_patterns.py",
    "cortex/core/readonly_command.py",
    "cortex/core/guard_scope.py",
    "gateway/tool_policy.json",
    "gateway/tool_policy.py",
    "gateway/guard.py",
    "gateway/guard_scope.py",
    "gateway/command_auth.py",
    "gateway/prompts/guard.py",
    "common/access.py",
    "common/privilege_key.py",
    "common/secret_mask.py",
})

_ENV_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_.-])(\.env(?:\.[A-Za-z0-9_-]+)?)(?![A-Za-z0-9_.-])", re.IGNORECASE)
_SECRET_CMD_RE = re.compile(r"(?:privilege\.key|data[/\\]+secrets\b)", re.IGNORECASE)
_ESCAPE_CMD_RE = re.compile(
    r"(?:^|[\s\"'&|;])(?:cd(?:\s+/d)?|set-location|sl|pushd)\s+[\"']?(?:\.\.|[A-Za-z]:[\\/]|[\\/])",
    re.IGNORECASE,
)
_PARENT_TRAVERSAL_RE = re.compile(r"(?<![A-Za-z0-9_.])\.\.[/\\]")
_DOTGIT_CMD_RE = re.compile(r"(?<![A-Za-z0-9_.-])\.git(?:/|\b)", re.IGNORECASE)
# Запрет создания и перезаписи файлов в обход repo_edit: редиректы (кроме 2>&1 / 1>&2 / >=), cmdlets, tee, sed -i, Python open/write
_SHELL_FILE_WRITE_RE = re.compile(
    r"(?:"
    r"(?<![0-9&<>=!])>{1,2}(?![&=])"
    r"|\b(?:out-file|set-content|add-content|new-item|tee)\b"
    r"|\bsed\s+-i\b"
    r"|\bopen\s*\([^)]*['\"][wax+]"
    r"|\.write_(?:text|bytes)\s*\("
    r")",
    re.IGNORECASE,
)

_SECRET_ENV_MARKERS = (
    "API_KEY", "SECRET", "TOKEN", "PASSWORD", "PASSWD", "CREDENTIAL", "PRIVILEGE", "PRIVATE_KEY",
)
_SECRET_ENV_PREFIXES = (
    "TELEGRAM_", "GH_", "GITHUB_", "OPENAI_", "ANTHROPIC_", "GEMINI_", "ZAI_",
    "OPENROUTER_", "POLZA_", "DEEPSEEK_", "GROQ_", "MISTRAL_", "NVIDIA_", "KIMI_",
)


def _as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    if isinstance(value, int):
        return bool(value)
    return default


def _as_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def is_secret_path(rel_posix: str) -> bool:
    """Путь к секретам, закрытый от чтения, поиска и записи в Cortex."""
    norm = (rel_posix or "").replace("\\", "/").strip("/")
    if not norm:
        return False
    low = norm.lower()
    if any(low == pref or low.startswith(pref + "/") for pref in SECRET_DIR_PREFIXES):
        return True
    parts = [p for p in low.split("/") if p]
    for part in parts:
        if part in SECRET_EXACT_NAMES:
            return True
        if (part == ".env" or part.startswith(".env.")) and part not in ENV_PUBLIC:
            return True
    return parts[-1].endswith(SECRET_SUFFIXES)


def is_write_protected(rel_posix: str) -> bool:
    """Путь, в который запрещено писать и править (секреты, тулбокс, ACP, политики, гарды, .git)."""
    norm = (rel_posix or "").replace("\\", "/").strip("/").lower()
    if not norm or is_secret_path(norm):
        return True
    parts = [p for p in norm.split("/") if p]
    if ".git" in parts:
        return True
    if norm in WRITE_PROTECTED_FILES:
        return True
    return any(norm == pref or norm.startswith(pref + "/") for pref in WRITE_PROTECTED_PREFIXES)


def _mentions_protected_path(cmd: str) -> bool:
    """Упоминает ли команда оболочки защищённый файл или пакет тулбокса/безопасности."""
    norm = (cmd or "").replace("\\", "/").lower()
    if _DOTGIT_CMD_RE.search(norm):
        return True
    if any(fpath in norm for fpath in WRITE_PROTECTED_FILES):
        return True
    return any(pref in norm for pref in WRITE_PROTECTED_PREFIXES if pref != ".git")


def resolve_repo_path(
    repo_root: Path,
    raw_path: str,
    *,
    allow_root: bool = False,
    for_write: bool = False,
) -> tuple[Path, str]:
    """Разрешить путь строго внутри `repo_root` с защитой от traversal, симлинков и секретов."""
    text = str(raw_path or "").strip()
    if "\x00" in text:
        raise ValueError("недопустимый путь")
    root_resolved = repo_root.resolve()
    if not text or text in (".", "./"):
        if allow_root and not for_write:
            return root_resolved, ""
        raise ValueError("запись в корень репозитория запрещена" if for_write else "не указан path")

    candidate = Path(text)
    resolved = candidate.resolve(strict=False) if candidate.is_absolute() else (root_resolved / candidate).resolve(strict=False)
    if not resolved.is_relative_to(root_resolved):
        raise ValueError("выход за пределы репозитория запрещён")

    rel_posix = "" if resolved == root_resolved else resolved.relative_to(root_resolved).as_posix()
    if not rel_posix and not allow_root:
        raise ValueError("запись в корень репозитория запрещена" if for_write else "не указан path")
    if rel_posix and is_secret_path(rel_posix):
        raise ValueError("доступ к секретам запрещён")
    if for_write and is_write_protected(rel_posix):
        raise ValueError("запись в защищённый файл тулбокса/безопасности запрещена")
    return resolved, rel_posix


def check_shell_command(
    cmd: str,
    policy: ToolPolicy,
    dangerous_patterns: tuple[str, ...] = (),
    work_rel: str = "",
) -> str:
    """Проверить команду перед запуском; пустая строка - разрешена, иначе текст отказа."""
    text = (cmd or "").strip()
    if not text:
        return "Ошибка: пустая команда"
    low = text.lower()
    for pat in dangerous_patterns:
        if pat.lower() in low:
            return f"Заблокировано гардом: опасная команда {text!r}"
    if _SECRET_CMD_RE.search(text) or any(m.lower() not in ENV_PUBLIC for m in _ENV_TOKEN_RE.findall(text)):
        return "Заблокировано гардом: обращение к секретам запрещено"
    if _ESCAPE_CMD_RE.search(text) or _PARENT_TRAVERSAL_RE.search(text):
        return "Заблокировано гардом: выход за пределы репозитория запрещён"
    read_only = is_read_only(text, policy.read_only)
    if not read_only and (_mentions_protected_path(text) or (work_rel and is_write_protected(work_rel))):
        return "Заблокировано гардом: изменение защищённых файлов тулбокса и безопасности запрещено"
    if not read_only and _SHELL_FILE_WRITE_RE.search(text):
        return "Заблокировано гардом: создание и перезапись файлов через repo_exec запрещены; правь существующие файлы через repo_edit"
    if policy.decide("repo_exec", {"command": text}) == DENY or policy.decide(
        "mcp_call", {"tool": "run_command", "args": {"command": text}}
    ) == DENY:
        return f"Заблокировано tool_policy: {text!r}"
    return ""


def sanitized_exec_env(base_env: dict[str, str] | None = None) -> dict[str, str]:
    """Окружение подпроцесса без API-ключей, токенов и секретных переменных."""
    src = os.environ if base_env is None else base_env
    out: dict[str, str] = {}
    for k, v in src.items():
        up = k.upper()
        if up.startswith(_SECRET_ENV_PREFIXES) or any(marker in up for marker in _SECRET_ENV_MARKERS):
            continue
        out[k] = v
    out["PYTHONIOENCODING"] = "utf-8"
    out["CI"] = "1"
    return out


@dataclass(frozen=True)
class _ToolSpec:
    description: str
    params: list[tuple[str, str, str, bool]]   # (name, json_type, description, required)


_SPECS: dict[str, _ToolSpec] = {
    "repo_list": _ToolSpec(
        description="Список файлов и папок внутри репозитория (пропускает .git, venv и секреты).",
        params=[
            ("path", "string", "Относительная подпапка от корня репо (пусто - корень)", False),
            ("pattern", "string", "Glob-маска имени или пути (по умолчанию *)", False),
            ("max_entries", "integer", "Максимум записей (по умолчанию 200, до 500)", False),
        ],
    ),
    "repo_search": _ToolSpec(
        description="Поиск текста или regex по файлам внутри репозитория (без секретов и бинарников).",
        params=[
            ("query", "string", "Подстрока или regex для поиска", True),
            ("path", "string", "Относительная подпапка или файл (пусто - весь репо)", False),
            ("glob", "string", "Маска имени/пути файла (например *.py)", False),
            ("regex", "boolean", "true - трактовать query как регулярное выражение", False),
            ("case_sensitive", "boolean", "true - учитывать регистр (по умолчанию true)", False),
            ("max_matches", "integer", "Максимум совпадений (по умолчанию 80, до 200)", False),
        ],
    ),
    "repo_read": _ToolSpec(
        description="Прочитать файл внутри репозитория с номерами строк (секреты и .env запрещены).",
        params=[
            ("path", "string", "Относительный путь к файлу от корня репо", True),
            ("start_line", "integer", "Начальная строка с 1 (по умолчанию 1)", False),
            ("end_line", "integer", "Конечная строка включительно (диапазон до 400 строк)", False),
        ],
    ),
    "repo_edit": _ToolSpec(
        description=(
            "Точечно заменить фрагмент текста в существующем файле репозитория "
            "(создание новых файлов, правка тулбокса и файлов безопасности запрещены; правки ревьюит гард)."
        ),
        params=[
            ("path", "string", "Относительный путь к существующему файлу от корня репо", True),
            ("target", "string", "Точный заменяемый фрагмент текста", True),
            ("replacement", "string", "Новый фрагмент текста", True),
            ("replace_all", "boolean", "true - заменить все вхождения (иначе требуется уникальность)", False),
        ],
    ),
    "repo_exec": _ToolSpec(
        description="Выполнить команду оболочки в корне репозитория (тесты, git, скрипты) под гардами безопасности.",
        params=[
            ("command", "string", "Команда оболочки (работает из корня репозитория)", True),
            ("cwd", "string", "Относительная подпапка внутри репо для запуска (необязательно)", False),
            ("timeout_s", "integer", "Таймаут в секундах (по умолчанию 60, до 120)", False),
        ],
    ),
}


def _openai_schema(name: str, spec: _ToolSpec) -> dict:
    props = {p: {"type": kind, "description": desc} for p, kind, desc, _ in spec.params}
    req = [p for p, _, _, r in spec.params if r]
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": spec.description,
            "parameters": {"type": "object", "properties": props, "required": req},
        },
    }


class RepoToolbox:
    """Набор локальных инструментов работы с репозиторием для Cortex и RecoveryAgent."""

    def __init__(
        self,
        repo_root: Path,
        *,
        policy: ToolPolicy | None = None,
        dangerous_patterns: tuple[str, ...] | None = None,
        allowed_names: Iterable[str] | None = None,
        exec_timeout_s: int = DEFAULT_EXEC_TIMEOUT_S,
    ) -> None:
        self._root = Path(repo_root).resolve()
        self._policy = policy if policy is not None else ToolPolicy([])
        self._dangerous = tuple(DANGEROUS_PATTERNS) if dangerous_patterns is None else tuple(dangerous_patterns)
        self._exec_timeout_s = max(1, min(int(exec_timeout_s), MAX_EXEC_TIMEOUT_S))
        keep = set(ALL_REPO_TOOLS) if allowed_names is None else set(allowed_names)
        self._names = [name for name in ALL_REPO_TOOLS if name in keep]

    @property
    def names(self) -> list[str]:
        return list(self._names)

    def only(self, names: Iterable[str]) -> "RepoToolbox":
        keep = set(names)
        return RepoToolbox(
            self._root,
            policy=self._policy,
            dangerous_patterns=self._dangerous,
            allowed_names=[n for n in self._names if n in keep],
            exec_timeout_s=self._exec_timeout_s,
        )

    def schemas(self, names: Iterable[str]) -> list[dict]:
        allowed = set(self._names)
        return [_openai_schema(n, _SPECS[n]) for n in names if n in allowed]

    def descriptions(self) -> dict[str, str]:
        return {n: _SPECS[n].description for n in self._names}

    def registry(self) -> dict[str, list[dict]]:
        return {
            n: [{"name": p, "type": kind, "required": req} for p, kind, _, req in _SPECS[n].params]
            for n in self._names
        }

    def destructive(self) -> set[str]:
        return set(self._names) & set(MUTATING_REPO_TOOLS)

    async def call(self, name: str, args: dict[str, Any] | None) -> str:
        if name not in self._names:
            return f"Ошибка: инструмент {name} недоступен"
        params = args if isinstance(args, dict) else {}
        try:
            if name == "repo_list":
                return self._list(params)
            if name == "repo_search":
                return self._search(params)
            if name == "repo_read":
                return self._read(params)
            if name == "repo_edit":
                return self._edit(params)
            if name == "repo_exec":
                return await self._exec(params)
        except (ValueError, OSError) as e:
            return f"Ошибка: {e}"
        return f"Ошибка: неизвестный инструмент {name}"

    def _walk_files(self, base: Path) -> Iterable[tuple[Path, str]]:
        if base.is_file():
            rel = base.resolve().relative_to(self._root).as_posix()
            if not is_secret_path(rel):
                yield base, rel
            return
        for cur_root, dirs, files in os.walk(base, followlinks=False):
            cur_path = Path(cur_root)
            kept_dirs = []
            for d in sorted(dirs):
                if d in IGNORED_DIRS:
                    continue
                sub = (cur_path / d).resolve(strict=False)
                if not sub.is_relative_to(self._root):
                    continue
                rel_dir = "" if sub == self._root else sub.relative_to(self._root).as_posix()
                if rel_dir and is_secret_path(rel_dir):
                    continue
                kept_dirs.append(d)
            dirs[:] = kept_dirs
            for f in sorted(files):
                fpath = cur_path / f
                resolved = fpath.resolve(strict=False)
                if not resolved.is_relative_to(self._root):
                    continue
                rel = resolved.relative_to(self._root).as_posix()
                if not is_secret_path(rel):
                    yield resolved, rel

    def _list(self, params: dict[str, Any]) -> str:
        base, _ = resolve_repo_path(self._root, str(params.get("path") or ""), allow_root=True)
        if not base.exists():
            return f"Ошибка: путь {params.get('path')!r} не найден"
        pattern = str(params.get("pattern") or "*").strip() or "*"
        limit = max(1, min(_as_int(params.get("max_entries"), DEFAULT_LIST_ENTRIES), MAX_LIST_ENTRIES))

        entries: list[str] = []
        truncated = False
        if base.is_dir():
            for cur_root, dirs, files in os.walk(base, followlinks=False):
                cur_path = Path(cur_root)
                kept_dirs = []
                for d in sorted(dirs):
                    if d in IGNORED_DIRS:
                        continue
                    sub = (cur_path / d).resolve(strict=False)
                    if not sub.is_relative_to(self._root):
                        continue
                    rel_dir = sub.relative_to(self._root).as_posix()
                    if is_secret_path(rel_dir):
                        continue
                    kept_dirs.append(d)
                    if fnmatch.fnmatchcase(d, pattern) or fnmatch.fnmatchcase(rel_dir, pattern):
                        entries.append(rel_dir + "/")
                        if len(entries) >= limit:
                            truncated = True
                            break
                if truncated:
                    break
                dirs[:] = kept_dirs
                for f in sorted(files):
                    resolved = (cur_path / f).resolve(strict=False)
                    if not resolved.is_relative_to(self._root):
                        continue
                    rel = resolved.relative_to(self._root).as_posix()
                    if is_secret_path(rel):
                        continue
                    if fnmatch.fnmatchcase(f, pattern) or fnmatch.fnmatchcase(rel, pattern):
                        entries.append(rel)
                        if len(entries) >= limit:
                            truncated = True
                            break
                if truncated:
                    break
        else:
            entries.append(base.relative_to(self._root).as_posix())

        if not entries:
            return "(совпадений нет)"
        header = f"[repo_list: {len(entries)}" + (f" (обрезано по лимиту {limit})" if truncated else "") + "]"
        return header + "\n" + "\n".join(entries)

    def _search(self, params: dict[str, Any]) -> str:
        query = str(params.get("query") or "")
        if not query:
            return "Ошибка: не указан query"
        base, _ = resolve_repo_path(self._root, str(params.get("path") or ""), allow_root=True)
        if not base.exists():
            return f"Ошибка: путь {params.get('path')!r} не найден"

        glob_pat = str(params.get("glob") or "*").strip() or "*"
        use_regex = _as_bool(params.get("regex"), False)
        case_sensitive = _as_bool(params.get("case_sensitive"), True)
        limit = max(1, min(_as_int(params.get("max_matches"), DEFAULT_SEARCH_MATCHES), MAX_SEARCH_MATCHES))

        rx: re.Pattern[str] | None = None
        if use_regex:
            try:
                flags = 0 if case_sensitive else re.IGNORECASE
                rx = re.compile(query, flags)
            except re.error as e:
                return f"Ошибка: невалидный regex ({e})"
        needle = query if case_sensitive else query.lower()

        hits: list[str] = []
        truncated = False
        for fpath, rel in self._walk_files(base):
            if not (fnmatch.fnmatchcase(fpath.name, glob_pat) or fnmatch.fnmatchcase(rel, glob_pat)):
                continue
            try:
                if fpath.stat().st_size > MAX_SEARCH_FILE_BYTES:
                    continue
                head = fpath.read_bytes()
            except OSError:
                continue
            if b"\x00" in head[:4096]:
                continue
            text = head.decode("utf-8", errors="replace")
            for lineno, line in enumerate(text.splitlines(), 1):
                matched = bool(rx.search(line)) if rx is not None else (needle in (line if case_sensitive else line.lower()))
                if matched:
                    hits.append(f"{rel}:{lineno}: {line[:240]}")
                    if len(hits) >= limit:
                        truncated = True
                        break
            if truncated:
                break

        if not hits:
            return "(совпадений нет)"
        footer = f"\n... (показано первые {limit})" if truncated else ""
        return log_tail.scrub_log_text("\n".join(hits) + footer)

    def _read(self, params: dict[str, Any]) -> str:
        resolved, rel_posix = resolve_repo_path(self._root, str(params.get("path") or ""))
        if not resolved.exists():
            return f"Ошибка: файл {rel_posix} не найден"
        if resolved.is_dir():
            return f"Ошибка: {rel_posix} - это каталог; используй repo_list"
        raw = resolved.read_text(encoding="utf-8", errors="replace")
        lines = raw.splitlines()
        total = len(lines)
        start = max(1, _as_int(params.get("start_line"), 1))
        if total == 0:
            return f"[{rel_posix} (пустой файл)]"
        if start > total:
            return f"Ошибка: start_line={start} больше числа строк в {rel_posix} ({total})"
        raw_end = params.get("end_line")
        if raw_end is None or raw_end == "":
            end = min(total, start + DEFAULT_READ_LINES - 1)
        else:
            end = min(total, max(start, _as_int(raw_end, start)), start + MAX_READ_LINES - 1)
        body = "\n".join(f"{idx}: {lines[idx - 1]}" for idx in range(start, end + 1))
        text = log_tail.scrub_log_text(f"[{rel_posix} L{start}-{end}/{total}]\n{body}")
        if len(text) > MAX_READ_CHARS:
            text = text[:MAX_READ_CHARS] + "\n... (обрезано по лимиту)"
        return text

    def _edit(self, params: dict[str, Any]) -> str:
        resolved, rel_posix = resolve_repo_path(self._root, str(params.get("path") or ""), for_write=True)
        if not resolved.exists():
            return f"Ошибка: файл {rel_posix} не найден"
        if resolved.is_dir():
            return f"Ошибка: {rel_posix} - это каталог"
        target = str(params.get("target") or "")
        if not target:
            return "Ошибка: не указан target"
        if "replacement" not in params or params.get("replacement") is None:
            return "Ошибка: не указан replacement"
        replacement = str(params["replacement"])
        replace_all = _as_bool(params.get("replace_all"), False)

        content = resolved.read_text(encoding="utf-8", errors="replace")
        count = content.count(target)
        if count == 0:
            return f"Ошибка: фрагмент target не найден в {rel_posix}"
        if count > 1 and not replace_all:
            return f"Ошибка: фрагмент target найден {count} раз в {rel_posix}; уточни контекст или передай replace_all=true"
        updated = content.replace(target, replacement) if replace_all else content.replace(target, replacement, 1)
        resolved.write_text(updated, encoding="utf-8")
        applied = count if replace_all else 1
        return f"OK: обновлено {rel_posix} (замен: {applied})"

    async def _exec(self, params: dict[str, Any]) -> str:
        cmd = str(params.get("command") or "").strip()
        work_dir, work_rel = resolve_repo_path(self._root, str(params.get("cwd") or ""), allow_root=True)
        if not work_dir.is_dir():
            return f"Ошибка: каталог cwd не найден ({params.get('cwd')!r})"
        blocked = check_shell_command(cmd, self._policy, self._dangerous, work_rel=work_rel)
        if blocked:
            return blocked
        timeout_s = max(1, min(_as_int(params.get("timeout_s"), self._exec_timeout_s), MAX_EXEC_TIMEOUT_S))
        return await asyncio.to_thread(self._exec_sync, cmd, work_dir, timeout_s)

    def _exec_sync(self, cmd: str, work_dir: Path, timeout_s: int) -> str:
        proc: subprocess.Popen[str] | None = None
        try:
            proc = subprocess.Popen(
                cmd,
                shell=True,
                cwd=str(work_dir),
                env=sanitized_exec_env(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            stdout, stderr = proc.communicate(timeout=timeout_s)
            combined = ((stdout or "") + ("\n" + stderr if stderr else "")).strip()
            text = f"exit={proc.returncode}\n{combined}" if combined else f"exit={proc.returncode}"
            if len(text) > MAX_EXEC_OUTPUT_CHARS:
                text = text[:MAX_EXEC_OUTPUT_CHARS] + "\n... (обрезано по лимиту)"
            return log_tail.scrub_log_text(text)
        except subprocess.TimeoutExpired:
            if proc is not None:
                _kill_process_tree(proc)
            return f"Ошибка: команда превысила таймаут {timeout_s} с"
        except OSError as e:
            return f"Ошибка запуска команды: {e}"


def _kill_process_tree(proc: subprocess.Popen[str]) -> None:
    """Kill timed-out shell command together with child processes so stdout/stderr pipes never hang."""
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
            )
        else:
            proc.kill()
    except (OSError, subprocess.SubprocessError):
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.communicate(timeout=2)
    except (OSError, subprocess.SubprocessError):
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass


class CompositeTools:
    """Объединение нескольких провайдеров инструментов с единым интерфейсом (`McpTools` + `RepoToolbox`)."""

    def __init__(self, *providers: Any) -> None:
        self._providers = tuple(p for p in providers if p is not None)
        self._owner: dict[str, Any] = {}
        self._names: list[str] = []
        for prov in self._providers:
            for name in prov.names:
                if name in self._owner:
                    continue
                self._owner[name] = prov
                self._names.append(name)

    @property
    def names(self) -> list[str]:
        return list(self._names)

    def only(self, names: Iterable[str]) -> "CompositeTools":
        keep = set(names)
        return CompositeTools(*(p.only(keep) for p in self._providers))

    def schemas(self, names: Iterable[str]) -> list[dict]:
        by_prov: dict[int, list[str]] = {}
        order: list[tuple[int, str]] = []
        for name in names:
            prov = self._owner.get(name)
            if prov is None:
                continue
            pid = id(prov)
            by_prov.setdefault(pid, []).append(name)
            order.append((pid, name))
        built: dict[str, dict] = {}
        for prov in self._providers:
            req = by_prov.get(id(prov))
            if not req:
                continue
            for schema in prov.schemas(req):
                built[schema["function"]["name"]] = schema
        return [built[n] for _, n in order if n in built]

    def descriptions(self) -> dict[str, str]:
        out: dict[str, str] = {}
        for prov in self._providers:
            for k, v in prov.descriptions().items():
                out.setdefault(k, v)
        return out

    def registry(self) -> dict[str, list[dict]]:
        out: dict[str, list[dict]] = {}
        for prov in self._providers:
            for k, v in prov.registry().items():
                out.setdefault(k, v)
        return out

    def destructive(self) -> set[str]:
        out: set[str] = set()
        for prov in self._providers:
            out.update(prov.destructive())
        return {n for n in out if n in self._owner}

    async def call(self, name: str, args: dict[str, Any]) -> str:
        prov = self._owner.get(name)
        if prov is None:
            return f"Ошибка: нет инструмента {name}"
        return await prov.call(name, args)
