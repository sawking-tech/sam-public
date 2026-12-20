"""Компрессия истории сессии (SAM-36).

Скользящее окно забывания с каскадной агрегацией. Логика отделена
от agent.py — вызывается с явными зависимостями (repos + LLM caller +
event emitter), легко тестируется через mongomock + mock LLM.

Модель забывания:
  сырое сообщение → sessions
                  → (за окном keep) → SUMMARIZE → level-1 summary
                  → (level-1 ≥ limit) → MERGE → level-2 summary
                  → перед удалением → sessions_archive (никогда не теряем)

См. подробности в docs/architecture.md.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import math
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Awaitable, Callable, Protocol

from memory.segments import parse_index_selector, split_semantic_blocks
from memory.semantic_compression import (
    ChunkItem,
    ConservationViolationError,
    SemanticPool,
    build_narrow_merge_message,
    build_tail_analysis_message,
    parse_and_build_pool,
    parse_narrow_block,
    plan_from_pool,
    select_fallback_slice,
    select_from_pool,
)

from . import token_usage
from .env import env_float, env_int
from .event_bus import LINGER
from .repos.session_repo import SUMMARY_CHANNEL, THOUGHTS_CHANNEL
from .runner import LINGER_TURNS, linger_skill_key, linger_turn_weight
from .speech_meta import strip_meta
from .spoken_history import strip_fate_mark

# ─── Матрица бакетов (B0 -> B1 -> B2 -> B3) и плавающее окно ────────────────

HISTORY_LIMIT = env_int("SAM_HISTORY_LIMIT", 60)
B3_MAX_MSGS = env_int("SAM_COMPRESS_B3_MAX", 8)
B0_SHARE_PCT = env_int("SAM_COMPRESS_B0_PCT", 20)
B1_MID_RATIO = env_float("SAM_COMPRESS_B1_RATIO", 0.65)
EVICT_PCT = env_int("SAM_COMPRESS_EVICT_PCT", 60)

B0_TOKENS_PER_SLOT = env_int("SAM_COMPRESS_B0_TOKENS_PER_MSG", 200)
B1_TOKENS_PER_SLOT = env_int("SAM_COMPRESS_B1_TOKENS_PER_MSG", 165)
B2_TOKENS_PER_SLOT = env_int("SAM_COMPRESS_B2_TOKENS_PER_MSG", 215)
B3_BASE_TOKENS = env_int("SAM_COMPRESS_B3_TOKENS", 2500)

COMPRESS_BLOCK_MAX_LINES = env_int("SAM_COMPRESS_BLOCK_MAX_LINES", 12)
COMPRESS_BLOCK_MAX_CHARS = env_int("SAM_COMPRESS_BLOCK_MAX_CHARS", 500)
BLOCK_OMITTED_ONE = "[… опущено как неважное; оригинал в архиве]"
BLOCK_OMITTED_MANY = "[… опущено как неважное ({n} бл.); оригинал в архиве]"
_BLOCK_OMITTED_RE = re.compile(
    r"^(?:"
    + re.escape(BLOCK_OMITTED_ONE)
    + r"|"
    + re.escape(BLOCK_OMITTED_MANY).replace(r"\{n\}", r"\d+")
    + r")$"
)
BLOCK_CUT_INTO = "блоки вырезаны в {msg_id}"

GROUP_MIN = 2
GROUP_MAX = 4
DEFAULT_GROUP_SIZE = 3
SUMMARY_FETCH_CAP = 500
PROTECTED_SUMMARY_MIN_FLOOR = 3
PROTECTED_BUCKET_MIN_LEVEL = 2
DEFAULT_LEGACY_IGNORE_CONFIDENCE = 0.50
IGNORE_CONFIDENCE_THRESHOLDS: dict[int, float] = {
    0: 0.50,
    1: 0.70,
    2: 0.85,
    3: 0.92,
}
IGNORED_OFFTOPIC = "оффтоп/неважное при сжатии"
# Пропускает короткие филлеры/оффтоп вроде «ага» или «Оффтоп_2 ага, просто мимо прохожу» (33 зн.), но защищает критику и команды.
USER_IGNORE_MAX_CHARS = env_int("SAM_COMPRESS_USER_IGNORE_MAX_CHARS", 40)

COMPRESS_KEEP = 20
COMPRESS_CHUNK = 4
SUMMARY_CEILING = env_int("SAM_COMPRESS_SUMMARY_CEILING", 4)
MERGE_BACKGROUND = env_int("SAM_COMPRESS_MERGE_BACKGROUND", 3)
MERGED_INTO = "слита в сводку {msg_id}"
REPEATS = "повторяет сводку {msg_id}"
RANGE_SEP = " – "
TIME_RANGE_SEP = " - "
MERGE_SEP = "\n---\n"
TALK = "talk"
THOUGHT_KEEP_TOKENS = env_int("SAM_COMPRESS_THOUGHT_KEEP_TOKENS", 150)
THOUGHT_KEEP_MAX = env_int("SAM_COMPRESS_THOUGHT_KEEP_MAX", 6)
TOOL_ARG_BRIEF_CHARS = 160
TOOL_ARG_PRIORITY_KEYS = ("component", "name", "task", "description", "query", "command", "session", "path", "url", "text")
THOUGHT_CEILING = env_int("SAM_COMPRESS_THOUGHT_CEILING", 2)
REDUNDANT_MEMORY_THOUGHT_TOOLS = frozenset({"remember", "update_memory", "list_memories", "forget"})

CHARS_PER_TOKEN = env_float("SAM_CHARS_PER_TOKEN", 3.3)
KEEP_TOKENS = env_int("SAM_COMPRESS_KEEP_TOKENS", 600)
CHUNK_TOKENS = env_int("SAM_COMPRESS_CHUNK_TOKENS", 250)
KEEP_MIN = 2
CEILING_MSGS = env_int("SAM_COMPRESS_CEILING", HISTORY_LIMIT)
CHUNK_MAX_TOKENS = env_int("SAM_COMPRESS_CHUNK_MAX_TOKENS", 1500)
CEILING_TOKENS = env_int("SAM_COMPRESS_CEILING_TOKENS", KEEP_TOKENS + CHUNK_MAX_TOKENS)
IDLE_WAIT_MAX_S = env_float("SAM_COMPRESS_IDLE_MAX_S", 300.0)
FAIL_RETRY_S = env_float("SAM_COMPRESS_FAIL_RETRY_S", 120.0)
PROGRESS_EVENT = "compression_progress"
STAGE_CHUNK, STAGE_MERGE = "chunk", "merge"
DEDUP_THRESHOLD = 0.75
DEDUP_MIN_LEN = 15


@dataclass(frozen=True)
class BucketSpec:
    """Параметры одного бакета в матрице сжатия: уровень, лимит сообщений, токен-квота и доля сброса."""

    level: int
    max_msgs: int
    max_tokens: int
    evict_pct: int = EVICT_PCT


# ─── State (по сессии) ─────────────────────────────────────────────────────────

_compress_hashes: dict[str, str] = {}    # session_id → hash последнего сжатия
_compress_in_progress: set[str] = set()  # защита от параллельных запусков
_failed_at: dict[str, float] = {}        # session_id → time.monotonic() последнего сбоя фонового сжатия
_semantic_pools: dict[str, SemanticPool] = {}  # session_id → кэшированный пул семантических заготовок (#104)


def get_semantic_pool(session_id: str) -> SemanticPool | None:
    """Вернуть текущий кэшированный пул семантической компрессии сессии."""
    return _semantic_pools.get(session_id)


def clear_semantic_pool(session_id: str) -> None:
    """Очистить кэшированный пул семантической компрессии сессии."""
    _semantic_pools.pop(session_id, None)


# ─── Protocols (тип-документация зависимостей) ─────────────────────────────────

class SessionRepoProtocol(Protocol):
    def get_all_for_compression(self, session_id: str) -> list[dict]: ...
    def active_summaries(self, session_id: str, channel: str | None = None) -> list[dict]: ...
    def insert_summary(self, doc: dict): ...
    def hide_ids(self, ids, reason: str) -> int: ...
    def extend_summary(self, summary_id, time_to: str, time_range: str,
                       ts_to: str | None = None, source_msgs: int | None = None) -> None: ...
    def upsert_summary(self, msg_id, summary: str, time_from: str, time_to: str,
                       time_range: str, compression_level: int = 1,
                       channel: str | None = None, ts_from: str = "",
                       ts_to: str = "", source_msgs: int = 0) -> None: ...
    def delete_by_ids(self, ids) -> int: ...


class ArchiveRepoProtocol(Protocol):
    def archive_messages(self, session_id: str, messages, reason: str) -> int: ...


class MetaRepoProtocol(Protocol):
    def delete(self, session_id: str) -> None: ...


# Type для функции вызова LLM (avoidance circular import)
LLMSummarizer = Callable[[list, dict, str], Awaitable[str]]
"""(messages_for_llm, llm_config, prior_context) → summary_text"""

EventEmitter = Callable[[str, dict], None]
"""(event_type, data) — например event_bus.emit"""

LLMConfigGetter = Callable[[], Awaitable[dict | None]]
"""() → конфиг модели сводки или None, если поставщиков нет"""

LLMMerger = Callable[[list[str], dict, str], Awaitable[str]]
"""(тексты группы сводок, llm_config, фон - предшествующие сводки) → сводка группы или SKIP"""

BufferPlanner = Callable[[list[dict], int, int, dict], Awaitable[dict | None]]
"""(выталкиваемые записи, уровень источника, уровень назначения, llm_config) → {'ignore': [...], 'groups': [[...]]} | None"""

LocalCompactor = Callable[[list[dict], BucketSpec, int, dict], Awaitable[dict | None]]
"""(записи переполненного бакета Bl, спецификация бакета, потолок слота в токенах, llm_config) → локальный план | None"""


class CompressionStatus(Protocol):
    """Кто следит за фоновым сжатием (SAM-97): ждёт паузы, идёт, закончилось с ошибкой или без."""
    def waiting(self, session_id: str) -> None: ...
    def started(self, session_id: str) -> None: ...
    def finished(self, session_id: str, error: str | None) -> None: ...


# ─── Helpers ───────────────────────────────────────────────────────────────────

def _parse_dt(ts) -> datetime | None:
    """Преобразовать datetime или ISO-строку к naive datetime (None если невалидно)."""
    if ts is None:
        return None
    if isinstance(ts, datetime):
        return ts.replace(tzinfo=None) if ts.tzinfo else ts
    if isinstance(ts, str):
        raw = ts.strip()
        if not raw:
            return None
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            return dt.replace(tzinfo=None) if dt.tzinfo else dt
        except ValueError:
            return None
    return None


def _iso_ts(ts) -> str:
    """ISO-метка времени без микросекунд для хранения ts_from/ts_to."""
    dt = _parse_dt(ts)
    return dt.isoformat(timespec="seconds") if dt is not None else ""


def format_time_range(ts_start, ts_end) -> str:
    """Человекочитаемый диапазон с датами: 'YYYY-MM-DD HH:MM - HH:MM' или 'YYYY-MM-DD HH:MM - YYYY-MM-DD HH:MM'."""
    dt1, dt2 = _parse_dt(ts_start), _parse_dt(ts_end)
    if dt1 is None or dt2 is None:
        return ""
    if dt1.date() == dt2.date():
        return f"{dt1.strftime('%Y-%m-%d %H:%M')}{TIME_RANGE_SEP}{dt2.strftime('%H:%M')}"
    return f"{dt1.strftime('%Y-%m-%d %H:%M')}{TIME_RANGE_SEP}{dt2.strftime('%Y-%m-%d %H:%M')}"


def _fmt_ts(ts, fmt: str = "%H:%M:%S") -> str:
    dt = _parse_dt(ts)
    return dt.strftime(fmt) if dt is not None else "?"


FIRST_LINE_CHARS = 80   # метка прочитанного скилла в пересказе: имя и первая строка, не тело


def _first_line(text) -> str:
    return next((ln.strip() for ln in (text or "").splitlines() if ln.strip()), "")[:FIRST_LINE_CHARS]


def channel_of(m: dict) -> str:
    """Канал записи: фраза человека и ответ SAM с произнесённым текстом - разговор; ответ из одних неозвученных
    блоков, вызов инструмента и его итог - мысли (SAM-227). Канал выводится из записи, отдельного поля нет."""
    if m.get("role") == "user":
        return TALK
    if m.get("role") == "assistant" and not m.get("tool_calls"):
        return TALK if strip_meta(strip_fate_mark(m.get("content") or "")).strip() else THOUGHTS_CHANNEL
    return THOUGHTS_CHANNEL


def has_talk(chunk: list[dict]) -> bool:
    """В куске есть реплика человека или произнесённый текст SAM (канал разговора, channel_of) с непустым текстом."""
    return any(channel_of(m) == TALK and strip_fate_mark(m.get("content") or "").strip() for m in chunk)


def _linger_alive(messages: list[dict], i: int, turns: int = LINGER_TURNS) -> bool:
    """Тело скилла ещё живо в контексте хода (runner.lingering): после него < turns ходов (и talk-сводок) и нет свежего дубля."""
    cur = messages[i]
    if not cur.get(LINGER):
        return False
    tail = messages[i + 1:]
    if sum(linger_turn_weight(m) for m in tail) >= turns:
        return False
    key = linger_skill_key(cur)
    return not any(m.get(LINGER) and linger_skill_key(m) == key for m in tail)


def _brief_tool_args(args: dict | None, max_chars: int = TOOL_ARG_BRIEF_CHARS) -> str:
    """Компактная выжимка аргументов tool_call в одну строку для суммаризатора мыслей."""
    if not isinstance(args, dict) or not args:
        return ""
    ordered = [k for k in TOOL_ARG_PRIORITY_KEYS if k in args] + [k for k in args if k not in TOOL_ARG_PRIORITY_KEYS]
    parts: list[str] = []
    for k in ordered:
        v = args.get(k)
        if v in (None, "", [], {}):
            continue
        val = re.sub(r"\s+", " ", str(v)).strip()
        if val:
            parts.append(f"{k}={val}")
    text = ", ".join(parts)
    if len(text) <= max_chars:
        return text
    return text[: max(1, max_chars - 1)].rstrip() + "…"


def _to_llm_msg(m: dict) -> dict:
    """Преобразовать MongoDB-документ в формат для LLM-prompt."""
    if m.get("role") == "tool_call":
        name = m.get("tool_name", "")
        brief = _brief_tool_args(m.get("tool_args"))
        return {"role": "assistant", "content": f"[вызов: {name}({brief})]" if brief else f"[вызов: {name}]"}
    if m.get("role") == "assistant" and m.get("tool_calls"):
        names = ", ".join(tc["function"]["name"] for tc in m["tool_calls"])
        return {"role": "assistant", "content": f"[вызов инструментов: {names}]"}
    if m.get("role") == "tool" and m.get("linger"):
        # тело скилла в пересказ не идёт: он теряет точные шаги; нужно снова - load_skill
        return {"role": "user", "content": f"[прочитан {m.get('tool_name', '')}: {_first_line(m.get('content'))}]"}
    if m.get("role") == "tool":
        return {"role": "user", "content": f"[результат: {(m.get('content') or '')[:200]}]"}
    return {"role": m.get("role", "user"), "content": strip_fate_mark(m.get("content") or "")}


def message_blocks(
    m: dict,
    max_lines: int = COMPRESS_BLOCK_MAX_LINES,
    max_chars: int = COMPRESS_BLOCK_MAX_CHARS,
) -> list[str]:
    """Смысловые блоки записи для показа планировщику и точечного вырезания в ignore_blocks."""
    text = (m.get("content") or "") if m.get("role") == "summary" else _to_llm_msg(m)["content"]
    return split_semantic_blocks(text, max_lines=max_lines, max_chars=max_chars)


def _is_omitted_placeholder(block: str) -> bool:
    return bool(_BLOCK_OMITTED_RE.match(block.strip()))


def strip_ignored_blocks(
    doc: dict,
    drop_indices: list[int],
    max_lines: int = COMPRESS_BLOCK_MAX_LINES,
    max_chars: int = COMPRESS_BLOCK_MAX_CHARS,
) -> dict | None:
    """Вырезает указанные блоки и подставляет компактный плейсхолдер без потери смысла; None если не осталось содержательных блоков."""
    blocks = message_blocks(doc, max_lines=max_lines, max_chars=max_chars)
    if not blocks:
        return None
    drop_set = {i for i in drop_indices if 0 <= i < len(blocks)}
    if not drop_set:
        return doc
    if len(drop_set) >= len(blocks):
        return None
    if not any(i not in drop_set and not _is_omitted_placeholder(blk) for i, blk in enumerate(blocks)):
        return None
    parts: list[str] = []
    run = 0
    for i, blk in enumerate(blocks):
        if i in drop_set:
            run += 1
            continue
        if run > 0:
            parts.append(BLOCK_OMITTED_ONE if run == 1 else BLOCK_OMITTED_MANY.format(n=run))
            run = 0
        parts.append(blk)
    if run > 0:
        parts.append(BLOCK_OMITTED_ONE if run == 1 else BLOCK_OMITTED_MANY.format(n=run))
    return {**doc, "content": "\n\n".join(parts)}


# ─── Окно сырых сообщений в токенах ────────────────────────────────────────────

def message_tokens(m: dict, chars_per_token: float = CHARS_PER_TOKEN) -> int:
    """Токены сообщения по символам того, что видит модель сжатия."""
    return max(1, round(len(_to_llm_msg(m)["content"]) / chars_per_token))


def split_raw_window(messages: list[dict], keep_tokens: int = KEEP_TOKENS, keep_max: int = COMPRESS_KEEP,
                     keep_min: int = KEEP_MIN, count=message_tokens,
                     thought_tokens: int = THOUGHT_KEEP_TOKENS,
                     thought_max: int = THOUGHT_KEEP_MAX) -> tuple[list[dict], list[dict]]:
    """(за окном, окно), порядок сохранён. У каждого канала своё окно от конца с приоритетом разговора (SAM-227):
    разговор - последние реплики в пределах keep_tokens (<= keep_max, >= keep_min); мысли - не больше
    thought_max и остатка от keep_max, в пределах thought_tokens. Живые linger-скиллы держатся сверх бюджета."""
    kept: set[int] = set()
    talk_count, talk_used, talk_open = 0, 0, True
    for i in range(len(messages) - 1, -1, -1):
        m = messages[i]
        if channel_of(m) != TALK:
            continue
        tokens = count(m)
        if talk_open and not (talk_count >= keep_max or (talk_count >= keep_min and talk_used + tokens > keep_tokens)):
            kept.add(i)
            talk_count, talk_used = talk_count + 1, talk_used + tokens
        else:
            talk_open = False

    thought_slots = min(max(0, thought_max), max(0, keep_max - talk_count))
    thought_count, thought_used, thought_open = 0, 0, True
    for i in range(len(messages) - 1, -1, -1):
        m = messages[i]
        if channel_of(m) == TALK:
            continue
        if _linger_alive(messages, i):
            kept.add(i)   # живое тело скилла сжимать нельзя: ход читает его целиком (runner.lingering)
        else:
            tokens = count(m)
            if thought_open and thought_count < thought_slots and thought_used + tokens <= thought_tokens:
                kept.add(i)
                thought_count, thought_used = thought_count + 1, thought_used + tokens
            else:
                thought_open = False
    return ([m for i, m in enumerate(messages) if i not in kept], [m for i, m in enumerate(messages) if i in kept])


def _enforce_ceiling_window(older: list[dict], window: list[dict], ceiling_msgs: int = CEILING_MSGS,
                            keep_max: int = COMPRESS_KEEP, keep_min: int = KEEP_MIN) -> tuple[list[dict], list[dict]]:
    """На потолке (например при россыпи linger-скиллов) гарантированно сдвигает старую часть окна в older,
    сохраняя минимум keep_min последних реплик talk и оставляя в окне строго меньше ceiling_msgs."""
    target_window = min(keep_max, max(keep_min, ceiling_msgs - 1))
    if len(window) <= target_window:
        return older, window
    talk_indices = [i for i, m in enumerate(window) if channel_of(m) == TALK]
    protected = set(talk_indices[-keep_min:]) if keep_min > 0 else set()
    need_drop = len(window) - target_window
    dropped_indices: set[int] = set()
    for i in range(len(window)):
        if need_drop <= 0:
            break
        if i in protected:
            continue
        dropped_indices.add(i)
        need_drop -= 1
    if not dropped_indices:
        return older, window
    extra_older = [m for i, m in enumerate(window) if i in dropped_indices]
    new_window = [m for i, m in enumerate(window) if i not in dropped_indices]
    # Восстанавливаем исходный хронологический порядок older + extra_older
    return older + extra_older, new_window


def parse_bucket_matrix(spec_str: str) -> tuple[BucketSpec, ...]:
    """Разбирает строку матрицы 'msgs:tokens[,msgs:tokens...]' (опц. ':evict_pct') в tuple[BucketSpec]."""
    raw = (spec_str or "").strip()
    if not raw:
        raise ValueError("Пустая спецификация матрицы бакетов")
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    if len(parts) < 2:
        raise ValueError(f"Нужно минимум 2 бакета, получено: {len(parts)}")
    out: list[BucketSpec] = []
    for lvl, part in enumerate(parts):
        nums = [x.strip() for x in part.split(":")]
        if len(nums) not in (2, 3):
            raise ValueError(f"Неверный формат бакета #{lvl}: {part!r} (ждали msgs:tokens[:evict_pct])")
        max_msgs = int(nums[0])
        max_tokens = int(nums[1])
        evict_pct = int(nums[2]) if len(nums) == 3 else EVICT_PCT
        if max_msgs < 1 or max_tokens < 50 or not (10 <= evict_pct <= 90):
            raise ValueError(f"Недопустимые квоты бакета #{lvl}: {part!r}")
        out.append(BucketSpec(level=lvl, max_msgs=max_msgs, max_tokens=max_tokens, evict_pct=evict_pct))
    return tuple(out)


def build_bucket_matrix(
    limit: int = HISTORY_LIMIT,
    b3_max: int = B3_MAX_MSGS,
    b0_pct: int = B0_SHARE_PCT,
    evict_pct: int = EVICT_PCT,
    raw_spec: str | None = None,
) -> tuple[BucketSpec, ...]:
    """Строит матрицу бакетов B0..B3 под заданный лимит треда L (30/100/500/1000) или из SAM_COMPRESS_BUCKETS."""
    env_spec = raw_spec if raw_spec is not None else os.getenv("SAM_COMPRESS_BUCKETS", "").strip()
    if env_spec and (raw_spec is not None or limit == HISTORY_LIMIT):
        try:
            return parse_bucket_matrix(env_spec)
        except ValueError as e:
            print(f"[Compress] SAM_COMPRESS_BUCKETS={env_spec!r} проигнорирована ({e}); беру расчёт по L={limit}")

    eff_limit = max(6, int(limit))
    b3 = min(max(1, int(b3_max)), max(1, eff_limit // 6))
    b0 = max(KEEP_MIN, round(eff_limit * int(b0_pct) / 100))
    if b0 + b3 >= eff_limit - 1:
        b0 = max(KEEP_MIN, eff_limit - b3 - 2)
    mid = max(2, eff_limit - b0 - b3)
    b1 = max(1, round(mid * B1_MID_RATIO))
    b2 = max(1, mid - b1)
    # Выравниваем b1, чтобы сумма слотов B0+B1+B2+B3 строго равнялась eff_limit
    delta = eff_limit - (b0 + b1 + b2 + b3)
    b1 = max(1, b1 + delta)
    ev = min(90, max(10, int(evict_pct)))
    b3_tokens = min(5000, max(B3_BASE_TOKENS, B3_BASE_TOKENS + max(0, eff_limit - 30) * 3))
    return (
        BucketSpec(0, b0, b0 * B0_TOKENS_PER_SLOT, ev),
        BucketSpec(1, b1, b1 * B1_TOKENS_PER_SLOT, ev),
        BucketSpec(2, b2, b2 * B2_TOKENS_PER_SLOT, ev),
        BucketSpec(3, b3, b3_tokens, ev),
    )


def live_bucket_settings() -> dict[str, int]:
    """Текущие runtime-настройки контекста и бакетов из SelfConfig (применяются без рестарта)."""
    from .self_config import get_instance

    cfg = get_instance()
    return {
        "context_history_limit": int(cfg.get("context_history_limit", HISTORY_LIMIT)),
        "context_window_tokens": int(cfg.get("context_window_tokens", 64000)),
        "context_keep_recent": int(cfg.get("context_keep_recent", 6)),
        "context_b0_pct": int(cfg.get("context_b0_pct", B0_SHARE_PCT)),
        "context_b3_max": int(cfg.get("context_b3_max", B3_MAX_MSGS)),
        "context_evict_pct": int(cfg.get("context_evict_pct", EVICT_PCT)),
        "context_trail_depth": int(cfg.get("context_trail_depth", 10)),
    }


def live_bucket_matrix() -> tuple[BucketSpec, ...]:
    """Матрица бакетов B0..B3 по актуальным значениям SelfConfig."""
    s = live_bucket_settings()
    return build_bucket_matrix(
        limit=s["context_history_limit"],
        b3_max=s["context_b3_max"],
        b0_pct=s["context_b0_pct"],
        evict_pct=s["context_evict_pct"],
    )


def bucket_level_of(doc: dict, max_level: int = 3) -> int:
    """Уровень бакета записи: 0 = сырые сообщения, 1..max_level = сводки по compression_level."""
    if doc.get("role") != "summary":
        return 0
    return min(max_level, max(1, int(doc.get("compression_level") or 1)))


def partition_buckets(messages: list[dict], buckets: tuple[BucketSpec, ...] | None = None) -> dict[int, list[dict]]:
    """Раскладывает видимые записи по бакетам B0..BN-1, сохраняя хронологический порядок внутри бакета."""
    specs = buckets or build_bucket_matrix()
    max_lvl = specs[-1].level
    parts: dict[int, list[dict]] = {s.level: [] for s in specs}
    for m in messages:
        parts[bucket_level_of(m, max_lvl)].append(m)
    return parts


def _b0_cold_quota(b0_spec: BucketSpec, upper_msgs: int, specs: tuple[BucketSpec, ...]) -> tuple[int, int]:
    """До появления первых сводок B0 занимает весь свободный бюджет треда L; после прогрева — свою квоту."""
    if upper_msgs > 0:
        return b0_spec.max_msgs, b0_spec.max_tokens
    total_limit = sum(s.max_msgs for s in specs)
    total_tokens = sum(s.max_tokens for s in specs)
    eff_msgs = max(b0_spec.max_msgs, total_limit)
    eff_tokens = max(b0_spec.max_tokens, min(eff_msgs * B0_TOKENS_PER_SLOT, total_tokens))
    return eff_msgs, eff_tokens


def bucket_stats(
    messages: list[dict],
    buckets: tuple[BucketSpec, ...] | None = None,
    count=message_tokens,
) -> list[dict]:
    """Статистика и флаг переполнения по каждому бакету матрицы."""
    specs = buckets or build_bucket_matrix()
    parts = partition_buckets(messages, specs)
    total_limit = sum(s.max_msgs for s in specs)
    upper_msgs = sum(len(parts[s.level]) for s in specs[1:])
    over_total = len(messages) > total_limit

    stats: list[dict] = []
    any_bucket_over = False
    for spec in specs:
        items = parts[spec.level]
        tok = sum(count(m) for m in items)
        if spec.level == 0:
            max_m, max_t = _b0_cold_quota(spec, upper_msgs, specs)
            is_over = (len(items) >= max_m or tok >= max_t) if upper_msgs == 0 else (len(items) > max_m or tok > max_t)
        else:
            max_m, max_t = spec.max_msgs, spec.max_tokens
            is_over = len(items) > max_m or tok > max_t
        if is_over:
            any_bucket_over = True
        stats.append({
            "level": spec.level,
            "msgs": len(items),
            "max_msgs": max_m,
            "tokens": tok,
            "max_tokens": max_t,
            "overflow": is_over,
        })

    # Предохранитель общего потолка L: если суммарно > L, а по отдельным бакетам переполнения нет, сжимаем самый нижний непустой
    if over_total and not any_bucket_over:
        for st in stats:
            min_left = KEEP_MIN if st["level"] == 0 else 1
            if st["msgs"] > min_left + 1:
                st["overflow"] = True
                break
    return stats


def bucket_overflow(
    messages: list[dict],
    buckets: tuple[BucketSpec, ...] | None = None,
    count=message_tokens,
) -> dict[int, bool]:
    """Карта {level: bool} — какие бакеты сейчас превысили квоту сообщений/токенов или общий потолок."""
    return {st["level"]: bool(st["overflow"]) for st in bucket_stats(messages, buckets, count=count)}


def format_bucket_brief(messages: list[dict], buckets: tuple[BucketSpec, ...] | None = None) -> str:
    """Короткая одна строка раскладки бакетов B0..B3 и общего лимита L."""
    specs = buckets or build_bucket_matrix()
    stats = bucket_stats(messages, specs)
    parts = [f"B{st['level']} {st['msgs']}/{st['max_msgs']}" for st in stats]
    return f"{' · '.join(parts)}, всего {len(messages)}/{sum(s.max_msgs for s in specs)}"


def resolve_target_docs(
    all_msgs: list[dict],
    tokens: list[str],
    *,
    min_prefix: int = 4,
) -> tuple[list[dict], str | None]:
    """Находит записи по msg_id, _id или уникальному префиксу >= min_prefix в хронологическом порядке."""
    if not tokens:
        return [], "Не передан ни один идентификатор записи"
    matched: list[dict] = []
    seen_keys: set[str] = set()
    for raw_tok in tokens:
        tok = str(raw_tok or "").strip()
        if not tok:
            continue
        exact = [m for m in all_msgs if str(m.get("msg_id") or "") == tok or str(m.get("_id") or "") == tok]
        if len(exact) == 1:
            doc = exact[0]
        elif len(exact) > 1:
            return [], f"Неоднозначный идентификатор {tok!r}: найдено {len(exact)} записей"
        elif len(tok) >= min_prefix:
            pref = [m for m in all_msgs if str(m.get("msg_id") or "").startswith(tok)]
            if not pref:
                pref = [m for m in all_msgs if str(m.get("_id") or "").startswith(tok)]
            if len(pref) == 1:
                doc = pref[0]
            elif len(pref) > 1:
                return [], f"Неоднозначный префикс msg_id {tok!r}: совпадений {len(pref)}"
            else:
                return [], f"Запись {tok!r} не найдена в треде"
        else:
            return [], f"Запись {tok!r} не найдена в треде"
        key = str(doc.get("_id") or doc.get("msg_id") or "")
        if key not in seen_keys:
            seen_keys.add(key)
            matched.append(doc)
    if not matched:
        return [], "Не передан ни один идентификатор записи"
    order = {str(m.get("_id") or m.get("msg_id") or i): i for i, m in enumerate(all_msgs)}
    matched.sort(key=lambda m: order.get(str(m.get("_id") or m.get("msg_id") or ""), 0))
    return matched, None


def split_evict_slice(
    items: list[dict],
    evict_pct: int = EVICT_PCT,
    keep_min: int = KEEP_MIN,
    count=message_tokens,
) -> tuple[list[dict], list[dict]]:
    """Отбирает старые evict_pct% (по токенам) для выталкивания в следующий бакет, сохраняя >= keep_min свежих.
    Снапит рваный шов: не разрывает пару (user->assistant или tool_call->tool) на границе среза."""
    max_evict = len(items) - keep_min
    if max_evict <= 0:
        return [], list(items)
    total_tok = sum(count(m) for m in items)
    target_tok = max(1, (total_tok * evict_pct + 99) // 100)
    min_evict = min(GROUP_MIN, max_evict)
    taken = 0
    tok = 0
    for i in range(max_evict):
        taken += 1
        tok += count(items[i])
        if taken >= min_evict and tok >= target_tok:
            break
    if 0 < taken < len(items):
        seam = (items[taken - 1].get("role"), items[taken].get("role"))
        if seam in (("user", "assistant"), ("tool_call", "tool")):
            if taken < max_evict:
                taken += 1
            elif taken > min_evict:
                taken -= 1
    return items[:taken], items[taken:]


def plan_groups_fallback(
    items: list[dict],
    target_size: int = DEFAULT_GROUP_SIZE,
    min_size: int = GROUP_MIN,
    max_size: int = GROUP_MAX,
    max_tokens: int = CHUNK_MAX_TOKENS,
    count=message_tokens,
) -> list[list[int]]:
    """Детерминированная нарезка индексов 0..N-1 на подряд идущие группы размером min_size..max_size."""
    n = len(items)
    if n == 0:
        return []
    if n == 1:
        return [[0]]
    groups: list[list[int]] = []
    cur: list[int] = []
    used = 0
    for i, m in enumerate(items):
        t = count(m)
        if cur and (len(cur) >= target_size or (len(cur) >= min_size and used + t > max_tokens)):
            groups.append(cur)
            cur, used = [], 0
        cur.append(i)
        used += t
    if cur:
        if groups and len(cur) < min_size:
            if len(groups[-1]) + len(cur) <= max_size:
                groups[-1].extend(cur)
            else:
                # Перебалансировка: например [3] + [1] -> [2] + [2]
                combined = groups[-1] + cur
                mid = len(combined) // 2
                groups[-1] = combined[:mid]
                groups.append(combined[mid:])
        else:
            groups.append(cur)
    return groups


@dataclass(frozen=True)
class SlicePlan:
    """Проверенный план обработки среза или переполненного бакета."""

    ignore: list[int]
    groups: list[list[int]]
    ignore_blocks: dict[int, list[int]] = field(default_factory=dict)
    defer: list[int] = field(default_factory=list)
    ignore_confidence: dict[int, float] = field(default_factory=dict)


def _summary_channel_key(doc: dict) -> str:
    return THOUGHTS_CHANNEL if doc.get(SUMMARY_CHANNEL) == THOUGHTS_CHANNEL else TALK


def order_thread_by_buckets(docs: list[dict], max_level: int | None = None) -> list[dict]:
    """Упорядочить записи треда строго по убыванию бакетов (B3 -> B2 -> B1 -> B0), сохраняя хронологию внутри бакета."""
    if len(docs) <= 1:
        return list(docs)
    eff_max = (
        max_level
        if max_level is not None
        else max(
            [
                3,
                *(
                    int(d.get("compression_level") or 0)
                    for d in docs
                    if isinstance(d, dict) and d.get("role") == "summary"
                ),
            ]
        )
    )
    return sorted(
        docs,
        key=lambda d: -bucket_level_of(d, eff_max) if isinstance(d, dict) else 0,
    )


def fetch_recent_with_summaries(session_repo, session_id: str, limit: int) -> list[dict]:
    """Выбрать сырой хвост до `limit` плюс активные сводки (`talk` и `thoughts`) отдельно от окна `limit`."""
    if session_repo is None:
        return []
    sum_cap = max(int(limit), SUMMARY_FETCH_CAP)
    fn = session_repo.get_recent
    supports_summary_kwargs = False
    try:
        params = inspect.signature(fn).parameters
        has_var_kw = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())
        supports_summary_kwargs = has_var_kw or ("summaries" in params and "thought_summaries" in params)
    except (TypeError, ValueError):
        supports_summary_kwargs = False
    if supports_summary_kwargs:
        return order_thread_by_buckets(list(fn(session_id, limit, summaries=sum_cap, thought_summaries=sum_cap)))
    return order_thread_by_buckets(list(fn(session_id, limit)))


def _parse_ignore_entry(entry: object, total: int) -> tuple[int, float] | None:
    """Разобрать элемент 'ignore': либо int (legacy confidence), либо {'idx': int, 'confidence': float}."""
    if isinstance(entry, int) and not isinstance(entry, bool):
        if not (0 <= entry < total):
            return None
        return entry, DEFAULT_LEGACY_IGNORE_CONFIDENCE
    if isinstance(entry, dict):
        idx = entry.get("idx")
        conf = entry.get("confidence")
        if not isinstance(idx, int) or isinstance(idx, bool) or not (0 <= idx < total):
            return None
        if isinstance(conf, bool) or not isinstance(conf, (int, float)):
            return None
        conf_f = float(conf)
        if not math.isfinite(conf_f) or not (0.0 <= conf_f <= 1.0):
            return None
        return idx, conf_f
    return None


def _parse_block_drop(idx: int, raw_val, n_blocks: int | None) -> list[int] | None:
    """Разбирает выбор подблоков для записи idx, терпимо убирая префикс 'idx.' вроде '1.1' или '1.0-1.2'."""
    prefix = f"{idx}."
    if isinstance(raw_val, str):
        norm = re.sub(rf"\b{re.escape(prefix)}(\d+)", r"\1", raw_val)
        return parse_index_selector(norm, n_blocks)
    if isinstance(raw_val, list):
        norm_list = []
        for item in raw_val:
            if isinstance(item, str) and item.strip().startswith(prefix):
                tail = item.strip()[len(prefix):]
                norm_list.append(int(tail) if tail.isdigit() else tail)
            else:
                norm_list.append(item)
        return parse_index_selector(norm_list, n_blocks)
    return parse_index_selector(raw_val, n_blocks)


def validate_ai_plan(
    raw_plan: dict | None,
    total: int,
    min_size: int = GROUP_MIN,
    max_size: int = GROUP_MAX,
    block_counts: list[int] | None = None,
    *,
    items: list[dict] | None = None,
    require_same_channel: bool = False,
) -> SlicePlan | None:
    """Проверяет JSON-план от ИИ ('ignore', 'ignore_blocks', 'defer', 'groups' по 2..4 без пропусков и дублей)."""
    if not isinstance(raw_plan, dict) or total <= 0:
        return None
    raw_ignore = raw_plan.get("ignore", [])
    raw_groups = raw_plan.get("groups", [])
    raw_defer = raw_plan.get("defer", [])
    raw_ib = raw_plan.get("ignore_blocks", {})
    if (not isinstance(raw_ignore, list) or not isinstance(raw_groups, list)
            or not isinstance(raw_defer, list) or not isinstance(raw_ib, dict)):
        return None

    seen: set[int] = set()
    ignored: list[int] = []
    ignore_confidence: dict[int, float] = {}
    for x in raw_ignore:
        parsed = _parse_ignore_entry(x, total)
        if parsed is None or parsed[0] in seen:
            return None
        idx, conf = parsed
        seen.add(idx)
        ignored.append(idx)
        ignore_confidence[idx] = conf

    defer: list[int] = []
    max_defer = min(2, max(0, total - min_size))
    for x in raw_defer:
        if not isinstance(x, int) or isinstance(x, bool) or not (0 <= x < total) or x in seen:
            return None
        seen.add(x)
        defer.append(x)
    if defer:
        defer.sort()
        if len(defer) > max_defer or defer != list(range(total - len(defer), total)):
            return None

    groups: list[list[int]] = []
    for g in raw_groups:
        if not isinstance(g, list) or not g:
            return None
        clean_g: list[int] = []
        for x in g:
            if not isinstance(x, int) or isinstance(x, bool) or not (0 <= x < total) or x in seen:
                return None
            seen.add(x)
            clean_g.append(x)
        clean_g.sort()
        if len(clean_g) > max_size:
            return None
        if items is not None and require_same_channel and len(clean_g) >= 2:
            if len({_summary_channel_key(items[x]) for x in clean_g}) > 1:
                return None
        groups.append(clean_g)

    if len(seen) != total:
        return None

    ignore_set = set(ignored)
    defer_set = set(defer)
    ignore_blocks: dict[int, list[int]] = {}
    for k, val in raw_ib.items():
        if isinstance(k, bool):
            return None
        try:
            idx = int(k)
        except (TypeError, ValueError):
            return None
        if not (0 <= idx < total) or idx in ignore_set or idx in defer_set or idx in ignore_blocks:
            return None
        n_blocks = block_counts[idx] if (block_counts is not None and idx < len(block_counts)) else None
        drop = _parse_block_drop(idx, val, n_blocks)
        if drop is None:
            return None
        all_dropped = (n_blocks is not None and len(drop) >= n_blocks) or (
            items is not None and idx < len(items) and strip_ignored_blocks(items[idx], drop) is None
        )
        if all_dropped:
            # Все содержательные блоки записи вырезаны — переводим саму запись в ignore с confidence=0.0 (не пройдёт скрытый порог)
            ignore_set.add(idx)
            ignored.append(idx)
            ignore_confidence[idx] = 0.0
            groups = [[item for item in grp if item != idx] for grp in groups]
        else:
            ignore_blocks[idx] = drop

    groups = [grp for grp in groups if grp]
    active_count = sum(len(grp) for grp in groups)
    if active_count >= min_size and any(len(grp) < min_size for grp in groups):
        return None
    groups.sort(key=lambda grp: grp[0])
    ignored.sort()
    return SlicePlan(
        ignore=ignored,
        groups=groups,
        ignore_blocks=ignore_blocks,
        defer=defer,
        ignore_confidence=ignore_confidence,
    )


def local_slot_cap(spec: BucketSpec) -> int:
    """Потолок объединённого слота при локальном сжатии внутри бакета (защита от «чёрной дыры»)."""
    return max(300, (spec.max_tokens // max(1, spec.max_msgs)) * 2)


def validate_local_compact_plan(
    raw_plan: dict | None,
    items: list[dict],
    spec: BucketSpec,
    slot_cap: int | None = None,
    *,
    count=message_tokens,
    max_lines: int = COMPRESS_BLOCK_MAX_LINES,
    max_chars: int = COMPRESS_BLOCK_MAX_CHARS,
) -> SlicePlan | None:
    """Проверяет частичный план локального сжатия переполненного бакета (strictly contiguous + slot_cap)."""
    total = len(items)
    if not isinstance(raw_plan, dict) or total < GROUP_MIN:
        return None
    cap = slot_cap if slot_cap is not None else local_slot_cap(spec)
    raw_ignore = raw_plan.get("ignore", [])
    raw_groups = raw_plan.get("groups", [])
    raw_ib = raw_plan.get("ignore_blocks", {})
    if not isinstance(raw_ignore, list) or not isinstance(raw_groups, list) or not isinstance(raw_ib, dict):
        return None

    seen: set[int] = set()
    ignored: list[int] = []
    ignore_confidence: dict[int, float] = {}
    for x in raw_ignore:
        parsed = _parse_ignore_entry(x, total)
        if parsed is None or parsed[0] in seen:
            return None
        idx, conf = parsed
        seen.add(idx)
        ignored.append(idx)
        ignore_confidence[idx] = conf

    ignore_blocks: dict[int, list[int]] = {}
    for k, val in raw_ib.items():
        if isinstance(k, bool):
            return None
        try:
            idx = int(k)
        except (TypeError, ValueError):
            return None
        if not (0 <= idx < total) or idx in seen:
            return None
        n_blocks = len(message_blocks(items[idx], max_lines=max_lines, max_chars=max_chars))
        drop = _parse_block_drop(idx, val, n_blocks)
        if drop is None:
            return None
        seen.add(idx)
        if len(drop) >= n_blocks or strip_ignored_blocks(items[idx], drop, max_lines=max_lines, max_chars=max_chars) is None:
            ignored.append(idx)
            ignore_confidence[idx] = 0.0
        else:
            ignore_blocks[idx] = drop

    groups: list[list[int]] = []
    for g in raw_groups:
        if not isinstance(g, list) or not (GROUP_MIN <= len(g) <= GROUP_MAX):
            return None
        clean_g: list[int] = []
        for x in g:
            if not isinstance(x, int) or isinstance(x, bool) or not (0 <= x < total) or x in seen:
                return None
            seen.add(x)
            clean_g.append(x)
        clean_g.sort()
        if clean_g != list(range(clean_g[0], clean_g[-1] + 1)):
            return None
        channels = {items[x].get(SUMMARY_CHANNEL) for x in clean_g}
        if len(channels) > 1:
            return None
        if sum(count(items[x]) for x in clean_g) > cap:
            return None
        groups.append(clean_g)

    if not ignored and not ignore_blocks and not groups:
        return None
    groups.sort(key=lambda grp: grp[0])
    ignored.sort()
    return SlicePlan(
        ignore=ignored,
        groups=groups,
        ignore_blocks=ignore_blocks,
        defer=[],
        ignore_confidence=ignore_confidence,
    )


def needs_compression(messages: list[dict], chunk: int = COMPRESS_CHUNK, chunk_tokens: int = CHUNK_TOKENS,
                      count=message_tokens, buckets: tuple[BucketSpec, ...] | None = None, **window) -> bool:
    """Есть что сжать: матрица бакетов переполнена (или старый режим если явно переданы параметры окна)."""
    if window or chunk != COMPRESS_CHUNK or chunk_tokens != CHUNK_TOKENS:
        regular = [m for m in messages if m.get("role") != "summary"]
        older, _ = split_raw_window(regular, count=count, **window)
        return len(older) >= chunk or (bool(older) and sum(count(m) for m in older) >= chunk_tokens)
    return any(bucket_overflow(messages, buckets=buckets, count=count).values())


def pending_tail(messages: list[dict], count=message_tokens) -> tuple[int, int]:
    """(сообщений, токенов) несжатых: всё, кроме сводок."""
    regular = [m for m in messages if m.get("role") != "summary"]
    return len(regular), sum(count(m) for m in regular)


def above_ceiling(
    messages: list[dict],
    *,
    buckets: tuple[BucketSpec, ...] | None = None,
    count=message_tokens,
) -> bool:
    """Превышение квот матрицы бакетов по числу записей или токенам (SAM-97)."""
    specs = buckets or build_bucket_matrix()
    stats = bucket_stats(messages, specs, count=count)
    total_limit = sum(s.max_msgs for s in specs)
    total_max_tokens = sum(s.max_tokens for s in specs)
    upper_msgs = sum(st["msgs"] for st in stats if st["level"] > 0)
    total_tokens = sum(st["tokens"] for st in stats)
    if (len(messages) >= total_limit) if upper_msgs == 0 else (len(messages) > total_limit):
        return True
    if total_tokens >= total_max_tokens:
        return True
    return any(
        (st["tokens"] >= st["max_tokens"]) if (st["level"] == 0 and upper_msgs == 0) else (st["tokens"] > st["max_tokens"])
        for st in stats
    )


def chunk_by_tokens(messages: list[dict], max_tokens: int = CHUNK_MAX_TOKENS, min_msgs: int = COMPRESS_CHUNK,
                    count=message_tokens) -> list[list[dict]]:
    """Куски на вызовы сводки: подряд, пока сумма токенов в пределах max_tokens, но не меньше min_msgs сообщений.
    Хвост короче min_msgs доливается в предыдущий кусок: отдельный вызов на одно-два сообщения не нужен."""
    chunks: list[list[dict]] = []
    current: list[dict] = []
    used = 0
    for m in messages:
        tokens = count(m)
        if len(current) >= min_msgs and used + tokens > max_tokens:
            chunks.append(current)
            current, used = [], 0
        current.append(m)
        used += tokens
    if current:
        if chunks and len(current) < min_msgs:
            chunks[-1].extend(current)
        else:
            chunks.append(current)
    return chunks


# ─── Dedup ─────────────────────────────────────────────────────────────────────

def dedupe_recent_messages(
    session_id: str,
    recent: list[dict],
    session_repo: SessionRepoProtocol,
    archive_repo: ArchiveRepoProtocol,
    threshold: float = DEDUP_THRESHOLD,
) -> int:
    """SAM-36: убрать почти-дубли. STT pre-trigger может оставить
    повторяющиеся куски диалога в соседних user-сообщениях. Архивируем
    перед удалением. Возвращает количество удалённых.
    """
    if len(recent) < 2:
        return 0
    try:
        from sklearn.feature_extraction.text import TfidfVectorizer
        from sklearn.metrics.pairwise import cosine_similarity
    except ImportError:
        return 0

    # Пары соседей одного role
    candidates: list[tuple[int, int]] = []
    last_by_role: dict[str, int] = {}
    for i, m in enumerate(recent):
        role = m.get("role") or "user"
        if role in ("summary", "tool_call", "tool"):
            continue
        if role in last_by_role:
            candidates.append((last_by_role[role], i))
        last_by_role[role] = i

    if not candidates:
        return 0

    texts = [(m.get("content") or "").strip() for m in recent]
    to_remove: list[int] = []
    for old_i, new_i in candidates:
        old_t, new_t = texts[old_i], texts[new_i]
        if not old_t or not new_t:
            continue
        if len(old_t) < DEDUP_MIN_LEN or len(new_t) < DEDUP_MIN_LEN:
            continue
        try:
            vec = TfidfVectorizer(analyzer="word", lowercase=True, min_df=1)
            matrix = vec.fit_transform([old_t, new_t])
            sim = float(cosine_similarity(matrix[0], matrix[1])[0][0])
        except ValueError:
            continue
        if sim >= threshold:
            to_remove.append(old_i)

    if not to_remove:
        return 0

    docs_to_remove = [recent[i] for i in to_remove]
    archive_repo.archive_messages(session_id, docs_to_remove, reason="dedup_recent")
    deleted = session_repo.delete_by_ids([m["_id"] for m in docs_to_remove])
    if deleted:
        print(f"[Compress/dedup] session={session_id}: removed {deleted} near-dup")
    return deleted


# ─── Background compression scheduler ──────────────────────────────────────────

def schedule_background_compression(
    session_id: str,
    get_llm: LLMConfigGetter,
    *,
    session_repo: SessionRepoProtocol,
    archive_repo: ArchiveRepoProtocol,
    meta_repo: MetaRepoProtocol,
    summarizer: LLMSummarizer,
    is_trivial_summary: Callable[[str], bool],
    event_emit: EventEmitter | None = None,
    gate=None,
    urgent: bool = False,
    idle_max_s: float | None = IDLE_WAIT_MAX_S,
    status: CompressionStatus | None = None,
    compress: Callable[..., Awaitable[str]] | None = None,
    on_forget: Callable[[str, list[dict]], Awaitable[list]] | None = None,
    retry_after_s: float = FAIL_RETRY_S,
    merger: LLMMerger | None = None,
    thought_summarizer: LLMSummarizer | None = None,
    planner: BufferPlanner | None = None,
    local_planner: LocalCompactor | None = None,
) -> bool:
    """SAM-36: запустить compress_session_history в фоне.
    Возвращает True если задача поставлена, False если уже идёт или ждёт.

    gate - ворота простоя (SAM-62): сжатие ждёт паузы в разговоре, чтобы не делить GPU с живым
    ответом, но не дольше idle_max_s (SAM-97); urgent (несжатого выше потолка) - сжать сразу.
    get_llm - модель сводки, берётся после ожидания: за минуты паузы поставщик мог смениться.
    status - кто следит за сжатием (/health, SAM-97). retry_after_s - пауза после сбоя этой сессии (SAM-226)."""
    if session_id in _compress_in_progress:
        return False
    if time.monotonic() - _failed_at.get(session_id, float("-inf")) < retry_after_s:
        return False
    _compress_in_progress.add(session_id)
    compress = compress or compress_session_history

    async def _runner():
        error = None
        try:
            if gate is not None and not urgent and not gate.is_idle():
                if status is not None:
                    status.waiting(session_id)
                if event_emit is not None:
                    event_emit("compression_waiting", {"session": session_id, "max_wait_s": idle_max_s})
                if not await gate.wait_idle(max_s=idle_max_s):
                    print(f"[Compress/bg] {session_id}: паузы нет {idle_max_s:.0f} с, сжатие без паузы")
            if status is not None:
                status.started(session_id)
            llm_config = await get_llm()
            if not llm_config:
                raise RuntimeError("нет доступного поставщика LLM для сводки")
            result = await compress(
                session_id, llm_config,
                session_repo=session_repo, archive_repo=archive_repo,
                meta_repo=meta_repo, summarizer=summarizer,
                is_trivial_summary=is_trivial_summary, event_emit=event_emit,
                **({"on_forget": on_forget} if on_forget else {}),
                **({"merger": merger} if merger else {}),
                **({"thought_summarizer": thought_summarizer} if thought_summarizer else {}),
                **({"planner": planner} if planner else {}),
                **({"local_planner": local_planner} if local_planner else {}),
            )
            print(f"[Compress/bg] {session_id}: {result}")
            _failed_at.pop(session_id, None)
        except Exception as e:
            # Сбой суммаризации в фоне видно в мониторе, а не только в консоли (SAM-62); оригиналы
            # несжатого куска остаются в истории, хэш не пишется - следующая реплика поставит снова
            error = next((line for line in str(e).splitlines() if line.strip()), type(e).__name__)
            print(f"[Compress/bg] {session_id} ERROR: {error}")
            _failed_at[session_id] = time.monotonic()
            if event_emit is not None:
                event_emit("compression_error", {"session": session_id, "error": error})
        finally:
            _compress_in_progress.discard(session_id)
            if status is not None:
                status.finished(session_id, error)

    asyncio.create_task(_runner(), name=f"compress:{session_id}")
    return True


def in_progress(session_id: str) -> bool:
    """Сжатие сессии идёт или ждёт паузы."""
    return session_id in _compress_in_progress


async def _write_facts(session_id: str, messages: list[dict], on_forget, event_emit) -> None:
    """Автозапись: её сбой не останавливает сжатие - оригиналы куска уходят в архив."""
    if on_forget is None or not messages:
        return
    try:
        written = await on_forget(session_id, [m for m in messages if m.get("role") != "summary"])
    except Exception as e:
        error = next((line for line in str(e).splitlines() if line.strip()), type(e).__name__)
        print(f"[Compress] автозапись фактов {session_id} не удалась: {error}")
        if event_emit is not None:
            event_emit("memory_autowrite_error", {"session": session_id, "error": error})
        return
    if written and event_emit is not None:
        event_emit("memory_autowrite", {"session": session_id, "facts": list(written)})


def _ids_hash(messages: list[dict]) -> str:
    """Отпечаток набора сообщений по их _id: тот же набор - история не менялась."""
    return hashlib.md5("".join(str(m["_id"]) for m in messages).encode()).hexdigest()


async def compress_session_exclusive(session_id: str, llm_config: dict, **kwargs) -> str:
    """Явное сжатие (tool compress_session, эндпоинт): не идёт, пока по сессии идёт другое.
    Фоновое ставит тот же флаг _compress_in_progress, поэтому два сжатия одной истории
    не пересекаются (одно на сессию)."""
    if session_id in _compress_in_progress:
        return "Сжатие этой сессии уже идёт, повтори позже"
    _compress_in_progress.add(session_id)
    try:
        return await compress_session_history(session_id, llm_config, **kwargs)
    finally:
        _compress_in_progress.discard(session_id)


# ─── Каскад сводок (SAM-224) ───────────────────────────────────────────────────

def pair_pass(count: int) -> list[tuple[int, ...]]:
    """Один проход каскада: соседние пары от старых, нечётная последняя остаётся одна. 5 → (0,1) (2,3) (4)."""
    return [tuple(range(i, min(i + 2, count))) for i in range(0, count, 2)]


def joined_range(first: dict, last: dict) -> str:
    """Отрезок группы сводок: с датами при наличии ts_from/ts_to, иначе по time_range."""
    ts1, ts2 = first.get("ts_from"), last.get("ts_to")
    if ts1 and ts2:
        ranged = format_time_range(ts1, ts2)
        if ranged:
            return ranged
    start = str(first.get("time_range") or first.get("time_from") or "").split(RANGE_SEP)[0]
    end = str(last.get("time_range") or last.get("time_to") or "").split(RANGE_SEP)[-1]
    return f"{start}{RANGE_SEP}{end}"


def planned_merges(count: int, ceiling: int) -> int:
    """Сколько вызовов слияния даст каскад из count сводок: для полосы прогресса монитора."""
    calls = 0
    while count > ceiling:
        pairs = count // 2
        calls, count = calls + pairs, count - pairs
    return calls


class _MonitorRows:
    """Строки живого монитора через каскад: у каждой сводки контекста - строка самой ранней исходной сводки (её
    data-mid уже в ленте) и строки поглощённых, которые надо убрать. Итог - одно событие context_compressed."""

    def __init__(self, active: list[dict]) -> None:
        self.docs = {d.get("msg_id", ""): d for d in active}
        self.row: dict[str, str] = {}
        self.gone: dict[str, list[str]] = {}

    def _row(self, doc: dict) -> str:
        mid = doc.get("msg_id", "")
        return self.row.get(mid, mid)

    def take(self, keeper: dict, row_from: dict, sources: list[dict]) -> None:
        """keeper встаёт строкой row_from; строки sources (кроме неё) и всё, что они уже поглотили, уходят."""
        kid = keeper.get("msg_id", "")
        keep = self._row(row_from)
        moved = list(self.gone.get(kid, []))
        for d in sources:
            mid = d.get("msg_id", "")
            moved += self.gone.pop(mid, [])
            if self._row(d) != keep:
                moved.append(self._row(d))
            self.docs.pop(mid, None)
        self.row[kid], self.gone[kid], self.docs[kid] = keep, moved, keeper

    def payload(self) -> list[dict]:
        return [{"agg_id": self._row(d), "del_ids": self.gone[mid], "time_from": "", "time_to": "",
                 "time_range": d.get("time_range", ""), "content": d.get("content", ""),
                 "level": d.get("compression_level", 1)}
                for mid, d in self.docs.items() if mid in self.gone]


def _absorb(session_repo, keeper: dict, first: dict, second: dict) -> dict:
    """Пара - повтор: keeper (предыдущая сводка или первая из пары) растягивает отрезок до конца пары, остальные
    скрываются с причиной «повторяет сводку»."""
    span = joined_range(keeper, second)
    session_repo.extend_summary(keeper["_id"], second.get("time_to", ""), span)
    hidden = [d["_id"] for d in (first, second) if d is not keeper]
    session_repo.hide_ids(hidden, REPEATS.format(msg_id=keeper.get("msg_id", "")))
    return {**keeper, "time_to": second.get("time_to", ""), "time_range": span}


def _summary_channel_for_group(group: list[dict]) -> str | None:
    """Канал группы сводок: THOUGHTS_CHANNEL только если все элементы из мыслей."""
    if group and all(d.get(SUMMARY_CHANNEL) == THOUGHTS_CHANNEL for d in group):
        return THOUGHTS_CHANNEL
    return None


def _replace_group(session_id: str, session_repo, group: list[dict], text: str, dst_level: int) -> dict:
    """Создаёт сводку уровня dst_level на позиции group[0] и скрывает исходные сводки в БД (MERGED_INTO)."""
    first, last = group[0], group[-1]
    ch = _summary_channel_for_group(group)
    ts_from = first.get("ts_from") or _iso_ts(first.get("timestamp"))
    ts_to = last.get("ts_to") or _iso_ts(last.get("timestamp"))
    tr = joined_range(first, last)
    if not tr.strip(RANGE_SEP).strip():
        tr = format_time_range(ts_from, ts_to)
    src_msgs = sum(max(1, int(d.get("source_msgs") or 1)) for d in group)
    merged = {
        "session_id": session_id,
        "msg_id": str(uuid.uuid4()),
        "timestamp": first.get("timestamp"),
        "role": "summary",
        "is_summary": True,
        "content": text,
        "compression_level": dst_level,
        "time_from": first.get("time_from") or _fmt_ts(first.get("timestamp")),
        "time_to": last.get("time_to") or _fmt_ts(last.get("timestamp")),
        "time_range": tr,
        "ts_from": ts_from,
        "ts_to": ts_to,
        "source_msgs": src_msgs,
        **({SUMMARY_CHANNEL: ch} if ch else {}),
    }
    merged["_id"] = session_repo.insert_summary(merged)
    session_repo.hide_ids([d["_id"] for d in group], MERGED_INTO.format(msg_id=merged["msg_id"]))
    return merged


def _replace_pair(session_id: str, session_repo, first: dict, second: dict, text: str) -> dict:
    """Сводка пары встаёт на место первой (её время), обе слитые скрываются из контекста и остаются в истории."""
    dst_level = max(first.get("compression_level", 1), second.get("compression_level", 1)) + 1
    return _replace_group(session_id, session_repo, [first, second], text, dst_level)


async def fold_summaries(
    session_id: str,
    llm_config: dict,
    *,
    session_repo: SessionRepoProtocol,
    merger: LLMMerger,
    is_trivial_summary: Callable[[str], bool],
    event_emit: EventEmitter | None = None,
    ceiling: int = SUMMARY_CEILING,
    background: int = MERGE_BACKGROUND,
    channel: str | None = None,
) -> int:
    """Пока сводок контекста больше потолка - попарное слияние от старых, проход за проходом (дизайн compression.md).

    Вызов слияния получает предшествующие сводки фоном. Пару, которую модель считает повтором фона (SKIP), поглощает
    предыдущая сводка, а у самой старой пары фона нет - вторую поглощает первая. Возвращает число вызовов слияния;
    монитор получает итог одним событием и при сбое на середине."""
    active = session_repo.active_summaries(session_id, channel) if channel else session_repo.active_summaries(session_id)
    planned = planned_merges(len(active), ceiling)
    calls = 0
    rows = _MonitorRows(active)
    try:
        while len(active) > ceiling:
            out: list[dict] = []
            for group in pair_pass(len(active)):
                if len(group) == 1:
                    out.append(active[group[0]])
                    continue
                first, second = active[group[0]], active[group[1]]
                calls += 1
                if event_emit is not None:
                    event_emit(PROGRESS_EVENT, {"session": session_id, "stage": STAGE_MERGE, "call": calls,
                                                "calls": planned, "done": calls - 1, "total": planned})
                bg = MERGE_SEP.join(d.get("content", "") for d in out[-background:]) if background > 0 else ""
                with token_usage.usage_scope(session_id, token_usage.ROLE_SUMMARIZE):
                    text = await merger([first.get("content", ""), second.get("content", "")], llm_config, bg)
                if not is_trivial_summary(text):
                    merged = _replace_pair(session_id, session_repo, first, second, text)
                    rows.take(merged, first, [first, second])
                    out.append(merged)
                    continue
                keeper = out[-1] if out else first
                grown = _absorb(session_repo, keeper, first, second)
                rows.take(grown, keeper, [d for d in (first, second) if d is not keeper])
                if out:
                    out[-1] = grown
                else:
                    out.append(grown)
            active = out
    finally:
        changed = rows.payload()
        if changed and event_emit is not None:
            event_emit("context_compressed", {"session": session_id, "total_msgs": len(rows.docs),
                                              "summaries": changed})
    if calls:
        print(f"[Compress] каскад {session_id}: {calls} слияний, сводок в контексте {len(active)}")
    return calls


# ─── Главная функция компрессии (матрица бакетов B0 -> B1 -> B2 -> B3) ─────

def format_items_for_planner(
    items: list[dict],
    *,
    max_lines: int = COMPRESS_BLOCK_MAX_LINES,
    max_chars: int = COMPRESS_BLOCK_MAX_CHARS,
) -> str:
    """Форматирует записи бакета/среза для ИИ-планировщика и CLI show: даты, токены, source_msgs и подблоки [i.j]."""
    lines: list[str] = []
    for i, m in enumerate(items):
        tr = m.get("time_range") or format_time_range(m.get("ts_from"), m.get("ts_to")) or _fmt_ts(m.get("timestamp"), "%Y-%m-%d %H:%M")
        tok = message_tokens(m)
        role = m.get("role", "user")
        if role == "summary" and m.get(SUMMARY_CHANNEL) == THOUGHTS_CHANNEL:
            role = "summary:thoughts"
        src = int(m.get("source_msgs") or 0)
        src_part = f", {src} сообщ." if role.startswith("summary") and src > 1 else ""
        mid = m.get("msg_id") or ""
        mid_part = f" id={mid[:8]}" if mid else ""
        blocks = message_blocks(m, max_lines=max_lines, max_chars=max_chars)
        if len(blocks) <= 1:
            preview = " ".join((blocks[0] if blocks else "").split())[:160]
            lines.append(f"[{i}]{mid_part} ({tr}, ~{tok} tok{src_part}, {role}) {preview}")
        else:
            lines.append(f"[{i}]{mid_part} ({tr}, ~{tok} tok{src_part}, {role}, {len(blocks)} бл.):")
            for j, blk in enumerate(blocks):
                btok = max(1, round(len(blk) / CHARS_PER_TOKEN))
                bprev = " ".join(blk.split())[:120]
                lines.append(f"  [{i}.{j}] (~{btok} tok) {bprev}")
    return "\n".join(lines)


def cut_message_blocks(
    session_id: str,
    doc: dict,
    drop_indices: list[int],
    *,
    session_repo: SessionRepoProtocol,
    archive_repo: ArchiveRepoProtocol | None = None,
    meta_repo: MetaRepoProtocol | None = None,
    max_lines: int = COMPRESS_BLOCK_MAX_LINES,
    max_chars: int = COMPRESS_BLOCK_MAX_CHARS,
) -> dict | None:
    """Точечно вырезает блоки из записи (архив оригинала + плейсхолдер); None если вырезано всё."""
    if archive_repo is not None:
        archive_repo.archive_messages(session_id, [doc], reason="block_ignored")
    trimmed = strip_ignored_blocks(doc, drop_indices, max_lines=max_lines, max_chars=max_chars)
    if meta_repo is not None:
        meta_repo.delete(session_id)
    if trimmed is None:
        session_repo.hide_ids([doc["_id"]], IGNORED_OFFTOPIC)
        return None
    if doc.get("role") == "summary":
        return _replace_group(session_id, session_repo, [doc], trimmed["content"], bucket_level_of(doc))
    replacement = {
        "session_id": session_id,
        "msg_id": str(uuid.uuid4()),
        "timestamp": doc.get("timestamp"),
        "role": doc.get("role", "user"),
        "content": trimmed["content"],
        **({SUMMARY_CHANNEL: doc[SUMMARY_CHANNEL]} if doc.get(SUMMARY_CHANNEL) else {}),
        **({"tool_name": doc["tool_name"]} if doc.get("tool_name") else {}),
    }
    replacement["_id"] = session_repo.insert_summary(replacement)
    session_repo.hide_ids([doc["_id"]], BLOCK_CUT_INTO.format(msg_id=replacement["msg_id"]))
    return replacement


def merge_items_manual(
    session_id: str,
    docs: list[dict],
    text: str,
    dst_level: int,
    *,
    session_repo: SessionRepoProtocol,
    archive_repo: ArchiveRepoProtocol | None = None,
    meta_repo: MetaRepoProtocol | None = None,
) -> dict:
    """Ручное или CLI-объединение выбранных записей в сводку уровня dst_level (архивируя сырые)."""
    raw_docs = [d for d in docs if d.get("role") != "summary"]
    if raw_docs and archive_repo is not None:
        archive_repo.archive_messages(session_id, raw_docs, reason="compressed")
    if meta_repo is not None:
        meta_repo.delete(session_id)
    if all(d.get("role") == "summary" for d in docs):
        return _replace_group(session_id, session_repo, docs, text, dst_level)
    first, rest = docs[0], docs[1:]
    ts_start, ts_end = first.get("timestamp"), docs[-1].get("timestamp")
    time_from = first.get("time_from") or _fmt_ts(ts_start)
    time_to = docs[-1].get("time_to") or _fmt_ts(ts_end)
    ts_from = first.get("ts_from") or _iso_ts(ts_start)
    ts_to = docs[-1].get("ts_to") or _iso_ts(ts_end)
    tr = format_time_range(ts_from or ts_start, ts_to or ts_end) or joined_range(first, docs[-1])
    src_msgs = sum(max(1, int(d.get("source_msgs") or 1)) for d in docs)
    ch = _summary_channel_for_group(docs)
    session_repo.upsert_summary(
        first["_id"], text, time_from, time_to, tr,
        compression_level=dst_level, ts_from=ts_from, ts_to=ts_to, source_msgs=src_msgs,
        **({"channel": ch} if ch else {}),
    )
    if rest:
        session_repo.delete_by_ids([d["_id"] for d in rest])
    return {
        **first,
        "role": "summary",
        "is_summary": True,
        "content": text,
        "compression_level": dst_level,
        "time_from": time_from,
        "time_to": time_to,
        "time_range": tr,
        "ts_from": ts_from,
        "ts_to": ts_to,
        "source_msgs": src_msgs,
    }


def _is_protected_user_ignore(items: list[dict], idx: int) -> bool:
    """Защищает содержательные реплики user (критику, вопросы, URL, команды) от ложного ignore."""
    m = items[idx]
    if m.get("role") != "user":
        return False
    text = strip_fate_mark(m.get("content") or "").strip()
    if not text:
        return False
    low = text.lower()
    if any(
        j != idx
        and items[j].get("role") == "user"
        and strip_fate_mark(items[j].get("content") or "").strip().lower() == low
        for j in range(len(items))
    ):
        return False
    return len(text) > USER_IGNORE_MAX_CHARS or "?" in text or "http://" in low or "https://" in low


def _return_ignores_to_groups(
    plan: SlicePlan,
    returned_indices: list[int],
    *,
    items: list[dict] | None = None,
    same_channel_only: bool = False,
) -> SlicePlan:
    """Возвращает отклонённые индексы из plan.ignore в ближайшие хронологические группы."""
    if not returned_indices:
        return plan
    returned_set = set(returned_indices)
    keep_ignore = [idx for idx in plan.ignore if idx not in returned_set]
    keep_conf = {idx: plan.ignore_confidence[idx] for idx in keep_ignore if idx in plan.ignore_confidence}
    groups = [list(g) for g in plan.groups] or [[]]
    for idx in sorted(returned_set):
        if same_channel_only and items is not None:
            idx_ch = _summary_channel_key(items[idx])
            cand_gis = [
                gi for gi, g in enumerate(groups)
                if not g or _summary_channel_key(items[g[0]]) == idx_ch
            ]
        else:
            cand_gis = list(range(len(groups)))
        if cand_gis:
            best_gi = min(
                cand_gis,
                key=lambda gi: min((abs(x - idx) for x in groups[gi]), default=0),
            )
            groups[best_gi].append(idx)
            groups[best_gi].sort()
        else:
            groups.append([idx])
    normalized: list[list[int]] = []
    for g in groups:
        if not g:
            continue
        while len(g) > GROUP_MAX:
            split_at = max(GROUP_MIN, len(g) // 2)
            if len(g) - split_at > GROUP_MAX:
                split_at = min(GROUP_MAX, len(g) - GROUP_MIN)
            normalized.append(g[:split_at])
            g = g[split_at:]
        normalized.append(g)
    normalized.sort(key=lambda g: g[0])
    return SlicePlan(
        ignore=keep_ignore,
        groups=normalized,
        ignore_blocks=plan.ignore_blocks,
        defer=plan.defer,
        ignore_confidence=keep_conf,
    )


def _rescue_protected_ignores(plan: SlicePlan, items: list[dict]) -> SlicePlan:
    """Возвращает защищённые user-реплики из plan.ignore в ближайшие хронологические группы."""
    rescued = [idx for idx in plan.ignore if _is_protected_user_ignore(items, idx)]
    return _return_ignores_to_groups(plan, rescued)


def apply_ignore_policy(
    plan: SlicePlan,
    items: list[dict],
    *,
    level: int,
    total_bucket_count: int | None = None,
    rescue_to_groups: bool = True,
) -> SlicePlan:
    """Применить скрытый порог уверенности по уровню бакета и несжимаемый пол для B2/B3."""
    if not plan.ignore:
        return plan
    default_thresh = IGNORE_CONFIDENCE_THRESHOLDS[max(IGNORE_CONFIDENCE_THRESHOLDS)]
    threshold = IGNORE_CONFIDENCE_THRESHOLDS.get(level, default_thresh)
    eligible: list[tuple[int, float]] = []
    rejected: list[int] = []
    for idx in plan.ignore:
        conf = plan.ignore_confidence.get(idx, DEFAULT_LEGACY_IGNORE_CONFIDENCE)
        if conf >= threshold:
            eligible.append((idx, conf))
        else:
            rejected.append(idx)

    if level >= PROTECTED_BUCKET_MIN_LEVEL and eligible:
        bucket_count = total_bucket_count if total_bucket_count is not None else len(items)
        max_allowed = max(0, bucket_count - PROTECTED_SUMMARY_MIN_FLOOR)
        if len(eligible) > max_allowed:
            ranked = sorted(eligible, key=lambda pair: (-pair[1], -pair[0]))
            keep_set = {idx for idx, _ in ranked[:max_allowed]}
            for idx, _ in eligible:
                if idx not in keep_set:
                    rejected.append(idx)

    if not rejected:
        return plan
    if rescue_to_groups:
        return _return_ignores_to_groups(
            plan,
            rejected,
            items=items,
            same_channel_only=(level >= 1),
        )
    rejected_set = set(rejected)
    keep_ignore = [idx for idx in plan.ignore if idx not in rejected_set]
    keep_conf = {idx: plan.ignore_confidence[idx] for idx in keep_ignore if idx in plan.ignore_confidence}
    return SlicePlan(
        ignore=keep_ignore,
        groups=plan.groups,
        ignore_blocks=plan.ignore_blocks,
        defer=plan.defer,
        ignore_confidence=keep_conf,
    )


def _enforce_local_bucket_floor(plan: SlicePlan, items: list[dict], level: int) -> SlicePlan:
    """Защитить несжимаемый пол B2/B3 и применить скрытые пороги уверенности в локальном плане сжатия."""
    groups = list(plan.groups)
    projected_count = len(items)
    if level >= PROTECTED_BUCKET_MIN_LEVEL and groups:
        kept_groups: list[list[int]] = []
        for grp in reversed(groups):
            reduction = max(0, len(grp) - 1)
            if projected_count - reduction >= PROTECTED_SUMMARY_MIN_FLOOR:
                kept_groups.append(grp)
                projected_count -= reduction
        kept_groups.reverse()
        groups = kept_groups
    bounded = SlicePlan(
        ignore=plan.ignore,
        groups=groups,
        ignore_blocks=plan.ignore_blocks,
        defer=plan.defer,
        ignore_confidence=plan.ignore_confidence,
    )
    return apply_ignore_policy(
        bounded,
        items,
        level=level,
        total_bucket_count=projected_count,
        rescue_to_groups=False,
    )


def _pick_b3_bottom_slice(items: list[dict], max_msgs: int) -> list[dict]:
    """Выбрать одноканальный нижний/свежий срез B3 для сжатия 2->1 (до GROUP_MAX->1) без нарушения пола >=3 и KV-верха."""
    if len(items) <= PROTECTED_SUMMARY_MIN_FLOOR:
        return []
    excess = max(1, len(items) - max_msgs)
    max_take_for_floor = len(items) - PROTECTED_SUMMARY_MIN_FLOOR + 1
    desired = min(max(GROUP_MIN, min(GROUP_MAX, excess + 1)), max_take_for_floor)
    if desired < GROUP_MIN:
        return []

    bottom_ch = _summary_channel_key(items[-1])
    other_ch = TALK if bottom_ch == THOUGHTS_CHANNEL else THOUGHTS_CHANNEL
    for ch in (bottom_ch, other_ch):
        ch_items = [d for d in items if _summary_channel_key(d) == ch]
        if len(ch_items) >= GROUP_MIN:
            take = min(desired, len(ch_items))
            return list(ch_items[-take:])
    return []


async def _plan_slice(
    items: list[dict],
    src_level: int,
    dst_level: int,
    llm_config: dict,
    planner: BufferPlanner | None,
    session_id: str = "",
    *,
    total_bucket_count: int | None = None,
) -> SlicePlan:
    """Выбор ИИ-планировщика (ignore + ignore_blocks + defer + группы 2..4) с детерминированным fallback."""
    if planner is not None and len(items) >= GROUP_MIN:
        block_counts = [len(message_blocks(m)) for m in items]
        try:
            with token_usage.usage_scope(session_id or "default", token_usage.ROLE_SUMMARIZE):
                raw = await planner(items, src_level, dst_level, llm_config)
            checked = validate_ai_plan(
                raw,
                len(items),
                block_counts=block_counts,
                items=items,
                require_same_channel=(src_level >= 1),
            )
            if checked is not None:
                if src_level == 0:
                    checked = _rescue_protected_ignores(checked, items)
                return apply_ignore_policy(
                    checked,
                    items,
                    level=src_level,
                    total_bucket_count=total_bucket_count,
                    rescue_to_groups=True,
                )
            if raw is not None:
                print(f"[Compress/plan] B{src_level}->B{dst_level} rejected raw_plan={raw!r}, fallback")
        except Exception as e:
            print(f"[Compress/plan] B{src_level}->B{dst_level} fallback: {type(e).__name__}: {e}")
    return SlicePlan(ignore=[], groups=plan_groups_fallback(items))


def _pick_force_evict(items: list[dict], evict_pct: int) -> list[dict]:
    """При явном сжатии отбирает старую порцию 60% (минимум 2), а при 2 записях — обе."""
    if len(items) < GROUP_MIN:
        return []
    if len(items) == GROUP_MIN:
        return list(items)
    evicted, _ = split_evict_slice(items, evict_pct, keep_min=1)
    return evicted if len(evicted) >= GROUP_MIN else list(items[:GROUP_MIN])


def _select_b0_eviction(
    b0: list[dict],
    spec: BucketSpec,
    *,
    total_msgs: int,
    total_limit: int,
    force: bool,
    all_msgs: list[dict] | None = None,
) -> list[dict]:
    """Отбирает старую порцию из B0 для сброса в B1 с учётом живых linger-скиллов до общего потолка."""
    if force:
        return _pick_force_evict(b0, spec.evict_pct)
    evicted, _ = split_evict_slice(b0, spec.evict_pct, keep_min=KEEP_MIN)
    warm_b0 = all_msgs is not None and len(all_msgs) > len(b0)
    if warm_b0 and len(b0) > spec.max_msgs:
        # При переполнении тёплого B0 по числу сообщений выталкиваем не меньше избытка сверх квоты, не заходя в KEEP_MIN.
        max_evict = max(0, len(b0) - KEEP_MIN)
        need = min(max_evict, len(b0) - spec.max_msgs)
        if len(evicted) < need and need > 0:
            taken = need
            if taken < max_evict:
                seam = (b0[taken - 1].get("role"), b0[taken].get("role"))
                if seam in (("user", "assistant"), ("tool_call", "tool")):
                    taken += 1
            evicted = b0[:taken]
    if not evicted or total_msgs > total_limit:
        return evicted
    ref_msgs = all_msgs if all_msgs is not None else b0
    ref_by_id = {m["_id"]: i for i, m in enumerate(ref_msgs) if m.get("_id") is not None}
    ref_by_obj = {id(m): i for i, m in enumerate(ref_msgs)}

    def _is_alive(m: dict) -> bool:
        mid = m.get("_id")
        idx = ref_by_id.get(mid) if mid is not None else None
        if idx is None:
            idx = ref_by_obj.get(id(m))
        return idx is not None and _linger_alive(ref_msgs, idx)

    if not any(_is_alive(m) for m in evicted):
        return evicted

    filtered = [m for m in evicted if not _is_alive(m)]
    if len(filtered) >= GROUP_MIN:
        return filtered
    if len(filtered) == 1:
        extra_pool = b0[len(evicted):max(len(evicted), len(b0) - KEEP_MIN)]
        extra = [m for m in extra_pool if not _is_alive(m)]
        if extra:
            return filtered + extra[: GROUP_MIN - 1]
        return filtered if (warm_b0 and len(b0) > spec.max_msgs) else []
    if warm_b0 and len(b0) > spec.max_msgs:
        pool = [m for m in b0[:max(0, len(b0) - KEEP_MIN)] if not _is_alive(m)]
        if len(pool) >= GROUP_MIN:
            return pool
    return evicted


def _split_chunk_channels(chunk: list[dict]) -> list[tuple[str, list[dict]]]:
    """Делит группу B0 на подгруппы по каналам (talk / thoughts) с сохранением порядка."""
    talk_part = [m for m in chunk if channel_of(m) == TALK]
    th_part = [m for m in chunk if channel_of(m) != TALK]
    out: list[tuple[str, list[dict]]] = []
    if talk_part:
        out.append((TALK, talk_part))
    if th_part:
        out.append((THOUGHTS_CHANNEL, th_part))
    return out


def _is_redundant_memory_thoughts(docs: list[dict]) -> bool:
    """True, если в thoughts-части только рутинные вызовы памяти (remember/list/update/forget) без <think> и прочих tool."""
    if not docs:
        return False
    seen_calls = 0
    for m in docs:
        role = m.get("role")
        if role == "tool_call":
            name = (m.get("tool_name") or m.get("tool") or m.get("name") or "").strip()
            if name not in REDUNDANT_MEMORY_THOUGHT_TOOLS:
                return False
            seen_calls += 1
        elif role == "tool":
            continue
        elif role == "assistant" and m.get("tool_calls") and not (m.get("content") or "").strip():
            for tc in m["tool_calls"]:
                name = ((tc.get("function") or {}).get("name") or "").strip()
                if name not in REDUNDANT_MEMORY_THOUGHT_TOOLS:
                    return False
                seen_calls += 1
        else:
            return False
    return seen_calls > 0


async def _evict_b0_to_b1(
    session_id: str,
    llm_config: dict,
    b0: list[dict],
    spec: BucketSpec,
    *,
    total_msgs: int,
    total_limit: int,
    force: bool,
    session_repo: SessionRepoProtocol,
    archive_repo: ArchiveRepoProtocol,
    summarizer: LLMSummarizer,
    thought_summarizer: LLMSummarizer | None,
    is_trivial_summary: Callable[[str], bool],
    planner: BufferPlanner | None,
    event_emit: EventEmitter | None,
    on_forget: Callable[[str, list[dict]], Awaitable[list]] | None,
    prior_chains: dict[str, list[str]],
    call_state: dict[str, int],
    all_msgs: list[dict] | None = None,
) -> tuple[int, list[dict]]:
    """Сжимает старые 60% бакета B0 в новые сводки уровня 1 (правый край B1), не трогая старый B1."""
    evicted = _select_b0_eviction(
        b0, spec, total_msgs=total_msgs, total_limit=total_limit, force=force, all_msgs=all_msgs,
    )
    if not evicted:
        return 0, []

    plan = await _plan_slice(evicted, 0, 1, llm_config, planner, session_id=session_id)
    if force and plan.defer:
        # Принудительное сжатие очищает B0 полностью: отложенные записи идут в группы на той же волне.
        deferred = sorted(plan.defer)
        groups = [list(g) for g in plan.groups]
        if len(deferred) == 1 and groups and len(groups[-1]) < GROUP_MAX:
            groups[-1].append(deferred[0])
        else:
            groups.append(deferred)
        plan = SlicePlan(
            ignore=plan.ignore,
            groups=groups,
            ignore_blocks=plan.ignore_blocks,
            defer=[],
        )
    defer_set = set(plan.defer)
    active_evicted = [evicted[i] for i in range(len(evicted)) if i not in defer_set]
    if not active_evicted:
        return 0, []

    with token_usage.usage_scope(session_id, token_usage.ROLE_SUMMARIZE):
        await _write_facts(session_id, active_evicted, on_forget, event_emit)
    archive_repo.archive_messages(session_id, active_evicted, reason="compressed")

    if plan.ignore:
        session_repo.hide_ids([evicted[i]["_id"] for i in plan.ignore], IGNORED_OFFTOPIC)

    effective: dict[int, dict] = {}
    for i, m in enumerate(evicted):
        if i in defer_set or i in plan.ignore:
            continue
        drop = plan.ignore_blocks.get(i)
        trimmed = strip_ignored_blocks(m, drop) if drop else m
        if trimmed is not None:
            effective[i] = trimmed

    jobs: list[tuple[str, list[dict]]] = []
    done = 0
    for grp in plan.groups:
        sub_docs = [effective[i] for i in grp if i in effective]
        if not sub_docs:
            continue
        talk_part = [m for m in sub_docs if channel_of(m) == TALK]
        th_part = [m for m in sub_docs if channel_of(m) != TALK]
        if has_talk(talk_part) and _is_redundant_memory_thoughts(th_part):
            # Рутинный remember/forget внутри группы разговора уже отражён в talk-сводке и в архиве.
            session_repo.delete_by_ids([m["_id"] for m in th_part])
            done += len(th_part)
            print(f"[Compress] dropped redundant memory tool_calls ({len(th_part)} msgs)")
            jobs.append((TALK, talk_part))
        else:
            jobs.extend(_split_chunk_channels(sub_docs))

    summary_docs: list[dict] = []
    for channel, chunk in jobs:
        prior_chain = prior_chains[channel]
        fn = summarizer if channel == TALK else thought_summarizer
        if fn is None or (channel == TALK and not has_talk(chunk)):
            why = "мысли без суммаризатора" if fn is None else "без реплик"
            session_repo.delete_by_ids([m["_id"] for m in chunk])
            done += len(chunk)
            print(f"[Compress] {why}, кусок без сводки ({len(chunk)} msgs)")
            continue

        call_state["calls"] += 1
        if event_emit is not None:
            event_emit(PROGRESS_EVENT, {
                "session": session_id, "stage": STAGE_CHUNK, "call": call_state["calls"],
                "calls": max(call_state["calls"], len(jobs)), "done": done, "total": len(active_evicted),
            })
        llm_msgs = [_to_llm_msg(m) for m in chunk]
        prior_text = MERGE_SEP.join(prior_chain[-MERGE_BACKGROUND:]) if prior_chain else ""
        with token_usage.usage_scope(session_id, token_usage.ROLE_SUMMARIZE):
            summary_text = await fn(llm_msgs, llm_config, prior_text)
        done += len(chunk)

        if is_trivial_summary(summary_text):
            session_repo.delete_by_ids([m["_id"] for m in chunk])
            print(f"[Compress] SKIP marker, dropped chunk ({len(chunk)} msgs)")
            continue

        first, rest = chunk[0], chunk[1:]
        ts_start, ts_end = first.get("timestamp"), chunk[-1].get("timestamp")
        time_from, time_to = _fmt_ts(ts_start), _fmt_ts(ts_end)
        time_range = format_time_range(ts_start, ts_end) or f"{_fmt_ts(ts_start, '%H:%M')}{RANGE_SEP}{_fmt_ts(ts_end, '%H:%M')}"
        ts_from, ts_to = _iso_ts(ts_start), _iso_ts(ts_end)

        prior_chain.append(summary_text)
        session_repo.upsert_summary(
            first["_id"], summary_text, time_from, time_to, time_range,
            compression_level=1,
            ts_from=ts_from, ts_to=ts_to, source_msgs=len(chunk),
            **({"channel": THOUGHTS_CHANNEL} if channel != TALK else {}),
        )
        session_repo.delete_by_ids([m["_id"] for m in rest])
        summary_docs.append({
            "agg_id": first.get("msg_id", ""),
            "del_ids": [m.get("msg_id", "") for m in rest],
            "time_from": time_from, "time_to": time_to, "time_range": time_range,
            "content": summary_text, "level": 1,
            **({SUMMARY_CHANNEL: THOUGHTS_CHANNEL} if channel != TALK else {}),
        })
    return len(active_evicted), summary_docs


async def _merge_bucket_groups(
    session_id: str,
    llm_config: dict,
    items: list[dict],
    src_level: int,
    dst_level: int,
    *,
    session_repo: SessionRepoProtocol,
    merger: LLMMerger,
    is_trivial_summary: Callable[[str], bool],
    planner: BufferPlanner | None,
    event_emit: EventEmitter | None,
    call_state: dict[str, int],
    force_single_group: bool = False,
    total_bucket_count: int | None = None,
    removed_from_src_out: list[int] | None = None,
) -> tuple[int, list[dict]]:
    """Сливает переполненную часть бакета Bl в сводки уровня dst_level, скрывая поглощённые в БД."""
    if len(items) < GROUP_MIN:
        return 0, []

    if force_single_group and len(items) > GROUP_MAX:
        plan = SlicePlan(ignore=[], groups=[list(range(len(items)))])
    else:
        plan = await _plan_slice(
            items,
            src_level,
            dst_level,
            llm_config,
            planner,
            session_id=session_id,
            total_bucket_count=total_bucket_count,
        )

    protect_floor = src_level >= PROTECTED_BUCKET_MIN_LEVEL
    same_level = src_level == dst_level
    current_bucket_count = total_bucket_count if total_bucket_count is not None else len(items)
    removed_from_src = 0

    if plan.ignore:
        session_repo.hide_ids([items[i]["_id"] for i in plan.ignore], IGNORED_OFFTOPIC)
        current_bucket_count -= len(plan.ignore)
        removed_from_src += len(plan.ignore)

    changed_docs: list[dict] = []
    merged_count = len(plan.ignore)
    kept_history: list[dict] = []

    for grp in plan.groups:
        sub = [items[i] for i in grp]
        texts: list[str] = []
        for idx in grp:
            drop = plan.ignore_blocks.get(idx)
            if drop:
                trimmed = strip_ignored_blocks(items[idx], drop)
                texts.append(trimmed["content"] if trimmed is not None else items[idx].get("content", ""))
            else:
                texts.append(items[idx].get("content", ""))

        if len(sub) == 1 and grp[0] not in plan.ignore_blocks:
            kept_history.append(sub[0])
            continue
        if len(sub) == 1:
            if protect_floor and not same_level and current_bucket_count - 1 < PROTECTED_SUMMARY_MIN_FLOOR:
                kept_history.append(sub[0])
                continue
            replaced = _replace_group(session_id, session_repo, sub, texts[0], dst_level)
            kept_history.append(replaced)
            if not same_level:
                current_bucket_count -= 1
                removed_from_src += 1
            changed_docs.append({
                "agg_id": sub[0].get("msg_id", ""), "del_ids": [],
                "time_from": replaced.get("time_from", ""), "time_to": replaced.get("time_to", ""),
                "time_range": replaced.get("time_range", ""), "content": texts[0], "level": dst_level,
                **({SUMMARY_CHANNEL: replaced[SUMMARY_CHANNEL]} if replaced.get(SUMMARY_CHANNEL) else {}),
            })
            merged_count += 1
            continue

        group_src_drop = (len(sub) - 1) if same_level else len(sub)
        if protect_floor and current_bucket_count - group_src_drop < PROTECTED_SUMMARY_MIN_FLOOR:
            kept_history.extend(sub)
            continue

        call_state["calls"] += 1
        if event_emit is not None:
            event_emit(PROGRESS_EVENT, {
                "session": session_id, "stage": STAGE_MERGE, "call": call_state["calls"],
                "calls": max(call_state["calls"], len(plan.groups)), "done": len(changed_docs), "total": len(plan.groups),
            })
        bg = MERGE_SEP.join(d.get("content", "") for d in kept_history[-MERGE_BACKGROUND:])
        with token_usage.usage_scope(session_id, token_usage.ROLE_SUMMARIZE):
            merged_text = await merger(texts, llm_config, bg)
        if is_trivial_summary(merged_text):
            sub_ch = _summary_channel_key(sub[0])
            same_ch_kept = [d for d in kept_history if _summary_channel_key(d) == sub_ch]
            if same_ch_kept and (not protect_floor or current_bucket_count - len(sub) >= PROTECTED_SUMMARY_MIN_FLOOR):
                keeper = same_ch_kept[-1]
            else:
                keeper = sub[0]
            span = joined_range(keeper, sub[-1])
            ts_to = sub[-1].get("ts_to") or _iso_ts(sub[-1].get("timestamp"))
            src_total = sum(max(1, int(d.get("source_msgs") or 1)) for d in sub if d is not keeper) + max(1, int(keeper.get("source_msgs") or 1))
            session_repo.extend_summary(keeper["_id"], sub[-1].get("time_to", ""), span, ts_to=ts_to, source_msgs=src_total)
            hidden = [d["_id"] for d in sub if d is not keeper]
            session_repo.hide_ids(hidden, REPEATS.format(msg_id=keeper.get("msg_id", "")))
            if keeper is sub[0]:
                kept_history.append({**keeper, "time_to": sub[-1].get("time_to", ""), "time_range": span, "ts_to": ts_to, "source_msgs": src_total})
            current_bucket_count -= len(hidden)
            removed_from_src += len(hidden)
            merged_count += len(hidden)
            continue

        merged = _replace_group(session_id, session_repo, sub, merged_text, dst_level)
        kept_history.append(merged)
        current_bucket_count -= group_src_drop
        removed_from_src += group_src_drop
        changed_docs.append({
            "agg_id": sub[0].get("msg_id", ""),
            "del_ids": [d.get("msg_id", "") for d in sub[1:]],
            "time_from": merged.get("time_from", ""), "time_to": merged.get("time_to", ""),
            "time_range": merged.get("time_range", ""), "content": merged_text, "level": dst_level,
            **({SUMMARY_CHANNEL: merged[SUMMARY_CHANNEL]} if merged.get(SUMMARY_CHANNEL) else {}),
        })
        merged_count += len(sub)
    if removed_from_src_out is not None:
        removed_from_src_out[0] = removed_from_src
    return merged_count, changed_docs


async def _local_compact_bucket(
    session_id: str,
    llm_config: dict,
    items: list[dict],
    spec: BucketSpec,
    *,
    session_repo: SessionRepoProtocol,
    archive_repo: ArchiveRepoProtocol | None,
    merger: LLMMerger,
    is_trivial_summary: Callable[[str], bool],
    local_planner: LocalCompactor,
    event_emit: EventEmitter | None,
    call_state: dict[str, int],
) -> tuple[int, list[dict]]:
    """Шаг A: локальное сжатие снизу вверх внутри переполненного бакета Bl без трогания старого верха."""
    slot_cap = local_slot_cap(spec)
    try:
        with token_usage.usage_scope(session_id, token_usage.ROLE_SUMMARIZE):
            raw_plan = await local_planner(items, spec, slot_cap, llm_config)
    except Exception as e:
        print(f"[Compress/local] B{spec.level} fallback: {type(e).__name__}: {e}")
        return 0, []
    plan = validate_local_compact_plan(raw_plan, items, spec, slot_cap)
    if plan is None:
        if raw_plan is not None:
            print(f"[Compress/local] B{spec.level} rejected raw_plan={raw_plan!r}, fallback")
        return 0, []
    plan = _enforce_local_bucket_floor(plan, items, spec.level)
    if not plan.ignore and not plan.ignore_blocks and not plan.groups:
        return 0, []

    changed_docs: list[dict] = []
    changed_cnt = 0
    if plan.ignore:
        session_repo.hide_ids([items[i]["_id"] for i in plan.ignore], IGNORED_OFFTOPIC)
        changed_cnt += len(plan.ignore)

    for idx, drop_idx in sorted(plan.ignore_blocks.items()):
        orig = items[idx]
        replaced = cut_message_blocks(
            session_id, orig, drop_idx, session_repo=session_repo, archive_repo=archive_repo,
        )
        changed_cnt += 1
        if replaced is not None:
            changed_docs.append({
                "agg_id": orig.get("msg_id", ""), "del_ids": [],
                "time_from": replaced.get("time_from", ""), "time_to": replaced.get("time_to", ""),
                "time_range": replaced.get("time_range", ""), "content": replaced.get("content", ""), "level": spec.level,
                **({SUMMARY_CHANNEL: replaced[SUMMARY_CHANNEL]} if replaced.get(SUMMARY_CHANNEL) else {}),
            })

    for grp in plan.groups:
        sub = [items[i] for i in grp]
        call_state["calls"] += 1
        if event_emit is not None:
            event_emit(PROGRESS_EVENT, {
                "session": session_id, "stage": STAGE_MERGE, "call": call_state["calls"],
                "calls": max(call_state["calls"], len(plan.groups)), "done": len(changed_docs), "total": len(plan.groups),
            })
        bg = MERGE_SEP.join(items[k].get("content", "") for k in range(max(0, grp[0] - MERGE_BACKGROUND), grp[0]))
        with token_usage.usage_scope(session_id, token_usage.ROLE_SUMMARIZE):
            merged_text = await merger([d.get("content", "") for d in sub], llm_config, bg)
        if is_trivial_summary(merged_text):
            keeper = sub[0]
            span = joined_range(keeper, sub[-1])
            ts_to = sub[-1].get("ts_to") or _iso_ts(sub[-1].get("timestamp"))
            src_total = sum(max(1, int(d.get("source_msgs") or 1)) for d in sub)
            session_repo.extend_summary(keeper["_id"], sub[-1].get("time_to", ""), span, ts_to=ts_to, source_msgs=src_total)
            hidden = [d["_id"] for d in sub[1:]]
            session_repo.hide_ids(hidden, REPEATS.format(msg_id=keeper.get("msg_id", "")))
            changed_cnt += len(hidden)
            continue
        merged = _replace_group(session_id, session_repo, sub, merged_text, spec.level)
        changed_docs.append({
            "agg_id": sub[0].get("msg_id", ""),
            "del_ids": [d.get("msg_id", "") for d in sub[1:]],
            "time_from": merged.get("time_from", ""), "time_to": merged.get("time_to", ""),
            "time_range": merged.get("time_range", ""), "content": merged_text, "level": spec.level,
            **({SUMMARY_CHANNEL: merged[SUMMARY_CHANNEL]} if merged.get(SUMMARY_CHANNEL) else {}),
        })
        changed_cnt += len(sub)
    return changed_cnt, changed_docs


async def _merge_bucket_by_channels(
    session_id: str,
    llm_config: dict,
    items: list[dict],
    evicted: list[dict],
    src_level: int,
    dst_level: int,
    *,
    session_repo: SessionRepoProtocol,
    merger: LLMMerger,
    is_trivial_summary: Callable[[str], bool],
    planner: BufferPlanner | None,
    event_emit: EventEmitter | None,
    call_state: dict[str, int],
) -> tuple[int, list[dict]]:
    """Сливает выталкиваемый срез раздельно по каналам talk/thoughts с живым учётом остатка бакета."""
    talk_part = [d for d in evicted if _summary_channel_key(d) == TALK]
    th_part = [d for d in evicted if _summary_channel_key(d) == THOUGHTS_CHANNEL]
    total_changed, docs = 0, []
    remaining_bucket_count = len(items)

    for part in (talk_part, th_part):
        if len(part) < GROUP_MIN:
            continue
        if src_level >= PROTECTED_BUCKET_MIN_LEVEL and remaining_bucket_count <= PROTECTED_SUMMARY_MIN_FLOOR:
            break
        eff_part = part
        if src_level >= PROTECTED_BUCKET_MIN_LEVEL and src_level != dst_level:
            max_evict_here = max(0, remaining_bucket_count - PROTECTED_SUMMARY_MIN_FLOOR)
            if max_evict_here < GROUP_MIN:
                continue
            eff_part = part[:max_evict_here]
        removed_box = [0]
        cnt, ch_docs = await _merge_bucket_groups(
            session_id, llm_config, eff_part, src_level, dst_level,
            session_repo=session_repo, merger=merger, is_trivial_summary=is_trivial_summary,
            planner=planner, event_emit=event_emit, call_state=call_state,
            total_bucket_count=remaining_bucket_count,
            removed_from_src_out=removed_box,
        )
        total_changed += cnt
        docs.extend(ch_docs)
        remaining_bucket_count = max(0, remaining_bucket_count - removed_box[0])

    if total_changed == 0 and len(talk_part) < GROUP_MIN and len(th_part) < GROUP_MIN:
        if len({_summary_channel_key(d) for d in evicted}) == 1:
            total_changed, docs = await _merge_bucket_groups(
                session_id, llm_config, evicted, src_level, dst_level,
                session_repo=session_repo, merger=merger, is_trivial_summary=is_trivial_summary,
                planner=planner, event_emit=event_emit, call_state=call_state,
                total_bucket_count=remaining_bucket_count,
            )
    return total_changed, docs


async def _evict_upper_bucket(
    session_id: str,
    llm_config: dict,
    items: list[dict],
    spec: BucketSpec,
    max_level: int,
    *,
    session_repo: SessionRepoProtocol,
    archive_repo: ArchiveRepoProtocol | None = None,
    merger: LLMMerger,
    is_trivial_summary: Callable[[str], bool],
    planner: BufferPlanner | None,
    local_planner: LocalCompactor | None = None,
    event_emit: EventEmitter | None,
    call_state: dict[str, int],
) -> tuple[int, list[dict]]:
    """Шаг A: локальное сжатие снизу вверх в Bl; Шаг B: если всё ещё переполнен — сброс старых 60% в B{l+1}."""
    dst_level = min(max_level, spec.level + 1)
    local_cnt, local_docs = 0, []
    if local_planner is not None and len(items) >= GROUP_MIN:
        local_cnt, local_docs = await _local_compact_bucket(
            session_id, llm_config, items, spec,
            session_repo=session_repo, archive_repo=archive_repo, merger=merger,
            is_trivial_summary=is_trivial_summary, local_planner=local_planner,
            event_emit=event_emit, call_state=call_state,
        )
        if local_cnt > 0:
            refreshed = [
                m for m in session_repo.get_all_for_compression(session_id)
                if m.get("role") == "summary" and bucket_level_of(m, max_level) == spec.level
            ]
            if len(refreshed) <= spec.max_msgs and sum(message_tokens(m) for m in refreshed) <= spec.max_tokens:
                return local_cnt, local_docs
            items = refreshed

    if spec.level >= PROTECTED_BUCKET_MIN_LEVEL and len(items) <= PROTECTED_SUMMARY_MIN_FLOOR:
        return local_cnt, local_docs

    if spec.level == max_level:
        evicted = _pick_b3_bottom_slice(items, spec.max_msgs)
        if len(evicted) < GROUP_MIN:
            return local_cnt, local_docs
        ev_cnt, ev_docs = await _merge_bucket_groups(
            session_id, llm_config, evicted, spec.level, max_level,
            session_repo=session_repo, merger=merger, is_trivial_summary=is_trivial_summary,
            planner=planner, event_emit=event_emit, call_state=call_state,
            total_bucket_count=len(items),
        )
        return local_cnt + ev_cnt, local_docs + ev_docs

    keep_min = PROTECTED_SUMMARY_MIN_FLOOR if spec.level >= PROTECTED_BUCKET_MIN_LEVEL else 1
    evicted, _ = split_evict_slice(items, spec.evict_pct, keep_min=keep_min)
    if len(evicted) < GROUP_MIN:
        return local_cnt, local_docs

    total_changed, docs = await _merge_bucket_by_channels(
        session_id, llm_config, items, evicted, spec.level, dst_level,
        session_repo=session_repo, merger=merger, is_trivial_summary=is_trivial_summary,
        planner=planner, event_emit=event_emit, call_state=call_state,
    )
    return local_cnt + total_changed, local_docs + docs


async def _promote_upper_bucket(
    session_id: str,
    llm_config: dict,
    items: list[dict],
    spec: BucketSpec,
    dst_level: int,
    *,
    session_repo: SessionRepoProtocol,
    merger: LLMMerger,
    is_trivial_summary: Callable[[str], bool],
    planner: BufferPlanner | None,
    event_emit: EventEmitter | None,
    call_state: dict[str, int],
) -> tuple[int, list[dict]]:
    """Форсированный сдвиг старой порции n (60%, минимум 2; на B2+ с соблюдением пола >=3) бакета Bl на уровень dst_level."""
    if spec.level >= PROTECTED_BUCKET_MIN_LEVEL:
        if len(items) <= PROTECTED_SUMMARY_MIN_FLOOR:
            return 0, []
        evicted, _ = split_evict_slice(items, spec.evict_pct, keep_min=PROTECTED_SUMMARY_MIN_FLOOR)
        if len(evicted) < GROUP_MIN and len(items) - GROUP_MIN >= PROTECTED_SUMMARY_MIN_FLOOR:
            evicted = list(items[:GROUP_MIN])
    else:
        evicted = _pick_force_evict(items, spec.evict_pct)
    if len(evicted) < GROUP_MIN:
        return 0, []
    return await _merge_bucket_by_channels(
        session_id, llm_config, items, evicted, spec.level, dst_level,
        session_repo=session_repo, merger=merger, is_trivial_summary=is_trivial_summary,
        planner=planner, event_emit=event_emit, call_state=call_state,
    )


async def compress_session_history(
    session_id: str,
    llm_config: dict,
    *,
    session_repo: SessionRepoProtocol,
    archive_repo: ArchiveRepoProtocol,
    meta_repo: MetaRepoProtocol,
    summarizer: LLMSummarizer,
    is_trivial_summary: Callable[[str], bool],
    event_emit: EventEmitter | None = None,
    force: bool = False,
    on_forget: Callable[[str, list[dict]], Awaitable[list]] | None = None,
    merger: LLMMerger | None = None,
    thought_summarizer: LLMSummarizer | None = None,
    planner: BufferPlanner | None = None,
    local_planner: LocalCompactor | None = None,
    buckets: tuple[BucketSpec, ...] | None = None,
) -> str:
    """Каскадное сжатие по матрице бакетов B0 -> B1 -> B2 -> B3: при переполнении сначала локальное сжатие в Bl,
    затем сброс старых 60% выше; при force=True — форсированная лавина сдвига вверх (B2->B3, B1->B2, B0->B1)."""
    specs = buckets or build_bucket_matrix()
    total_limit = sum(s.max_msgs for s in specs)
    max_level = specs[-1].level

    all_msgs = session_repo.get_all_for_compression(session_id)
    regular_msgs = [m for m in all_msgs if m.get("role") != "summary"]
    parts_init = partition_buckets(all_msgs, specs)
    can_force_upper = (
        force and merger is not None and any(len(parts_init[s.level]) >= GROUP_MIN for s in specs[1:])
    )
    least = GROUP_MIN if force else KEEP_MIN + 1
    if (
        len(regular_msgs) < least
        and len(all_msgs) <= total_limit
        and not any(bucket_overflow(all_msgs, specs).values())
        and not can_force_upper
    ):
        return f"Нечего сжимать: {len(regular_msgs)} сообщений (нужно ≥ {least})"

    removed = dedupe_recent_messages(session_id, regular_msgs, session_repo, archive_repo)
    if removed:
        all_msgs = session_repo.get_all_for_compression(session_id)
        regular_msgs = [m for m in all_msgs if m.get("role") != "summary"]
        parts_init = partition_buckets(all_msgs, specs)
        can_force_upper = (
            force and merger is not None and any(len(parts_init[s.level]) >= GROUP_MIN for s in specs[1:])
        )
        if len(regular_msgs) < least and not any(bucket_overflow(all_msgs, specs).values()) and not can_force_upper:
            return f"После дедупа осталось {len(regular_msgs)} сообщ., нечего сжимать"

    if not force and _compress_hashes.get(session_id) == _ids_hash(all_msgs):
        return "Контекст уже сжат (нет новых сообщений)"

    if not force and not any(bucket_overflow(all_msgs, specs).values()):
        return f"Окно стабильно: {len(all_msgs)} сообщений в пределах матрицы (L={total_limit})"

    prior_chains: dict[str, list[str]] = {
        TALK: [str(d.get("content") or "") for d in session_repo.active_summaries(session_id, TALK) if str(d.get("content") or "").strip()],
        THOUGHTS_CHANNEL: [str(d.get("content") or "") for d in session_repo.active_summaries(session_id, THOUGHTS_CHANNEL) if str(d.get("content") or "").strip()],
    }

    compressed_msgs = 0
    merged_summaries = 0
    all_summary_payload: list[dict] = []
    call_state = {"calls": 0}
    max_rounds = len(specs) + 2

    if force:
        # Явная команда запускает лавину сверху вниз (B2->B3, B1->B2, B0->B1), не перемалывая свежий B0 сразу в B3.
        if merger is not None:
            for spec in reversed(specs[1:-1]):
                all_msgs = session_repo.get_all_for_compression(session_id)
                parts = partition_buckets(all_msgs, specs)
                if len(parts[spec.level]) < GROUP_MIN:
                    continue
                cnt, docs = await _promote_upper_bucket(
                    session_id, llm_config, parts[spec.level], spec, spec.level + 1,
                    session_repo=session_repo, merger=merger,
                    is_trivial_summary=is_trivial_summary, planner=planner,
                    event_emit=event_emit, call_state=call_state,
                )
                if cnt > 0:
                    merged_summaries += cnt
                    all_summary_payload.extend(docs)

        all_msgs = session_repo.get_all_for_compression(session_id)
        parts = partition_buckets(all_msgs, specs)
        if len(parts[0]) >= GROUP_MIN:
            cnt, docs = await _evict_b0_to_b1(
                session_id, llm_config, parts[0], specs[0],
                total_msgs=len(all_msgs), total_limit=total_limit, force=True,
                session_repo=session_repo, archive_repo=archive_repo,
                summarizer=summarizer, thought_summarizer=thought_summarizer,
                is_trivial_summary=is_trivial_summary, planner=planner,
                event_emit=event_emit, on_forget=on_forget,
                prior_chains=prior_chains, call_state=call_state, all_msgs=all_msgs,
            )
            if cnt > 0:
                compressed_msgs += cnt
                all_summary_payload.extend(docs)

        if compressed_msgs == 0 and merged_summaries == 0 and merger is not None:
            all_msgs = session_repo.get_all_for_compression(session_id)
            parts = partition_buckets(all_msgs, specs)
            b3_items = parts[max_level]
            evicted = _pick_b3_bottom_slice(b3_items, specs[-1].max_msgs)
            if len(evicted) >= GROUP_MIN:
                cnt, docs = await _merge_bucket_groups(
                    session_id, llm_config, evicted, max_level, max_level,
                    session_repo=session_repo, merger=merger,
                    is_trivial_summary=is_trivial_summary, planner=planner,
                    event_emit=event_emit, call_state=call_state,
                    total_bucket_count=len(b3_items),
                )
                if cnt > 0:
                    merged_summaries += cnt
                    all_summary_payload.extend(docs)

    for _round_idx in range(max_rounds):
        all_msgs = session_repo.get_all_for_compression(session_id)
        if not any(bucket_overflow(all_msgs, specs).values()):
            break
        progressed = False
        for spec in specs:
            all_msgs = session_repo.get_all_for_compression(session_id)
            parts = partition_buckets(all_msgs, specs)
            overflow = bucket_overflow(all_msgs, specs)

            if spec.level == 0:
                if not overflow[0]:
                    continue
                cnt, docs = await _evict_b0_to_b1(
                    session_id, llm_config, parts[0], spec,
                    total_msgs=len(all_msgs), total_limit=total_limit, force=False,
                    session_repo=session_repo, archive_repo=archive_repo,
                    summarizer=summarizer, thought_summarizer=thought_summarizer,
                    is_trivial_summary=is_trivial_summary, planner=planner,
                    event_emit=event_emit, on_forget=on_forget,
                    prior_chains=prior_chains, call_state=call_state, all_msgs=all_msgs,
                )
                if cnt > 0:
                    compressed_msgs += cnt
                    all_summary_payload.extend(docs)
                    progressed = True
            else:
                if not overflow[spec.level] or merger is None:
                    continue
                cnt, docs = await _evict_upper_bucket(
                    session_id, llm_config, parts[spec.level], spec, max_level,
                    session_repo=session_repo, archive_repo=archive_repo,
                    merger=merger, is_trivial_summary=is_trivial_summary,
                    planner=planner, local_planner=local_planner,
                    event_emit=event_emit, call_state=call_state,
                )
                if cnt > 0:
                    merged_summaries += cnt
                    all_summary_payload.extend(docs)
                    progressed = True

        all_msgs = session_repo.get_all_for_compression(session_id)
        if not progressed or not any(bucket_overflow(all_msgs, specs).values()):
            break

    meta_repo.delete(session_id)
    remaining = session_repo.get_all_for_compression(session_id)
    _compress_hashes[session_id] = _ids_hash(remaining)

    if event_emit is not None and (compressed_msgs > 0 or merged_summaries > 0 or all_summary_payload):
        event_emit("context_compressed", {
            "session": session_id,
            "total_msgs": len(remaining),
            "summaries": all_summary_payload,
        })

    if compressed_msgs == 0 and merged_summaries == 0:
        return f"Окно стабильно: {len(remaining)} сообщений (L={total_limit})"
    parts_msg = [f"Сжато: {compressed_msgs} сообщений → {sum(1 for d in all_summary_payload if d.get('level', 1) == 1)} резюме."]
    if merged_summaries:
        parts_msg.append(f"Каскад бакетов: объединено {merged_summaries} сводок.")
    parts_msg.append(f"В БД: {len(remaining)} записей.")
    return " ".join(parts_msg)


# ─── Семантическая компрессия с пулом заготовок (#104) ────────────────────────

def _to_semantic_llm_msg(m: dict) -> dict:
    """Нормализовать сообщение для OpenAI-совместимого вызова (role='summary' -> 'user')."""
    msg = _to_llm_msg(m)
    role = str(msg.get("role") or "user")
    content = str(msg.get("content") or "")
    if role not in ("system", "user", "assistant"):
        if role == "summary":
            lvl = bucket_level_of(m)
            prefix = f"[Сводка B{lvl}] "
            if not content.startswith("[Сводка"):
                content = prefix + content
        return {"role": "user", "content": content}
    return {"role": role, "content": content}


def _extract_doc_topics(doc: dict) -> tuple[str, ...]:
    raw = doc.get("topics")
    if isinstance(raw, str):
        parts = [raw]
    elif isinstance(raw, (list, tuple)):
        parts = [str(p) for p in raw]
    else:
        return ()
    out: list[str] = []
    for p in parts:
        t = p.strip().lower()
        if t and t not in out:
            out.append(t)
    return tuple(out)


def build_chunk_items(msgs: list[dict], *, max_level: int = 3) -> list[ChunkItem]:
    """Преобразовать записи сессии в снимок ChunkItem для семантической компрессии."""
    items: list[ChunkItem] = []
    for idx, doc in enumerate(msgs):
        slug = str(doc.get("msg_id") or doc.get("_id") or f"idx_{idx}")
        text = (doc.get("content") or "") if doc.get("role") == "summary" else _to_llm_msg(doc)["content"]
        items.append(
            ChunkItem(
                slug=slug,
                index=idx,
                bucket=bucket_level_of(doc, max_level=max_level),
                role=str(doc.get("role") or "user"),
                tokens=message_tokens(doc),
                text=text,
                timestamp=_iso_ts(doc.get("timestamp")),
                topics=_extract_doc_topics(doc),
                pinned=bool(doc.get("pinned")),
                ref_count=int(doc.get("ref_count") or 0),
                protected=bool(doc.get("protected")),
            )
        )
    return items


def _commit_semantic_block(
    session_id: str,
    block,
    group_docs: list[dict],
    *,
    session_repo: SessionRepoProtocol,
    archive_repo: ArchiveRepoProtocol,
) -> dict:
    """Архивировать оригиналы и атомарно подменить группу на готовый текст блока (0 LLM-вызовов)."""
    archive_repo.archive_messages(session_id, group_docs, reason="semantic_compressed")
    first, last = group_docs[0], group_docs[-1]
    ch = _summary_channel_for_group(group_docs)
    ts_from = first.get("ts_from") or _iso_ts(first.get("timestamp"))
    ts_to = last.get("ts_to") or _iso_ts(last.get("timestamp"))
    tr = joined_range(first, last)
    if not tr.strip(RANGE_SEP).strip():
        tr = format_time_range(ts_from, ts_to)
    src_msgs = sum(max(1, int(d.get("source_msgs") or 1)) for d in group_docs)
    merged = {
        "session_id": session_id,
        "msg_id": block.merged_id,
        "timestamp": first.get("timestamp"),
        "role": "summary",
        "is_summary": True,
        "content": block.text,
        "compression_level": block.dst_bucket,
        "time_from": first.get("time_from") or _fmt_ts(first.get("timestamp")),
        "time_to": last.get("time_to") or _fmt_ts(last.get("timestamp")),
        "time_range": tr,
        "ts_from": ts_from,
        "ts_to": ts_to,
        "source_msgs": src_msgs,
        "topics": list(block.topics),
        **({SUMMARY_CHANNEL: ch} if ch else {}),
    }
    merged["_id"] = session_repo.insert_summary(merged)
    session_repo.hide_ids([d["_id"] for d in group_docs], MERGED_INTO.format(msg_id=block.merged_id))
    return merged


async def run_semantic_compression(
    session_id: str,
    llm_config: dict | None,
    *,
    session_repo: SessionRepoProtocol,
    archive_repo: ArchiveRepoProtocol,
    meta_repo: MetaRepoProtocol | None,
    llm_call: Callable[[list[dict]], Awaitable[str]] | None = None,
    base_messages: list[dict] | None = None,
    token_budget: int | None = None,
    target_tokens: int | None = None,
    dry_run: bool = False,
    refresh: bool = False,
    buckets: tuple[BucketSpec, ...] | None = None,
    event_emit: EventEmitter | None = None,
    fallback_compress_fn: Callable[[], Awaitable[str]] | None = None,
) -> dict:
    """Семантическая компрессия с пулом заготовок по бакетам и границам (#104).

    Пул-сначала: если кэшированный пул покрывает дефицит (или окно уже в цели),
    подмена выполняется детерминированно с 0 вызовов LLM. Хвостовой temp-вызов
    LLM добавляется последним сообщением в копию base_messages и никогда не
    пишется в session_repo.
    """
    del llm_config  # используется внутри замыкания llm_call
    specs = buckets or live_bucket_matrix()
    max_level = specs[-1].level
    msgs = session_repo.get_all_for_compression(session_id)
    if len(msgs) < 2:
        return {
            "ok": True,
            "mutated": False,
            "llm_called": False,
            "from_pool": False,
            "pool_remaining": 0,
            "pool_scopes": {},
            "applied": [],
            "line": [str(m.get("msg_id") or m.get("_id") or "") for m in msgs],
            "result": None,
            "audit": None,
        }

    chunks = build_chunk_items(msgs, max_level=max_level)
    budget = token_budget if token_budget is not None else sum(s.max_tokens for s in specs)
    target = target_tokens if target_tokens is not None else int(budget * 0.8)
    tokens_before = sum(c.tokens for c in chunks)

    cached_pool = None if refresh else _semantic_pools.get(session_id)
    use_pool = (
        cached_pool is not None
        and (
            tokens_before <= target
            or cached_pool.can_cover_deficit(chunks, target_tokens=target)
            or llm_call is None
        )
    )

    llm_called = False
    from_pool = False
    fallback_called = False
    audit = None

    if use_pool and cached_pool is not None:
        from_pool = True
        full_pool = cached_pool
        try:
            result, remaining_pool = plan_from_pool(
                cached_pool,
                chunks,
                token_budget=budget,
                target_tokens=target,
            )
        except ConservationViolationError as exc:
            return {"ok": False, "error": str(exc), "mutated": False, "llm_called": False, "from_pool": True, "fallback_called": False}
    else:
        if llm_call is None:
            return {
                "ok": False,
                "error": "Пул заготовок пуст или недостаточен, а llm_call не передан",
                "mutated": False,
                "llm_called": False,
                "from_pool": False,
                "fallback_called": False,
            }
        tail_msg = build_tail_analysis_message(chunks, token_budget=budget, target_tokens=target)
        call_messages = (
            list(base_messages)
            if base_messages is not None
            else [_to_semantic_llm_msg(m) for m in msgs]
        )
        call_messages.append(tail_msg)
        llm_called = True
        raw_reply = await llm_call(call_messages)
        try:
            full_pool, audit = parse_and_build_pool(
                raw_reply,
                chunks,
                session_id=session_id,
                created_at=datetime.utcnow().isoformat(timespec="seconds"),
            )
            result, remaining_pool = select_from_pool(
                full_pool,
                chunks,
                token_budget=budget,
                target_tokens=target,
            )
            # Узкий дозапрос склейки, если первый проход не дал годного блока под дефицит.
            if not result.within_budget:
                fb_slice = select_fallback_slice(full_pool, chunks)
                if fb_slice:
                    fallback_called = True
                    fb_raw = await llm_call([build_narrow_merge_message(fb_slice)])
                    fb_block = parse_narrow_block(fb_raw, fb_slice, full_pool)
                    if fb_block is not None:
                        full_pool = SemanticPool(
                            session_id=full_pool.session_id,
                            chunks=full_pool.chunks,
                            scores=full_pool.scores,
                            blocks=(*full_pool.blocks, fb_block),
                            model_line=full_pool.model_line,
                            distant_links=full_pool.distant_links,
                            created_at=full_pool.created_at,
                        )
                        result, remaining_pool = select_from_pool(
                            full_pool,
                            chunks,
                            token_budget=budget,
                            target_tokens=target,
                        )
        except (ValueError, ConservationViolationError) as exc:
            if not dry_run and fallback_compress_fn is not None:
                summary = await fallback_compress_fn()
                return {
                    "ok": True,
                    "mutated": True,
                    "llm_called": True,
                    "from_pool": False,
                    "fallback_called": True,
                    "fallback_mode": "standard",
                    "fallback_reason": str(exc),
                    "fallback_summary": summary,
                    "pool_remaining": 0,
                    "pool_scopes": {},
                    "applied": [],
                    "line": [],
                    "result": None,
                    "audit": None,
                }
            return {
                "ok": False,
                "error": str(exc),
                "mutated": False,
                "llm_called": True,
                "from_pool": False,
                "fallback_called": fallback_called,
            }

    if dry_run:
        if llm_called:
            # Сохраняем полный пул до расхода, чтобы следующий dry_run=False применился за 0 LLM-вызовов.
            _semantic_pools[session_id] = full_pool
        scopes = {k: len(v) for k, v in full_pool.blocks_by_scope(chunks).items()}
        return {
            "ok": True,
            "mutated": False,
            "llm_called": llm_called,
            "from_pool": from_pool,
            "fallback_called": fallback_called,
            "pool_remaining": len(full_pool.blocks),
            "pool_scopes": scopes,
            "applied": [b.slug for b in result.applied],
            "line": list(result.line),
            "result": result,
            "audit": audit,
        }

    if not result.applied:
        _semantic_pools[session_id] = remaining_pool
        scopes = {k: len(v) for k, v in remaining_pool.blocks_by_scope(chunks).items()}
        return {
            "ok": True,
            "mutated": False,
            "llm_called": llm_called,
            "from_pool": from_pool,
            "fallback_called": fallback_called,
            "pool_remaining": len(remaining_pool.blocks),
            "pool_scopes": scopes,
            "applied": [],
            "line": list(result.line),
            "result": result,
            "audit": audit,
        }

    by_slug = {str(doc.get("msg_id") or doc.get("_id") or f"idx_{idx}"): doc for idx, doc in enumerate(msgs)}
    applied_payload: list[dict] = []
    for block in result.applied:
        group_docs = [by_slug[s] for s in block.sources if s in by_slug]
        if len(group_docs) != len(block.sources):
            return {
                "ok": False,
                "error": f"Не найдены все исходные записи для блока {block.slug}",
                "mutated": False,
                "llm_called": llm_called,
                "from_pool": from_pool,
            }
        merged = _commit_semantic_block(
            session_id,
            block,
            group_docs,
            session_repo=session_repo,
            archive_repo=archive_repo,
        )
        applied_payload.append({
            "block": block.slug,
            "msg_id": merged["msg_id"],
            "level": block.dst_bucket,
            "scope": block.scope,
            "sources": list(block.sources),
            "topics": list(block.topics),
            "text": block.text,
        })

    if meta_repo is not None:
        meta_repo.delete(session_id)
    _semantic_pools[session_id] = remaining_pool

    after_msgs = session_repo.get_all_for_compression(session_id)
    after_chunks = build_chunk_items(after_msgs, max_level=max_level)
    scopes = {k: len(v) for k, v in remaining_pool.blocks_by_scope(after_chunks).items()}
    if event_emit is not None:
        event_emit("context_compressed", {
            "session": session_id,
            "total_msgs": len(after_msgs),
            "summaries": applied_payload,
        })

    return {
        "ok": True,
        "mutated": True,
        "llm_called": llm_called,
        "from_pool": from_pool,
        "fallback_called": fallback_called,
        "pool_remaining": len(remaining_pool.blocks),
        "pool_scopes": scopes,
        "applied": [b.slug for b in result.applied],
        "applied_details": applied_payload,
        "line": list(result.line),
        "result": result,
        "audit": audit,
    }
