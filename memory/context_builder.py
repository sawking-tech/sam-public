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
  - `6.  associations` — `rag`, `archive`, всплывшие ассоциации/подсказки скиллов и тулзов (активно почти всегда, и в `alone`-workflow)
  - `6b. pinned_bottom` — горячий фокус внизу (`pin_down`), редактируемый перед ходом без сброса KV-кэша [1..4]
  - `7.  turn_context` — `memory_pressure_line`, `time_line`, `session_break`, `own_work`, `dialogue_notes`, сообщение
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Iterable, Sequence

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
DEFAULT_SLICE_MAX_CHARS = 12_000
MAX_SLICE_MAX_CHARS = 100_000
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

    # Кэшируемая статика [1a..1e]
    identity: str = ""
    rules: tuple[str, ...] = ()
    household: str = ""
    infra: str = ""
    tools: tuple[dict[str, Any], ...] = ()

    # Рабочая доска (даёт [2] pinned и [5] blobs без дублирования)
    board: WorkingBoard | None = None
    tool_activity: tuple[str, ...] = ()

    # Линия треда [3..4]
    thread_mode: str = MODE_NORMAL
    workflow_name: str = ""
    summaries: tuple[str, ...] = ()
    chat_turns: list[dict[str, Any]] = field(default_factory=list)
    mirror_turns: list[dict[str, Any]] = field(default_factory=list)

    # Ассоциации к ходу [6]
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
    reasoning_instruction: str = ""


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


def _wrap_xml(tag: str, body: str) -> str:
    """Обернуть непустую секцию контекста в канонический XML-тег без лишних пустых строк."""
    return f"<{tag}>\n{body}\n</{tag}>"


def _wrap_xml_or_empty(tag: str, body: str) -> str:
    """Обернуть секцию в XML-тег либо вернуть самозакрывающийся пустой тег."""
    return _wrap_xml(tag, body) if body else f"<{tag} />"


def format_native_tools(tools: Sequence[dict[str, Any]], *, max_desc_chars: int = 120) -> str:
    """Детерминированный компактный рендер OpenAI `tools=[...]` для секции `1e_tools` инспектора."""
    if not tools:
        return ""
    lines: list[str] = []
    for t in tools:
        if not isinstance(t, dict):
            continue
        fn = t.get("function") if isinstance(t.get("function"), dict) else t
        name = str(fn.get("name") or "").strip()
        if not name:
            continue
        params = fn.get("parameters") if isinstance(fn.get("parameters"), dict) else {}
        props = params.get("properties") if isinstance(params.get("properties"), dict) else {}
        req = {str(x) for x in (params.get("required") or []) if x}
        sig_parts = [f"{p}*" if p in req else str(p) for p in props.keys()]
        sig = ", ".join(sig_parts)
        raw_desc = " ".join(str(fn.get("description") or "").split())
        if len(raw_desc) > max_desc_chars:
            cut = raw_desc[: max_desc_chars - 1].rsplit(" ", 1)[0].rstrip(",;:-")
            if len(cut) < max_desc_chars // 2:
                cut = raw_desc[: max_desc_chars - 1].rstrip()
            short_desc = cut + "…"
        else:
            short_desc = raw_desc
        lines.append(f"• {name}({sig}) - {short_desc}" if short_desc else f"• {name}({sig})")
    if not lines:
        return ""
    return f'<tools count="{len(lines)}">\n' + "\n".join(lines) + "\n</tools>"


def _append_summaries_block(blocks: list[ContextBlock], inp: ContextInput) -> None:
    """Добавить секцию `[3] Сводки` (или явный плейсхолдер режима треда)."""
    if inp.thread_mode == MODE_ISOLATED_WORKFLOW:
        wf = f" ({inp.workflow_name})" if inp.workflow_name else ""
        blocks.append(ContextBlock("3_summaries", "system", _wrap_xml("summaries", f"{PLACEHOLDER_OMITTED_WORKFLOW}{wf}"), cacheable=True))
    elif inp.thread_mode == MODE_MIRROR_FALLBACK:
        blocks.append(ContextBlock("3_summaries", "system", _wrap_xml("summaries", PLACEHOLDER_UNAVAILABLE), cacheable=True))
    elif inp.summaries:
        joined = "\n---\n".join(s.strip() for s in inp.summaries if s and s.strip())
        if joined:
            blocks.append(ContextBlock("3_summaries", "system", _wrap_xml("summaries", f"{SUMMARIES_HEADER}\n{joined}"), cacheable=True))


def _append_turn_context_block(blocks: list[ContextBlock], inp: ContextInput) -> None:
    """Добавить динамический хвост `[7] Контекст текущего хода`."""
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
    if inp.reasoning_instruction.strip():
        tail_parts.append(inp.reasoning_instruction.strip())
    if tail_parts:
        blocks.append(ContextBlock("7_turn_context", "user", _wrap_xml("turn_context", "\n\n".join(tail_parts)), cacheable=False))


def build_context_blocks(inp: ContextInput) -> list[ContextBlock]:
    """Собрать именованные блоки контекста в кэш-дружелюбном порядке."""
    blocks: list[ContextBlock] = []

    # ── [1a..1d] Кэшируемая статика ─────────────────────────────────────────
    if inp.identity.strip():
        blocks.append(ContextBlock("1a_identity", "system", _wrap_xml("identity", inp.identity.strip()), cacheable=True))
    rules_text = "\n\n".join(r.strip() for r in inp.rules if r and r.strip())
    if rules_text:
        blocks.append(ContextBlock("1b_rules", "system", _wrap_xml("rules", rules_text), cacheable=True))
    if inp.household.strip():
        blocks.append(ContextBlock("1c_household", "system", _wrap_xml("household", inp.household.strip()), cacheable=True))
    if inp.infra.strip():
        blocks.append(ContextBlock("1d_infra", "system", _wrap_xml("infra", inp.infra.strip()), cacheable=True))

    # ── [2] Закреплённые слоты (PINNED) ─────────────────────────────────────
    if inp.board is not None:
        blocks.append(ContextBlock("2_pinned", "system", _wrap_xml_or_empty("pinned_top", inp.board.render_pinned()), cacheable=True))

    # ── [3] Сводки треда (или явный плейсхолдер режима) ─────────────────────
    _append_summaries_block(blocks, inp)

    # ── [5] Рабочая доска (незакреплённые слоты + оглавление) ───────────────
    if inp.board is not None:
        blocks.append(ContextBlock("5_board_blobs", "user", _wrap_xml_or_empty("working_board", inp.board.render_blobs()), cacheable=False))

    # ── [5b] Компактная лента активности инструментов ──────────────────────
    act_lines = [line.strip() for line in inp.tool_activity if line and line.strip()]
    if act_lines:
        blocks.append(
            ContextBlock(
                "5b_tool_activity",
                "user",
                _wrap_xml("tool_activity", "\n".join(act_lines)),
                cacheable=False,
            )
        )

    # ── [6] Ассоциации к ходу (RAG + архив + тулзы) ─────────────────────────
    assoc_parts: list[str] = []
    if inp.rag.strip():
        assoc_parts.append(f"{RAG_HEADER}\n{inp.rag.strip()}")
    if inp.archive.strip():
        assoc_parts.append(inp.archive.strip())
    if inp.tool_hints.strip():
        assoc_parts.append(inp.tool_hints.strip())
    if assoc_parts:
        blocks.append(ContextBlock("6_associations", "user", _wrap_xml("associations", "\n\n".join(assoc_parts)), cacheable=False))

    # ── [6b] Горячий фокус внизу (PIN_BOTTOM, не сдвигает KV-кэш блоков 1..4) ─
    if inp.board is not None:
        blocks.append(
            ContextBlock("6b_pinned_bottom", "user", _wrap_xml_or_empty("pinned_bottom", inp.board.render_pinned_bottom()), cacheable=False)
        )

    # ── [7] Контекст текущего хода ──────────────────────────────────────────
    _append_turn_context_block(blocks, inp)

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


_SECTION_META: tuple[tuple[str, str, str, bool], ...] = (
    ("1a_identity", "[1a] Личность", "prefix", True),
    ("1b_rules", "[1b] Правила", "prefix", True),
    ("1c_household", "[1c] Дом", "prefix", True),
    ("1d_infra", "[1d] Инфраструктура", "prefix", True),
    ("1e_tools", "[1e] Инструменты (tools=[...])", "prefix", True),
    ("2_pinned", "[2] PIN_TOP", "prefix", True),
    ("3_summaries", "[3] Сводки", "prefix", True),
    ("4_thread", "[4] Тред", "thread", True),
    ("5_board_blobs", "[5] Доска (blobs)", "tail", False),
    ("5b_tool_activity", "[5b] Действия тулов", "tail", False),
    ("6_associations", "[6] Ассоциации", "tail", False),
    ("6b_pinned_bottom", "[6b] PIN_BOTTOM", "tail", False),
    ("7_turn_context", "[7] Контекст хода", "tail", False),
)
_BUCKET_LABELS = {3: "B3 · Архив сводок", 2: "B2 · Старшие сводки", 1: "B1 · Первичные сводки", 0: "B0 · Живой тред"}


def estimate_tokens(text: str, chars_per_token: float = 3.3) -> int:
    """Оценка числа токенов по средней длине токена (без привязки к конкретному токенизатору)."""
    if not text:
        return 0
    cpt = max(1.0, float(chars_per_token or 3.3))
    return max(1, int(round(len(text) / cpt)))


def _preview(text: str, max_len: int = 160) -> str:
    flat = " ".join((text or "").split())
    if len(flat) <= max_len:
        return flat
    return flat[: max_len - 1].rstrip() + "…"


def _doc_ts_str(raw: Any) -> str:
    if raw is None:
        return ""
    if hasattr(raw, "isoformat"):
        return raw.isoformat()
    return str(raw)


def _normalize_thread_item(doc: dict[str, Any], idx: int, chars_per_token: float) -> dict[str, Any]:
    doc_id = str(doc.get("_id") or doc.get("id") or doc.get("msg_id") or f"idx-{idx}")
    content = str(doc.get("content") or "")
    if not content and str(doc.get("role") or "") == "tool_call" and doc.get("tool_name"):
        args = json.dumps(doc.get("tool_args") or {}, ensure_ascii=False)
        content = f"call:{doc['tool_name']}({args})"
    is_summary = bool(doc.get("is_summary") or doc.get("role") == "summary")
    level = min(3, max(1, int(doc.get("compression_level") or 1))) if is_summary else 0
    return {
        "id": doc_id,
        "msg_id": str(doc.get("msg_id") or ""),
        "role": str(doc.get("role") or ""),
        "channel": str(doc.get("summary_channel") or doc.get("channel") or ""),
        "is_summary": is_summary,
        "compression_level": level,
        "ts": _doc_ts_str(doc.get("timestamp")),
        "chars": len(content),
        "tokens": estimate_tokens(content, chars_per_token),
        "preview": _preview(content),
        "content": content,
        "protected_tail": False,
        "tool_name": str(doc.get("tool_name") or ""),
        "time_range": str(doc.get("time_range") or ""),
    }


def _slot_dict(slot: Any, idx: int, chars_per_token: float) -> dict[str, Any]:
    content = str(getattr(slot, "content", "") or "")
    return {
        "id": str(getattr(slot, "id", "")),
        "pin_zone": str(getattr(slot, "pin_zone", "")),
        "pinned": bool(getattr(slot, "pinned", False)),
        "ttl_turns": getattr(slot, "ttl_turns", None),
        "revision": int(getattr(slot, "revision", 1) or 1),
        "updated_by": str(getattr(slot, "updated_by", "") or ""),
        "updated_at": float(getattr(slot, "updated_at", 0.0) or 0.0),
        "chars": len(content),
        "tokens": estimate_tokens(content, chars_per_token),
        "index": idx,
        "preview": _preview(content),
        "content": content,
    }


def _line_preview_at(text: str, pos: int, max_len: int = 160) -> str:
    if not text:
        return ""
    idx = min(max(0, pos), len(text))
    start = text.rfind("\n", 0, idx)
    start = 0 if start == -1 else start + 1
    end = text.find("\n", idx)
    if end == -1:
        end = len(text)
    line = text[start:end]
    if len(line) <= max_len:
        return line
    return line[: max_len - 1] + "…"


def build_canonical_prompt(sections: Sequence[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
    """Склеить непустые секции в канонический текст входа и посчитать точные char/line spans."""
    parts: list[str] = []
    spans: list[dict[str, Any]] = []
    cursor_char = 0
    cursor_line = 0
    for sec in sections:
        content = str(sec.get("content") or "")
        if not content:
            continue
        if parts:
            cursor_char += 1  # "\n"
            cursor_line += 1  # переход на следующую строку без пустой строки-разделителя
        parts.append(content)
        lines = content.split("\n")
        line_count = len(lines)
        start_char = cursor_char
        end_char = cursor_char + len(content)
        start_line = cursor_line
        end_line = cursor_line + line_count - 1
        spans.append({
            "key": str(sec.get("key") or ""),
            "label": str(sec.get("label") or ""),
            "start_char": start_char,
            "end_char": end_char,
            "start_line": start_line,
            "end_line": end_line,
            "line_count": line_count,
        })
        cursor_char = end_char
        cursor_line = end_line
    return "\n".join(parts), spans


def compute_kv_diff(
    prev_text: str | None,
    curr_text: str,
    section_spans: Sequence[dict[str, Any]],
    *,
    baseline_source: str = "",
    baseline_seq: int = 0,
    chars_per_token: float = 3.3,
) -> dict[str, Any]:
    """Вычислить точную 1-в-1 точку расхождения (KV-BREAK) между прошлым и текущим промптом."""
    total_chars = len(curr_text)
    total_tokens = estimate_tokens(curr_text, chars_per_token)
    if prev_text is None:
        return {
            "mode": "no_baseline",
            "hit_pct": 0.0,
            "matched_chars": 0,
            "total_chars": total_chars,
            "matched_tokens": 0,
            "total_tokens": total_tokens,
            "break_char": None,
            "break_line": None,
            "break_col": None,
            "break_section": None,
            "break_section_line": None,
            "break_at_end": False,
            "baseline_source": "",
            "baseline_seq": 0,
            "prev_line_preview": "",
            "curr_line_preview": "",
        }

    limit = min(len(prev_text), total_chars)
    matched_chars = limit
    for i in range(limit):
        if prev_text[i] != curr_text[i]:
            matched_chars = i
            break

    matched_tokens = estimate_tokens(curr_text[:matched_chars], chars_per_token) if matched_chars else 0
    if matched_chars == total_chars == len(prev_text):
        return {
            "mode": "full_hit",
            "hit_pct": 100.0,
            "matched_chars": total_chars,
            "total_chars": total_chars,
            "matched_tokens": total_tokens,
            "total_tokens": total_tokens,
            "break_char": None,
            "break_line": None,
            "break_col": None,
            "break_section": None,
            "break_section_line": None,
            "break_at_end": False,
            "baseline_source": baseline_source,
            "baseline_seq": int(baseline_seq or 0),
            "prev_line_preview": "",
            "curr_line_preview": "",
        }

    hit_pct = round((matched_chars / max(1, total_chars)) * 100.0, 1) if total_chars else 0.0
    break_section: str | None = None
    break_section_line: int | None = None
    break_col: int | None = None
    break_at_end = False

    if matched_chars >= total_chars:
        break_at_end = True
        if section_spans:
            last = section_spans[-1]
            break_section = str(last["key"])
            break_section_line = int(last["line_count"])
            break_col = 0
    else:
        matched_span: dict[str, Any] | None = None
        for sp in section_spans:
            if int(sp["start_char"]) <= matched_chars < int(sp["end_char"]):
                matched_span = sp
                break
        if matched_span is not None:
            rel = curr_text[int(matched_span["start_char"]) : matched_chars]
            break_section = str(matched_span["key"])
            break_section_line = rel.count("\n")
            last_nl = rel.rfind("\n")
            break_col = len(rel) if last_nl == -1 else (len(rel) - last_nl - 1)
        else:
            next_span = next((sp for sp in section_spans if int(sp["start_char"]) > matched_chars), None)
            if next_span is not None:
                break_section = str(next_span["key"])
                break_section_line = 0
                break_col = 0
            else:
                break_at_end = True
                if section_spans:
                    last = section_spans[-1]
                    break_section = str(last["key"])
                    break_section_line = int(last["line_count"])
                    break_col = 0

    break_line = (curr_text[:matched_chars].count("\n") + 1) if total_chars else 1
    return {
        "mode": "break",
        "hit_pct": hit_pct,
        "matched_chars": matched_chars,
        "total_chars": total_chars,
        "matched_tokens": matched_tokens,
        "total_tokens": total_tokens,
        "break_char": matched_chars,
        "break_line": break_line,
        "break_col": break_col,
        "break_section": break_section,
        "break_section_line": break_section_line,
        "break_at_end": break_at_end,
        "baseline_source": baseline_source,
        "baseline_seq": int(baseline_seq or 0),
        "prev_line_preview": _line_preview_at(prev_text, matched_chars),
        "curr_line_preview": _line_preview_at(curr_text, matched_chars),
    }


def format_context_toc(frame: dict[str, Any], session_id: str = "") -> str:
    """Компактный индекс секций, слотов доски и бакетов треда (без полного текста)."""
    totals = frame.get("totals") or {}
    kv = frame.get("kv_diff") or {}
    kv_mode = kv.get("mode", "no_baseline")
    if kv_mode == "full_hit":
        kv_str = f"KV 100% hit ({kv.get('matched_chars', 0)} ch)"
    elif kv_mode == "break":
        kv_str = (
            f"KV {kv.get('hit_pct', 0)}% hit · break @ {kv.get('break_section') or '?'}"
            f":L{kv.get('break_line') or 1}:C{(kv.get('break_col') or 0) + 1}"
        )
    else:
        kv_str = "KV no_baseline"
    lines = [
        f"SAM CONTEXT TOC · session={session_id or 'default'} · "
        f"{totals.get('total_tokens', 0)}/{totals.get('window_limit_tokens', 0)} tok "
        f"({totals.get('total_chars', 0)} ch) · {kv_str}",
        "SECTIONS:",
    ]
    for sec in frame.get("sections") or []:
        content = str(sec.get("content") or "")
        ln_cnt = len(content.split("\n")) if content else 0
        lines.append(
            f"  - {sec['key']} ({sec.get('tokens', 0)} tok, {sec.get('chars', 0)} ch, {ln_cnt} ln"
            f"{', cached' if sec.get('cacheable') else ', dynamic'})"
        )
    slots = (frame.get("board") or {}).get("all_slots") or []
    lines.append("BOARD SLOTS:")
    if slots:
        for s in slots:
            zone = s.get("pin_zone") or "blobs"
            lines.append(f"  - {s['id']} [{zone}, {s.get('chars', 0)} ch]")
    else:
        lines.append("  (none)")
    buckets = (frame.get("thread") or {}).get("buckets") or []
    lines.append("THREAD BUCKETS:")
    if buckets:
        for b in buckets:
            lines.append(f"  - B{b['level']} ({b.get('msgs', 0)} msg, {b.get('tokens', 0)} tok)")
    else:
        lines.append("  (none)")
    return "\n".join(lines)


def _match_thread_item(items: Sequence[dict[str, Any]], block_id: str) -> dict[str, Any] | None:
    for it in items:
        if str(it.get("id") or "") == block_id or str(it.get("msg_id") or "") == block_id:
            return it
    if len(block_id) >= 6:
        matches = [
            it
            for it in items
            if str(it.get("id") or "").startswith(block_id) or str(it.get("msg_id") or "").startswith(block_id)
        ]
        if len(matches) == 1:
            return matches[0]
    return None


def extract_context_slice(
    frame: dict[str, Any],
    *,
    session_id: str = "",
    sections: Sequence[str] = (),
    blocks: Sequence[str] = (),
    buckets: Sequence[str] = (),
    toc: bool = False,
    offset: int = 0,
    max_chars: int = DEFAULT_SLICE_MAX_CHARS,
    include_headers: bool = True,
) -> dict[str, Any]:
    """Выбрать чистый текстовый срез контекста строго по фильтру section/block/bucket/toc."""
    if toc:
        toc_text = format_context_toc(frame, session_id)
        return {
            "text": toc_text,
            "total_chars": len(toc_text),
            "offset": 0,
            "returned_chars": len(toc_text),
            "truncated": False,
            "matched": ["toc"],
        }

    sec_keys = [str(x).strip() for x in sections if str(x).strip()]
    block_ids = [str(x).strip() for x in blocks if str(x).strip()]
    bucket_keys = [str(x).strip() for x in buckets if str(x).strip()]
    if not sec_keys and not block_ids and not bucket_keys:
        raise ValueError(
            "Укажи section, block, bucket или toc=1 — полный выгруз без фильтра запрещён для защиты контекста."
        )

    sec_map = {str(s["key"]): s for s in (frame.get("sections") or []) if isinstance(s, dict) and s.get("key")}
    all_slots = (frame.get("board") or {}).get("all_slots") or []
    slot_map = {str(s["id"]): s for s in all_slots if isinstance(s, dict) and s.get("id")}
    bucket_list = (frame.get("thread") or {}).get("buckets") or []
    bucket_map = {int(b["level"]): b for b in bucket_list if isinstance(b, dict) and "level" in b}
    all_thread_items = [it for b in bucket_list for it in (b.get("items") or [])]

    chunks: list[tuple[str, str]] = []
    matched_labels: list[str] = []

    for sk in sec_keys:
        sec = sec_map.get(sk)
        if sec is None:
            raise ValueError(f"Неизвестная секция: {sk!r}")
        chunks.append((f"section:{sk}", str(sec.get("content") or "")))
        matched_labels.append(f"section:{sk}")

    for bid in block_ids:
        if bid in slot_map:
            sl = slot_map[bid]
            zone = sl.get("pin_zone") or "blobs"
            chunks.append((f"slot:{bid} [{zone}]", str(sl.get("content") or "")))
            matched_labels.append(f"slot:{bid}")
            continue
        it = _match_thread_item(all_thread_items, bid)
        if it is not None:
            role = it.get("role") or "?"
            chunks.append((f"thread:{it['id']} [{role}]", f"[{role}] {str(it.get('content') or '')}"))
            matched_labels.append(f"thread:{it['id']}")
            continue
        raise ValueError(f"Блок {bid!r} не найден ни в WorkingBoard, ни в треде.")

    for bk in bucket_keys:
        norm = bk.lower().lstrip("b")
        if not norm.isdigit() or int(norm) not in (0, 1, 2, 3):
            raise ValueError(f"Неизвестный бакет: {bk!r} (ожидается B0..B3)")
        lvl = int(norm)
        b = bucket_map.get(lvl)
        items = (b.get("items") or []) if b else []
        body = "\n\n".join(f"[{it.get('role') or '?'}] {str(it.get('content') or '').strip()}" for it in items)
        chunks.append((f"bucket:B{lvl} ({len(items)} msg)", body))
        matched_labels.append(f"bucket:B{lvl}")

    single_raw_section = len(chunks) == 1 and bool(sec_keys) and not block_ids and not bucket_keys and not include_headers
    if single_raw_section or (not include_headers and len(chunks) == 1):
        full_text = chunks[0][1]
    elif include_headers and (len(chunks) > 1 or bool(block_ids) or bool(bucket_keys)):
        full_text = "\n\n".join(f"=== {lbl} ===\n{txt}" for lbl, txt in chunks)
    else:
        full_text = "\n\n".join(txt for _, txt in chunks)

    off = max(0, int(offset))
    cap = max(200, min(MAX_SLICE_MAX_CHARS, int(max_chars)))
    slice_text = full_text[off : off + cap]
    total_chars = len(full_text)
    next_off = off + len(slice_text)
    truncated = next_off < total_chars
    out_text = slice_text
    if truncated:
        out_text += (
            f"\n... [truncated: showing {off}..{next_off} of {total_chars} chars; "
            f"pass offset={next_off}&max_chars={cap}]"
        )
    return {
        "text": out_text,
        "total_chars": total_chars,
        "offset": off,
        "returned_chars": len(slice_text),
        "truncated": truncated,
        "matched": matched_labels,
    }


def _format_turn_for_inspect(msg: dict[str, Any], call_names: dict[str, str]) -> str:
    """Форматировать ход треда для инспектора, включая OpenAI tool_calls и имя тула у tool-ответа."""
    role = str(msg.get("role") or "?")
    content = str(msg.get("content") or "").strip()
    raw_calls = msg.get("tool_calls")
    call_parts: list[str] = []
    if isinstance(raw_calls, list):
        for tc in raw_calls:
            if not isinstance(tc, dict):
                continue
            cid = tc.get("id")
            fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
            name = str(fn.get("name") or tc.get("name") or "?")
            raw_args = fn.get("arguments") if "arguments" in fn else tc.get("arguments", "")
            args = json.dumps(raw_args, ensure_ascii=False) if isinstance(raw_args, (dict, list)) else str(raw_args or "")
            if cid:
                call_names[str(cid)] = name
            call_parts.append(f"call:{name}({args})")

    if content and call_parts:
        body = f"{content} | {' ; '.join(call_parts)}"
    elif call_parts:
        body = " ; ".join(call_parts)
    else:
        body = content

    if role == "tool":
        cid = str(msg.get("tool_call_id") or "")
        tname = call_names.get(cid) or str(msg.get("tool_name") or "")
        if tname:
            body = f"({tname}) {body}".rstrip()

    return f"[{role}] {body}".rstrip()


def _turn_content_matches(turn: dict[str, Any], item: dict[str, Any]) -> bool:
    t_content = str(turn.get("content") or "").strip()
    i_content = str(item.get("content") or "").strip()
    if t_content and i_content:
        if t_content == i_content or t_content.endswith(f"] {i_content}"):
            return True
        if len(i_content) >= 8 and i_content in t_content:
            return True
        if len(t_content) >= 8 and t_content in i_content:
            return True
    if not t_content and turn.get("tool_calls") and item.get("role") == "tool_call":
        return True
    return False


def _turn_role_compatible(turn: dict[str, Any], item: dict[str, Any]) -> bool:
    t_role = str(turn.get("role") or "")
    i_role = str(item.get("role") or "")
    if item.get("is_summary"):
        if t_role == "summary":
            return True
        return t_role in ("user", "assistant") and _turn_content_matches(turn, item)
    if t_role == "summary":
        return False
    if t_role == "assistant" and i_role == "tool_call" and turn.get("tool_calls"):
        return True
    return t_role == i_role


def _match_turn_to_item(
    turn_idx: int,
    turns: Sequence[dict[str, Any]],
    items: Sequence[dict[str, Any]],
    cursor: int,
) -> tuple[dict[str, Any] | None, int]:
    turn = turns[turn_idx]
    for j in range(cursor, len(items)):
        if _turn_role_compatible(turn, items[j]) and _turn_content_matches(turn, items[j]):
            return items[j], j + 1
    for j in range(cursor, len(items)):
        cand = items[j]
        if not _turn_role_compatible(turn, cand):
            continue
        if any(
            _turn_role_compatible(turns[k], cand) and _turn_content_matches(turns[k], cand)
            for k in range(turn_idx + 1, len(turns))
        ):
            continue
        return cand, j + 1
    return None, cursor


def _build_thread_turn_spans(
    turn_lines: Sequence[str],
    turns: Sequence[dict[str, Any]],
    items: Sequence[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Привязать 0-based диапазоны строк `4_thread` к структурным метаданным элементов без сдвига ID."""
    if not turn_lines:
        return []
    spans: list[dict[str, Any]] = []
    cur = 0
    cursor = 0
    for i, ln in enumerate(turn_lines):
        n_lines = len(ln.split("\n"))
        start_line = cur
        end_line = cur + n_lines - 1
        cur += n_lines
        turn = turns[i] if i < len(turns) else {}
        it, cursor = _match_turn_to_item(i, turns, items, cursor) if i < len(turns) else (None, cursor)
        if it is not None:
            spans.append({
                "start_line": start_line,
                "end_line": end_line,
                "item_id": it["id"],
                "role": it["role"],
                "compression_level": it["compression_level"],
                "is_summary": it["is_summary"],
                "protected_tail": it["protected_tail"],
                "chars": it["chars"],
            })
        else:
            spans.append({
                "start_line": start_line,
                "end_line": end_line,
                "item_id": None,
                "role": str(turn.get("role") or ""),
                "compression_level": 0,
                "is_summary": False,
                "protected_tail": False,
                "chars": len(ln),
            })
    return spans


def inspect_context_frame(
    inp: ContextInput,
    *,
    thread_docs: Sequence[dict[str, Any]] = (),
    ignored_docs: Sequence[dict[str, Any]] = (),
    archived_docs: Sequence[dict[str, Any]] = (),
    bucket_specs: Sequence[dict[str, Any]] = (),
    keep_recent: int = 6,
    window_limit_tokens: int = 32_000,
    chars_per_token: float = 3.3,
    prev_prompt_text: str | None = None,
    baseline_source: str = "",
    baseline_seq: int = 0,
) -> dict[str, Any]:
    """Dry-run сборка будущего кадра контекста для инспектора (0 мутаций и 0 побочных эффектов)."""
    blocks = build_context_blocks(inp)
    by_name = {b.name: b for b in blocks}

    turns = (
        inp.chat_turns
        if inp.thread_mode == MODE_NORMAL
        else inp.mirror_turns if inp.thread_mode == MODE_MIRROR_FALLBACK else []
    )
    valid_turns = [m for m in turns if isinstance(m, dict)]
    call_names: dict[str, str] = {}
    turn_lines = [_format_turn_for_inspect(m, call_names) for m in valid_turns]
    thread_text = "\n".join(turn_lines)

    tools_text = format_native_tools(inp.tools)
    sections: list[dict[str, Any]] = []
    cacheable_tokens = 0
    dynamic_tokens = 0
    for key, label, group, is_cacheable in _SECTION_META:
        if key == "1e_tools":
            content = tools_text
            chars = len(content)
            tokens = estimate_tokens(content, chars_per_token)
        elif key == "4_thread":
            content = thread_text
            chars = sum(len(ln) for ln in turn_lines)
            tokens = sum(estimate_tokens(ln, chars_per_token) for ln in turn_lines)
        else:
            blk = by_name.get(key)
            content = blk.content if blk is not None else ""
            chars = len(content)
            tokens = estimate_tokens(content, chars_per_token)
        if is_cacheable:
            cacheable_tokens += tokens
        else:
            dynamic_tokens += tokens
        sections.append({
            "key": key,
            "label": label,
            "group": group,
            "cacheable": is_cacheable,
            "chars": chars,
            "tokens": tokens,
            "content": content,
        })

    prefix_parts = [b.content for b in blocks if b.cacheable]
    if tools_text:
        prefix_parts.append(tools_text)
    prefix_joined = "\n\n".join(prefix_parts)
    prefix_hash = hashlib.sha256(prefix_joined.encode("utf-8")).hexdigest()[:12]

    # Раскладка треда по бакетам B3..B0 + отметка щита Last N на хвосте B0
    raw_thread = list(thread_docs) if thread_docs else list(turns)
    items = [_normalize_thread_item(d, i, chars_per_token) for i, d in enumerate(raw_thread) if isinstance(d, dict)]
    b0_items = [it for it in items if it["compression_level"] == 0]
    shield_n = max(0, int(keep_recent))
    if shield_n > 0:
        for it in b0_items[-shield_n:]:
            it["protected_tail"] = True

    spec_by_lvl = {int(s["level"]): s for s in bucket_specs if isinstance(s, dict) and "level" in s}
    buckets_out: list[dict[str, Any]] = []
    for lvl in (3, 2, 1, 0):
        lvl_items = [it for it in items if it["compression_level"] == lvl]
        sp = spec_by_lvl.get(lvl) or {}
        max_msgs = int(sp.get("max_msgs") or 0)
        max_tokens = int(sp.get("max_tokens") or 0)
        tok_sum = sum(it["tokens"] for it in lvl_items)
        overflow = bool(sp.get("overflow")) or (
            (max_msgs > 0 and len(lvl_items) > max_msgs) or (max_tokens > 0 and tok_sum > max_tokens)
        )
        buckets_out.append({
            "level": lvl,
            "label": _BUCKET_LABELS.get(lvl, f"B{lvl}"),
            "msgs": len(lvl_items),
            "max_msgs": max_msgs,
            "tokens": tok_sum,
            "max_tokens": max_tokens,
            "evict_pct": int(sp.get("evict_pct") or 0),
            "overflow": overflow,
            "items": lvl_items,
        })

    # Рабочая доска (раздельно по зонам PIN_TOP / blobs / PIN_BOTTOM)
    board = inp.board
    if board is not None:
        all_slots = [_slot_dict(s, i, chars_per_token) for i, s in enumerate(board.slots)]
        pin_top_slots = [s for s in all_slots if s["pin_zone"] == PIN_TOP]
        pin_bottom_slots = [s for s in all_slots if s["pin_zone"] == "bottom"]
        blob_slots = [s for s in all_slots if not s["pinned"]]
        board_info = {
            "max_chars": board.max_chars,
            "total_chars": board.total_chars,
            "pin_top_chars": board.pinned_chars,
            "max_pin_top_chars": board.max_pinned_chars,
            "max_pin_top_slots": board.max_pinned_slots,
            "pin_bottom_chars": board.pinned_bottom_chars,
            "max_pin_bottom_chars": board.max_pinned_bottom_chars,
            "max_pin_bottom_slots": board.max_pinned_bottom_slots,
            "evict_next_id": board.evict_next_id(),
            "pin_top": pin_top_slots,
            "blobs": blob_slots,
            "pin_bottom": pin_bottom_slots,
            "all_slots": all_slots,
        }
        board_toc = board.toc()
    else:
        board_info = {
            "max_chars": 0,
            "total_chars": 0,
            "pin_top_chars": 0,
            "max_pin_top_chars": 0,
            "max_pin_top_slots": 0,
            "pin_bottom_chars": 0,
            "max_pin_bottom_chars": 0,
            "max_pin_bottom_slots": 0,
            "evict_next_id": None,
            "pin_top": [],
            "blobs": [],
            "pin_bottom": [],
            "all_slots": [],
        }
        board_toc = ""

    # Карточка мотивации и фокуса модели
    latest_thoughts = [
        {
            "id": it["id"],
            "role": it["role"],
            "ts": it["ts"],
            "preview": it["preview"],
            "content": it["content"],
        }
        for it in items
        if it["channel"] == "thoughts" or it["tool_name"]
    ][-5:]

    motivation = {
        "associations": by_name["6_associations"].content if "6_associations" in by_name else "",
        "turn_context": by_name["7_turn_context"].content if "7_turn_context" in by_name else "",
        "pressure_line": memory_pressure_line(
            board, incoming_rate_per_min=inp.incoming_rate_per_min, active_channels=inp.active_channels
        ),
        "latest_thoughts": latest_thoughts,
        "active_pins_top": [s["id"] for s in board_info["pin_top"]],
        "active_pins_bottom": [
            {"id": s["id"], "ttl_turns": s["ttl_turns"], "chars": s["chars"]}
            for s in board_info["pin_bottom"]
        ],
    }

    dropped_ignored = []
    for i, d in enumerate(ignored_docs):
        if not isinstance(d, dict):
            continue
        content = str(d.get("content") or "")
        dropped_ignored.append({
            "id": str(d.get("_id") or d.get("id") or d.get("msg_id") or f"ign-{i}"),
            "role": str(d.get("role") or ""),
            "ts": _doc_ts_str(d.get("timestamp")),
            "reason": str(d.get("ignore") or ""),
            "chars": len(content),
            "preview": _preview(content),
            "content": content,
        })

    dropped_archived = []
    for i, d in enumerate(archived_docs):
        if not isinstance(d, dict):
            continue
        content = str(d.get("content") or "")
        dropped_archived.append({
            "id": str(d.get("_id") or d.get("id") or f"arch-{i}"),
            "orig_id": str(d.get("_orig_id") or ""),
            "role": str(d.get("role") or ""),
            "ts": _doc_ts_str(d.get("timestamp") or d.get("archived_at")),
            "reason": str(d.get("archive_reason") or ""),
            "chars": len(content),
            "preview": _preview(content),
            "content": content,
        })

    total_chars = sum(s["chars"] for s in sections)
    total_tokens = cacheable_tokens + dynamic_tokens
    limit_tok = max(1, int(window_limit_tokens))
    used_pct = round((total_tokens / limit_tok) * 100.0, 1)
    cache_prefix_pct = round((cacheable_tokens / total_tokens) * 100.0, 1) if total_tokens else 100.0
    curr_prompt_text, section_spans = build_canonical_prompt(sections)
    kv_diff = compute_kv_diff(
        prev_prompt_text,
        curr_prompt_text,
        section_spans,
        baseline_source=baseline_source,
        baseline_seq=baseline_seq,
        chars_per_token=chars_per_token,
    )

    return {
        "thread_mode": inp.thread_mode,
        "kv_break_after": "4_thread",
        "sections": sections,
        "section_spans": section_spans,
        "kv_diff": kv_diff,
        "totals": {
            "total_chars": total_chars,
            "total_tokens": total_tokens,
            "window_limit_tokens": limit_tok,
            "used_pct": used_pct,
            "cacheable_tokens": cacheable_tokens,
            "dynamic_tokens": dynamic_tokens,
            "cache_prefix_pct": cache_prefix_pct,
            "prefix_hash": prefix_hash,
        },
        "thread": {
            "keep_recent": shield_n,
            "total_items": len(items),
            "buckets": buckets_out,
            "turn_spans": _build_thread_turn_spans(turn_lines, valid_turns, items),
        },
        "board": board_info,
        "motivation": motivation,
        "dropped": {
            "ignored": dropped_ignored,
            "archived_recent": dropped_archived,
            "board_toc": board_toc,
        },
    }


def build_snapshot_state(frame: dict[str, Any], settings: dict[str, Any] | None = None) -> dict[str, Any]:
    """Сформировать каноническое компактное состояние кадра для `ContextSnapshotStore`."""
    board = frame.get("board") or {}
    thread_items: list[dict[str, Any]] = []
    for bucket in (frame.get("thread") or {}).get("buckets") or []:
        for it in bucket.get("items") or []:
            thread_items.append({
                "id": it["id"],
                "role": it["role"],
                "compression_level": it["compression_level"],
                "chars": it["chars"],
                "preview": it["preview"],
            })
    board_slots = [
        {
            "id": s["id"],
            "pin_zone": s["pin_zone"],
            "pinned": s["pinned"],
            "ttl_turns": s["ttl_turns"],
            "revision": s.get("revision", 1),
            "updated_by": s.get("updated_by", ""),
            "updated_at": s.get("updated_at", 0.0),
            "content": s["content"],
        }
        for s in (board.get("all_slots") or [])
    ]
    ignored_ids = [d["id"] for d in ((frame.get("dropped") or {}).get("ignored") or [])]
    hidden_items = [
        {
            "id": str(g.get("id") or ""),
            "role": str(g.get("role") or ""),
            "compression_level": int(g.get("compression_level") or 0),
            "chars": int(g.get("chars") or 0),
            "preview": str(g.get("preview") or ""),
            "status": str(g.get("status") or "ignored"),
            "reason": str(g.get("reason") or ""),
            "can_restore": bool(g.get("can_restore")),
        }
        for g in (frame.get("ghost_blocks") or [])
        if isinstance(g, dict) and str(g.get("id") or "")
    ]
    totals = frame.get("totals") or {}
    return {
        "prefix_hash": str(totals.get("prefix_hash") or ""),
        "board_meta": {
            "max_chars": board.get("max_chars", 0),
            "total_chars": board.get("total_chars", 0),
        },
        "board_slots": board_slots,
        "thread_items": thread_items,
        "ignored_ids": ignored_ids,
        "hidden_items": hidden_items,
        "settings": dict(settings or {}),
        "totals": {
            "total_tokens": totals.get("total_tokens", 0),
            "cache_prefix_pct": totals.get("cache_prefix_pct", 0.0),
        },
    }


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
