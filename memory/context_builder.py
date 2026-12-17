"""Единый 10-секционный сборщик контекста SAM с сохранением KV-кэша и физическим разделением треда и доски (#47).

Порядок блоков (строго от самого стабильного к самому изменчивому):
- Кэшируемая статика (`role: system`):
  - `1a. identity` — душа и характер (`IDENTITY`, `CHARACTER`, `TONE`)
  - `1b. rules` — правила поведения и безопасности (`SAM.md`, `GUARD_SECRET_RULES`)
  - `1c. household` — состав дома и личный слой (`data/SAM.md`)
  - `1d. infra` — компактное описание инфры и как получить функции (`--help`, `tool_search`, `load_skill`)
  - `2.  pinned` — закреплённые слоты `WorkingBoard` (`pinned=True`, в пределах квоты)
- Кэшируемая линия треда (фиксирована по потолкам, обновляется в паузах):
  - `3.  summaries` — сводки `talk` + `thoughts` (или `<omitted: isolated workflow>` / `<unavailable>`)
  - `4.  thread` — `chat_turns` (или `mirror_turns` при аварии хранилища — физически отдельно от `[5]`)
- Динамический хвост (`role: user`, не ломает KV-кэш блоков `1..4`):
  - `5.  board_blobs` — незакреплённые слоты `WorkingBoard` (выводы тулзов, файлы, большие копипасты) + `toc()`
  - `6.  recommendations` — `rag`, `archive`, подсказки скиллов/тулзов (активно почти всегда, и в `alone`-workflow)
  - `6b. pinned_bottom` — горячий фокус внизу (`pin_down`), редактируемый перед ходом без сброса KV-кэша [1..4]
  - `7.  turn_context` — `memory_pressure_line`, `time_line`, `session_break`, `own_work`, `dialogue_notes`, сообщение
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable

from common.env import env_int
from cortex.core.task_compaction import offload_tool_result
from cortex.core.working_board import PIN_TOP, WorkingBoard

MODE_NORMAL = "normal"
MODE_ISOLATED_WORKFLOW = "isolated_workflow"
MODE_MIRROR_FALLBACK = "mirror_fallback"

PLACEHOLDER_OMITTED_WORKFLOW = "<omitted: isolated workflow turn>"
PLACEHOLDER_UNAVAILABLE = "<unavailable: thread storage offline>"
PLACEHOLDER_MIRROR_NOTE = "<fallback: Thread Mirror active>"

DEFAULT_INGEST_BLOB_CHARS = env_int("SAM_INGEST_BLOB_CHARS", 4_000)
SUMMARIES_HEADER = "[Сжатая история предыдущего диалога]:"
RAG_HEADER = "Из памяти (используй активно):"


@dataclass(frozen=True)
class ContextBlock:
    """Один именованный блок собранного контекста (удобно инспектировать и замерять бюджет)."""

    name: str
    role: str
    content: str
    cacheable: bool = False


@dataclass
class ContextInput:
    """Входные данные для сборки контекста хода (источник треда абстрагирован от БД)."""

    # Кэшируемая статика [1a..1d]
    identity: str = ""
    rules: tuple[str, ...] = ()
    household: str = ""
    infra: str = ""

    # Рабочая доска (даёт [2] pinned и [5] blobs без дублирования)
    board: WorkingBoard | None = None

    # Линия треда [3..4]
    thread_mode: str = MODE_NORMAL
    workflow_name: str = ""
    summaries: tuple[str, ...] = ()
    chat_turns: list[dict[str, Any]] = field(default_factory=list)
    mirror_turns: list[dict[str, Any]] = field(default_factory=list)

    # Рекомендации к ходу [6]
    rag: str = ""
    archive: str = ""
    tool_hints: str = ""

    # Контекст текущего хода [7]
    incoming_rate_per_min: float = 0.0
    active_channels: tuple[str, ...] = ()
    time_line: str = ""
    session_break: str = ""
    own_work: str = ""
    dialogue_notes: str = ""
    message: str = ""


def ingest_to_board_or_inline(
    text: str,
    board: WorkingBoard | None,
    *,
    source_hint: str = "input",
    threshold_chars: int = DEFAULT_INGEST_BLOB_CHARS,
) -> tuple[str, str | None]:
    """Правило входа: небольшие сообщения идут в тред целиком, огромные копипасты — в WorkingBoard Blob со ссылкой."""
    raw = str(text or "")
    if board is None or len(raw) <= threshold_chars:
        return raw, None
    return offload_tool_result("input", {"name": source_hint}, raw, board, threshold_chars=threshold_chars)


def memory_pressure_line(
    board: WorkingBoard | None,
    *,
    incoming_rate_per_min: float = 0.0,
    active_channels: Iterable[str] = (),
) -> str:
    """Компактная строка телеметрии давления на память (~25 токенов в хвосте [7], кэш не ломает)."""
    parts: list[str] = []
    if board is not None:
        parts.append(board.pressure_summary())
    if incoming_rate_per_min > 0:
        parts.append(f"поток ~{incoming_rate_per_min:.1f}K/мин")
    chans = [c.strip() for c in active_channels if c and c.strip()]
    if chans:
        parts.append(f"каналы: {', '.join(chans)}")
    if not parts:
        return ""
    return f"[Память: {'; '.join(parts)}]"


def build_context_blocks(inp: ContextInput) -> list[ContextBlock]:
    """Собрать именованные блоки контекста в кэш-дружелюбном порядке."""
    blocks: list[ContextBlock] = []

    # ── [1a..1d] Кэшируемая статика ─────────────────────────────────────────
    if inp.identity.strip():
        blocks.append(ContextBlock("1a_identity", "system", inp.identity.strip(), cacheable=True))
    rules_text = "\n\n".join(r.strip() for r in inp.rules if r and r.strip())
    if rules_text:
        blocks.append(ContextBlock("1b_rules", "system", rules_text, cacheable=True))
    if inp.household.strip():
        blocks.append(ContextBlock("1c_household", "system", inp.household.strip(), cacheable=True))
    if inp.infra.strip():
        blocks.append(ContextBlock("1d_infra", "system", inp.infra.strip(), cacheable=True))

    # ── [2] Закреплённые слоты (PINNED) ─────────────────────────────────────
    if inp.board is not None:
        pinned = inp.board.render_pinned()
        if pinned:
            blocks.append(ContextBlock("2_pinned", "system", pinned, cacheable=True))

    # ── [3] Сводки треда (или явный плейсхолдер режима) ─────────────────────
    if inp.thread_mode == MODE_ISOLATED_WORKFLOW:
        wf = f" ({inp.workflow_name})" if inp.workflow_name else ""
        blocks.append(ContextBlock("3_summaries", "system", f"{PLACEHOLDER_OMITTED_WORKFLOW}{wf}", cacheable=True))
    elif inp.thread_mode == MODE_MIRROR_FALLBACK:
        blocks.append(ContextBlock("3_summaries", "system", PLACEHOLDER_UNAVAILABLE, cacheable=True))
    elif inp.summaries:
        joined = "\n---\n".join(s.strip() for s in inp.summaries if s and s.strip())
        if joined:
            blocks.append(ContextBlock("3_summaries", "system", f"{SUMMARIES_HEADER}\n{joined}", cacheable=True))

    # ── [5] Рабочая доска (незакреплённые слоты + оглавление) ───────────────
    if inp.board is not None:
        blobs = inp.board.render_blobs()
        if blobs:
            blocks.append(ContextBlock("5_board_blobs", "user", f"<working_board>\n{blobs}\n</working_board>", cacheable=False))

    # ── [6] Рекомендации к ходу (RAG + архив + тулзы) ───────────────────────
    rec_parts: list[str] = []
    if inp.rag.strip():
        rec_parts.append(f"{RAG_HEADER}\n{inp.rag.strip()}")
    if inp.archive.strip():
        rec_parts.append(inp.archive.strip())
    if inp.tool_hints.strip():
        rec_parts.append(inp.tool_hints.strip())
    if rec_parts:
        blocks.append(ContextBlock("6_recommendations", "user", "\n\n".join(rec_parts), cacheable=False))

    # ── [6b] Горячий фокус внизу (PIN_BOTTOM, не сдвигает KV-кэш блоков 1..4) ─
    if inp.board is not None:
        pinned_bottom = inp.board.render_pinned_bottom()
        if pinned_bottom:
            blocks.append(
                ContextBlock("6b_pinned_bottom", "user", f"<pinned_bottom>\n{pinned_bottom}\n</pinned_bottom>", cacheable=False)
            )

    # ── [7] Контекст текущего хода ──────────────────────────────────────────
    tail_parts: list[str] = []
    pressure = memory_pressure_line(
        inp.board,
        incoming_rate_per_min=inp.incoming_rate_per_min,
        active_channels=inp.active_channels,
    )
    if pressure:
        tail_parts.append(pressure)
    for item in (inp.time_line, inp.session_break, inp.own_work, inp.dialogue_notes):
        if item and item.strip():
            tail_parts.append(item.strip())
    if inp.thread_mode == MODE_MIRROR_FALLBACK:
        tail_parts.append(PLACEHOLDER_MIRROR_NOTE)
    if inp.message.strip():
        tail_parts.append(inp.message.strip())
    if tail_parts:
        blocks.append(ContextBlock("7_turn_context", "user", "\n\n".join(tail_parts), cacheable=False))

    return blocks


def build_context_messages(inp: ContextInput) -> list[dict[str, Any]]:
    """Собрать финальный список `messages` для LLM API: `[system] -> [4: thread turns] -> [user dynamic tail]`."""
    blocks = build_context_blocks(inp)
    system_parts = [b.content for b in blocks if b.role == "system"]
    tail_parts = [b.content for b in blocks if b.role == "user"]

    messages: list[dict[str, Any]] = []
    if system_parts:
        messages.append({"role": "system", "content": "\n\n".join(system_parts)})

    # ── [4] Активная линия треда (физически отдельно от [5] WorkingBoard Blob)
    if inp.thread_mode == MODE_NORMAL:
        messages.extend(inp.chat_turns)
    elif inp.thread_mode == MODE_MIRROR_FALLBACK:
        messages.extend(inp.mirror_turns)
    elif inp.thread_mode == MODE_ISOLATED_WORKFLOW:
        # В alone-workflow история диалога не подаётся, статус уже указан явным плейсхолдером в [3].
        pass

    if tail_parts:
        messages.append({"role": "user", "content": "\n\n".join(tail_parts)})
    return messages


def block_stats(blocks: Iterable[ContextBlock]) -> dict[str, int]:
    """Размер каждого именованного блока в символах (для отладки и монитора)."""
    return {b.name: len(b.content) for b in blocks}


def build_context_with_segments(inp: ContextInput) -> tuple[list[dict[str, Any]], "SegmentIndex"]:
    """Собрать `messages` и одновременно построить зональный `SegmentIndex` (`t`, `b`, `a`) текущего хода.

    Зоны нумеруются независимо, поэтому изменения в `WorkingBoard Blob` (`b`) или системе ассоциаций (`a`)
    не сдвигают номера треда (`t`) и не ломают KV-кэш.
    """
    from .segments import ZONE_ASSOCIATIONS, ZONE_BOARD, ZONE_THREAD, SegmentIndex

    messages = build_context_messages(inp)
    idx = SegmentIndex()

    turns = (
        inp.chat_turns
        if inp.thread_mode == MODE_NORMAL
        else inp.mirror_turns if inp.thread_mode == MODE_MIRROR_FALLBACK else ()
    )
    idx.add_zone_texts(ZONE_THREAD, [str(m.get("content") or "") for m in turns], split=False)

    if inp.board is not None:
        blob_texts = [s.content for s in inp.board.slots if s.pin_zone != PIN_TOP]
        idx.add_zone_texts(ZONE_BOARD, blob_texts, split=True)

    assoc_texts = [t for t in (inp.rag, inp.archive, inp.tool_hints) if t and t.strip()]
    idx.add_zone_texts(ZONE_ASSOCIATIONS, assoc_texts, split=True)

    return messages, idx
