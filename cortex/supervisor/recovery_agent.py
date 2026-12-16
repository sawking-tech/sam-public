"""Автономный агент восстановления Cortex (ADR-030): тулколлинг + файловая память + скиллы + agent_loop.

Работает без `gateway/`, без SQLite/Qdrant и без MCP (ноль импортов из `gateway/` и органов):
- **Память (`RecoverySessionStore`):** независимый append-only JSONL `recovery-sessions/<incident_id>.jsonl`
  с полными сообщениями `user`/`assistant`/рассуждениями/`tool_calls` и простым большим плавающим окном
  без компрессии (`DEFAULT_WINDOW_CHARS = 240_000`), чтобы модель слышала свой голос и ход мыслей.
- **Тулколлинг (`RecoveryToolbox`):** локальные `probe_health`, `list_logs`, `read_log_tail`, `load_skill`,
  `read_file`, `run_shell` — под неотключаемыми гардами `cortex/core/tool_policy.py` и `guard_patterns.py`.
- **Цикл (`run_recovery_agent`):** многошаговый `cortex/core/agent_loop.py` поверх `cortex/core/llm_client`
  и `cortex/core/llm_router`.
"""
from __future__ import annotations

import asyncio
import contextvars
import json
import os
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from common import bus_health, log_tail
from common.env import env_int
from cortex.core import (
    agent_loop,
    guard_patterns,
    llm_client,
    llm_router,
    provider_transform,
    text_utils,
    tool_policy,
    tool_text_parse,
)
from cortex.core.working_board import WorkingBoard
from .runner import (
    REPO_ROOT,
    RecoveryMission,
    build_wake_prompt,
    evaluate_proof_of_life,
    probe_gateway_health_http,
)

_RECOVERY_ANSWER_VAR: contextvars.ContextVar = contextvars.ContextVar("recovery_last_answer", default=None)


class _NullEventBus:
    """Минимальная no-op шина для автономного `agent_loop` без `gateway/event_bus.py`."""

    def emit(self, *args: Any, **kwargs: Any) -> None:
        return None

    def pop_inject(self, session_id: str) -> str | None:
        return None


def _is_dangerous_cmd(cmd: str) -> bool:
    low = (cmd or "").lower()
    return any(pat.lower() in low for pat in guard_patterns.DANGEROUS_PATTERNS)


def _scrub_obj(obj: Any) -> Any:
    if isinstance(obj, str):
        return log_tail.scrub_log_text(obj)
    if isinstance(obj, dict):
        return {k: _scrub_obj(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_scrub_obj(v) for v in obj]
    return obj

SESSIONS_SUBDIR = "recovery-sessions"
SHORT_MEMORY_FILE = "cortex-short-memory.jsonl"
INBOX_BUFFER_FILE = "cortex-inbox.jsonl"
DEFAULT_WINDOW_CHARS = env_int("SAM_RECOVERY_WINDOW_CHARS", 240_000)
SHORT_MEMORY_WINDOW_CHARS = env_int("SAM_CORTEX_SHORT_MEMORY_CHARS", 32_000)
INBOX_MAX_ITEMS = env_int("SAM_CORTEX_INBOX_MAX", 16)
DEFAULT_MAX_TURNS = env_int("SAM_RECOVERY_MAX_TURNS", 15)
SHELL_TIMEOUT_S = env_int("SAM_RECOVERY_SHELL_TIMEOUT_S", 60)
MAX_FILE_READ_CHARS = 16_384

RECOVERY_SYSTEM_PROMPT = (
    "Ты — единое автономное ядро Cortex системы SAM (ADR-030, ADR-031).\n"
    "У тебя есть программируемая L1-борда (управление через CLI `python -m cortex.core.working_board "
    "put|pin|move|pack|drop|show` в run_shell), кратковременная память с метками времени и встроенные локальные "
    "инструменты (probe_health, list_logs, read_log_tail, load_skill, read_file, run_shell).\n"
    "Если по недавним записям видно, что живая беседа и процессы шли недавно — не паникуй. "
    "При реальном сбое работай по порядку P0 (logs, bus, storage) -> P1 (stand_watch, gateway, cortex) -> P2 -> P3 "
    "(скилл `self-recovery` открывай через load_skill только при необходимости)."
)


def _msg_char_len(msg: dict[str, Any]) -> int:
    total = len(str(msg.get("content") or ""))
    if msg.get("tool_calls"):
        total += len(json.dumps(msg["tool_calls"], ensure_ascii=False))
    if msg.get("reasoning_content"):
        total += len(str(msg["reasoning_content"]))
    return total


def trim_sliding_window(messages: list[dict[str, Any]], max_chars: int = DEFAULT_WINDOW_CHARS) -> list[dict[str, Any]]:
    """Простое плавающее окно без компрессии: сохраняет ведущий system и последние сообщения до `max_chars`.

    Не оставляет «сиротские» сообщения `role == 'tool'` в начале хвоста после обрезки.
    """
    if not messages:
        return []
    head: list[dict[str, Any]] = []
    body = list(messages)
    if body and body[0].get("role") == "system":
        head = [body[0]]
        body = body[1:]

    budget = max(1024, max_chars - sum(_msg_char_len(m) for m in head))
    kept: list[dict[str, Any]] = []
    used = 0
    for msg in reversed(body):
        size = _msg_char_len(msg)
        if kept and used + size > budget:
            break
        kept.append(msg)
        used += size
    kept.reverse()

    # Не начинать окно с оторванного ответа `tool` без предшествующего `assistant(tool_calls)`.
    while kept and kept[0].get("role") == "tool":
        kept.pop(0)

    return head + kept


class RecoverySessionStore:
    """Единая оперативная (flash) память Cortex (`cortex-short-memory.jsonl`) с плавающим окном и CAS-откатом.

    Хранит линейный поток сообщений (`user`/`assistant`/рассуждения/`tool_calls`) с уникальным `id` и
    меткой времени `at`, обрезаемый простым плавающим окном без компрессии. Поддерживает `peek_tail`
    и оптимистичный CAS-откат `pop_tail(count, expected_last_id)` для безопасной нормализации потока.
    """

    _LLM_FIELDS = ("role", "content", "tool_calls", "tool_call_id", "name", "reasoning_content")

    def __init__(
        self,
        base_dir: Path,
        incident_id: str = "",
        *,
        max_chars: int = SHORT_MEMORY_WINDOW_CHARS,
    ) -> None:
        self.incident_id = incident_id
        self.path = base_dir / SHORT_MEMORY_FILE
        self.max_chars = max_chars

    def _read_raw(self) -> list[dict[str, Any]]:
        if not self.path.is_file():
            return []
        raw_msgs: list[dict[str, Any]] = []
        try:
            for line in self.path.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                    if isinstance(item, dict) and item.get("role"):
                        raw_msgs.append(item)
                except ValueError:
                    continue
        except OSError:
            return []
        return raw_msgs

    def _write_raw_atomic(self, entries: list[dict[str, Any]]) -> bool:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(self.path.suffix + ".tmp")
            content = "".join(json.dumps(it, ensure_ascii=False) + "\n" for it in entries)
            tmp.write_text(content, encoding="utf-8")
            for attempt in range(bus_health.REPLACE_TRIES):
                try:
                    os.replace(tmp, self.path)
                    return True
                except PermissionError:
                    if attempt == bus_health.REPLACE_TRIES - 1:
                        raise
                    time.sleep(bus_health.REPLACE_PAUSE_S)
            return True
        except OSError:
            return False

    def load(self) -> list[dict[str, Any]]:
        """Загрузить flash-память для LLM (только поля протокола) и обрезать простым плавающим окном."""
        cleaned = [
            {k: v for k, v in item.items() if k in self._LLM_FIELDS}
            for item in self._read_raw()
        ]
        return trim_sliding_window(cleaned, self.max_chars)

    def peek_tail(self, count: int = 10) -> list[dict[str, Any]]:
        """Вернуть последние `count` записей вместе с метаданными (`id`, `at`) для инспекции и CAS."""
        if count <= 0:
            return []
        return self._read_raw()[-int(count):]

    def append(self, messages: list[dict[str, Any]]) -> list[str]:
        """Дописать новые сообщения в JSONL (с автогенерацией `id`, `at` и маскировкой секретов)."""
        if not messages:
            return []
        ids: list[str] = []
        now = time.time()
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as fh:
                for msg in messages:
                    clean = _scrub_obj(dict(msg))
                    entry_id = str(clean.get("id") or uuid.uuid4().hex[:12])
                    clean["id"] = entry_id
                    clean.setdefault("at", now)
                    ids.append(entry_id)
                    fh.write(json.dumps(clean, ensure_ascii=False) + "\n")
                fh.flush()
        except OSError:
            return []
        return ids

    def pop_tail(self, count: int, expected_last_id: str) -> tuple[bool, list[dict[str, Any]]]:
        """Оптимистичный CAS-откат последних `count` записей, только если последняя запись имеет `expected_last_id`.

        При несовпадении `expected_last_id` ничего не меняет и возвращает `(False, [])`.
        """
        if count <= 0 or not expected_last_id:
            return False, []
        entries = self._read_raw()
        if not entries or entries[-1].get("id") != expected_last_id:
            return False, []
        cut = min(int(count), len(entries))
        kept = entries[:-cut]
        removed = entries[-cut:]
        if not self._write_raw_atomic(kept):
            return False, []
        return True, removed

    def evict_acked(self, acked_ids: Any) -> int:
        """Pre-turn вырезание подтверждённых `ACK(msg_id)` записей из любой глубины Thread Mirror.

        Возвращает количество удалённых записей. Если совпадений нет — файл не перезаписывается.
        """
        targets = {str(x) for x in (acked_ids or ()) if x}
        if not targets:
            return 0
        entries = self._read_raw()
        if not entries:
            return 0
        kept = [e for e in entries if str(e.get("id") or "") not in targets]
        removed = len(entries) - len(kept)
        if removed == 0:
            return 0
        return removed if self._write_raw_atomic(kept) else 0


class CortexInboxBuffer:
    """Небольшой выравнивающий буфер входящих сообщений Cortex (`cortex-inbox.jsonl`).

    Позволяет подмешивать внутренний пульс к уже ожидающим входящим сообщениям в один ход
    (без лишнего просыпания), а при пустом буфере — отдавать сам пульс как есть.
    """

    def __init__(self, base_dir: Path, *, max_items: int = INBOX_MAX_ITEMS) -> None:
        self.path = base_dir / INBOX_BUFFER_FILE
        self.max_items = max(1, max_items)

    def enqueue(self, text: str, *, source: str = "external", at: float | None = None) -> None:
        import time

        entry = {
            "source": source,
            "at": time.time() if at is None else at,
            "text": log_tail.scrub_log_text(text),
        }
        items = self._read_all()
        items.append(entry)
        items = items[-self.max_items:]
        self._write_all(items)

    def drain_with_pulse(self, pulse_text: str) -> str:
        """Забрать накопившиеся сообщения из буфера и подмешать к ним внутренний пульс (или вернуть сам пульс)."""
        items = self._read_all()
        if items:
            self._write_all([])
            joined = "\n".join(f"[{it.get('source', 'msg')}] {it.get('text', '')}" for it in items)
            return f"{joined}\n\n[внутренний пульс]\n{pulse_text}"
        return pulse_text

    def _read_all(self) -> list[dict[str, Any]]:
        if not self.path.is_file():
            return []
        out: list[dict[str, Any]] = []
        try:
            for line in self.path.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                    if isinstance(item, dict):
                        out.append(item)
                except ValueError:
                    continue
        except OSError:
            return []
        return out

    def _write_all(self, items: list[dict[str, Any]]) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            content = "".join(json.dumps(it, ensure_ascii=False) + "\n" for it in items)
            self.path.write_text(content, encoding="utf-8")
        except OSError:
            pass


class RecoveryToolbox:
    """Встроенный локальный тулколлинг для ослепшего Cortex без MCP, под неотключаемыми гардами."""

    def __init__(
        self,
        *,
        repo_root: Path = REPO_ROOT,
        logs_dir: Path = log_tail.LOGS_DIR,
        probe_gateway: Callable[[], dict[str, Any] | None] = probe_gateway_health_http,
        policy: tool_policy.ToolPolicy | None = None,
    ) -> None:
        self._repo_root = repo_root.resolve()
        self._logs_dir = logs_dir
        self._probe_gateway = probe_gateway
        self._policy = policy or self._load_policy_safe()

    def _load_policy_safe(self) -> tool_policy.ToolPolicy:
        policy_file = self._repo_root / "gateway" / "tool_policy.json"
        if policy_file.is_file():
            try:
                return tool_policy.load_policy(policy_file)
            except Exception:
                pass
        return tool_policy.ToolPolicy([])

    @property
    def tool_names(self) -> list[str]:
        return ["probe_health", "list_logs", "read_log_tail", "load_skill", "read_file", "run_shell"]

    def schemas(self, names: list[str] | None = None) -> list[dict[str, Any]]:
        allowed = set(names or self.tool_names)
        all_schemas = [
            {
                "type": "function",
                "function": {
                    "name": "probe_health",
                    "description": "Опросить GET /health шлюза и проверить proof-of-life критического контура.",
                    "parameters": {"type": "object", "properties": {}, "required": []},
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "list_logs",
                    "description": "Список доступных .log файлов в каталоге logs/.",
                    "parameters": {"type": "object", "properties": {}, "required": []},
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "read_log_tail",
                    "description": "Прочитать последние N строк лога компонента (с маскировкой секретов).",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string", "description": "Имя лога (например gateway, stand_watch)"},
                            "lines": {"type": "integer", "description": "Количество строк (1..500)", "default": 80},
                        },
                        "required": ["name"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "load_skill",
                    "description": "Прочитать скилл из .agents/skills/<name>/SKILL.md (например self-recovery).",
                    "parameters": {
                        "type": "object",
                        "properties": {"name": {"type": "string", "description": "Имя скилла"}},
                        "required": ["name"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "read_file",
                    "description": "Прочитать текстовый файл внутри репозитория (кроме data/secrets/).",
                    "parameters": {
                        "type": "object",
                        "properties": {"path": {"type": "string", "description": "Относительный путь от корня репо"}},
                        "required": ["path"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "run_shell",
                    "description": "Выполнить локальную shell-команду диагностики или подъёма служб (под гардами).",
                    "parameters": {
                        "type": "object",
                        "properties": {"command": {"type": "string", "description": "Команда оболочки"}},
                        "required": ["command"],
                    },
                },
            },
        ]
        return [s for s in all_schemas if s["function"]["name"] in allowed]

    async def call(self, name: str, args: dict[str, Any]) -> str:
        if name == "probe_health":
            gw = await asyncio.to_thread(self._probe_gateway)
            proof = evaluate_proof_of_life(gw)
            return json.dumps(
                {
                    "all_green": proof.all_green,
                    "reason": proof.reason,
                    "down_components": list(proof.down_components),
                    "non_critical_down": list(proof.non_critical_down),
                    "gateway_health": gw,
                },
                ensure_ascii=False,
            )

        if name == "list_logs":
            return json.dumps({"logs": log_tail.list_logs(self._logs_dir)}, ensure_ascii=False)

        if name == "read_log_tail":
            log_name = str(args.get("name") or "")
            lines = int(args.get("lines") or 80)
            try:
                text = log_tail.read_log_tail(log_name, logs_dir=self._logs_dir, lines=lines, mask_secrets=True)
            except ValueError as e:
                return f"Ошибка: {e}"
            return text if text is not None else f"Лог {log_name!r} не найден"

        if name == "load_skill":
            raw_name = str(args.get("name") or "").strip()
            if not raw_name or "/" in raw_name or "\\" in raw_name or ".." in raw_name:
                return f"Ошибка: недопустимое имя скилла {raw_name!r}"
            skill_path = (self._repo_root / ".agents" / "skills" / raw_name / "SKILL.md").resolve()
            try:
                skill_path.relative_to(self._repo_root)
            except ValueError:
                return "Ошибка: выход за пределы репозитория"
            if not skill_path.is_file():
                return f"Скилл {raw_name!r} не найден"
            return skill_path.read_text(encoding="utf-8", errors="replace")[:MAX_FILE_READ_CHARS]

        if name == "read_file":
            rel = str(args.get("path") or "").strip()
            if not rel:
                return "Ошибка: не указан path"
            target = (self._repo_root / rel).resolve()
            try:
                rel_norm = target.relative_to(self._repo_root).as_posix()
            except ValueError:
                return "Ошибка: выход за пределы репозитория запрещён"
            if rel_norm.startswith("data/secrets") or rel_norm.endswith(".env"):
                return "Ошибка: доступ к секретам запрещён"
            if not target.is_file():
                return f"Файл {rel!r} не найден"
            raw = target.read_text(encoding="utf-8", errors="replace")[:MAX_FILE_READ_CHARS]
            return log_tail.scrub_log_text(raw)

        if name == "run_shell":
            cmd = str(args.get("command") or "").strip()
            if not cmd:
                return "Ошибка: пустая команда"
            # Неотключаемые гарды: паттерны + tool_policy (ADR-030).
            if _is_dangerous_cmd(cmd):
                return f"Заблокировано гардом: опасная команда {cmd!r}"
            decision = self._policy.decide("mcp_call", {"tool": "run_command", "args": {"command": cmd}})
            if decision == tool_policy.DENY:
                return f"Заблокировано tool_policy: {cmd!r}"
            return await asyncio.to_thread(self._exec_shell, cmd)

        return f"Неизвестный инструмент: {name}"

    def _exec_shell(self, cmd: str) -> str:
        try:
            proc = subprocess.run(
                cmd,
                shell=True,
                cwd=str(self._repo_root),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=SHELL_TIMEOUT_S,
                check=False,
            )
            combined = ((proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")).strip()
            return log_tail.scrub_log_text(f"exit={proc.returncode}\n{combined[:8192]}")
        except subprocess.TimeoutExpired:
            return f"Ошибка: команда превысила таймаут {SHELL_TIMEOUT_S} с"
        except OSError as e:
            return f"Ошибка запуска команды: {e}"

    def build_deps(self, *, llm_client_mod: Any = None) -> agent_loop.AgentLoopDeps:
        impl = {name: (lambda args, _n=name: self.call(_n, args)) for name in self.tool_names}

        async def _guard_syntax(tool_name: str, args: dict) -> bool:
            if tool_name == "run_shell" and _is_dangerous_cmd(str(args.get("command") or "")):
                return False
            return True

        async def _guard_tool(tool_name: str, args: dict, cfg: dict) -> bool:
            return await _guard_syntax(tool_name, args)

        return agent_loop.AgentLoopDeps(
            llm_client=llm_client_mod or llm_client,
            event_bus=_NullEventBus(),
            tool_impl=impl,
            build_tools_schema=self.schemas,
            provider_transform=provider_transform,
            guard_syntax_check=_guard_syntax,
            guard_tool_check=_guard_tool,
            dangerous_patterns=list(guard_patterns.DANGEROUS_PATTERNS),
            high_risk_tools=set(),
            parse_channel_format=lambda text: tool_text_parse.parse_channel_format(
                text, {n: [] for n in self.tool_names}
            ),
            strip_thinking=text_utils.strip_thinking,
            worker_last_answer_var=_RECOVERY_ANSWER_VAR,
            tool_policy=self._policy.decide,
            linger_tools=frozenset({"load_skill"}),
        )


async def run_recovery_agent_async(
    mission: RecoveryMission,
    *,
    state_dir: Path = bus_health.BUS_DIR,
    repo_root: Path = REPO_ROOT,
    logs_dir: Path = log_tail.LOGS_DIR,
    probe_gateway: Callable[[], dict[str, Any] | None] = probe_gateway_health_http,
    llm_config: dict[str, Any] | None = None,
    llm_client_mod: Any = None,
    max_turns: int = DEFAULT_MAX_TURNS,
    window_chars: int = DEFAULT_WINDOW_CHARS,
) -> str:
    """Выполнить многошаговую миссию восстановления через `agent_loop` с независимой JSONL-памятью."""
    cfg = llm_config if llm_config is not None else await llm_router.get_llm("task")
    if not cfg:
        raise RuntimeError("нет доступной LLM для автономного восстановления")

    store = RecoverySessionStore(state_dir, mission.incident_id, max_chars=window_chars)
    inbox = CortexInboxBuffer(state_dir)
    board = WorkingBoard.load(state_dir / "cortex-board.json")
    pinned_text = board.render_pinned()
    blobs_text = board.render_blobs()
    system_text = f"{RECOVERY_SYSTEM_PROMPT}\n\n{pinned_text}" if pinned_text else RECOVERY_SYSTEM_PROMPT
    history = store.load()
    if history and history[0].get("role") == "system":
        history = [{"role": "system", "content": system_text}] + history[1:]
    else:
        history = [{"role": "system", "content": system_text}] + history

    merged_prompt = inbox.drain_with_pulse(build_wake_prompt(mission))
    if blobs_text:
        merged_prompt = f"<working_board>\n{blobs_text}\n</working_board>\n\n{merged_prompt}"
    user_msg = {"role": "user", "content": merged_prompt}
    messages = trim_sliding_window(history + [user_msg], window_chars)
    before_len = len(messages)

    toolbox = RecoveryToolbox(repo_root=repo_root, logs_dir=logs_dir, probe_gateway=probe_gateway)
    deps = toolbox.build_deps(llm_client_mod=llm_client_mod)

    final_text, _tools_used = await agent_loop.run_agent_loop(
        deps,
        messages,
        cfg,
        toolbox.tool_names,
        max_turns=max_turns,
        session_id=f"recovery:{mission.incident_id}",
    )

    # Сохраняем в JSONL входной триггер + весь ход размышлений/tool_calls/ответов модели.
    new_entries = [user_msg] + messages[before_len:]
    if final_text and (not new_entries or new_entries[-1].get("role") != "assistant"):
        new_entries.append({"role": "assistant", "content": final_text})
    store.append(new_entries)
    return text_utils.strip_thinking(final_text or "").strip() or "done"


def run_recovery_agent(mission: RecoveryMission, **kwargs: Any) -> str:
    """Синхронная обёртка для вызова из `SupervisorRunner._execute_mission`."""
    return asyncio.run(run_recovery_agent_async(mission, **kwargs))
