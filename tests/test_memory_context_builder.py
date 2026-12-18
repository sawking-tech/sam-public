"""Параметризованные тесты модуля сборки контекста `memory/context_builder.py` и pre-turn ACK (#47, ADR-031)."""
from __future__ import annotations

from pathlib import Path

import pytest

from cortex.core.working_board import WorkingBoard
from memory import (
    MODE_ISOLATED_WORKFLOW,
    MODE_MIRROR_FALLBACK,
    MODE_NORMAL,
    ContextInput,
    ContextJournal,
    block_stats,
    build_canonical_prompt,
    build_context_blocks,
    build_context_messages,
    compute_kv_diff,
    extract_context_slice,
    format_context_toc,
    ingest_to_board_or_inline,
    inspect_context_frame,
    memory_pressure_line,
)


def test_system_prefix_is_immutable_when_dynamic_tail_changes() -> None:
    """KV-кэш инвариант: смена времени, RAG и незакреплённых слотов НЕ меняет role=system."""
    board = WorkingBoard(max_chars=10_000)
    board.put("sys_contract", "стабильный контракт", pinned=True)
    board.put("file_a", "содержимое файла A", pinned=False)

    chat = [{"role": "user", "content": "привет"}, {"role": "assistant", "content": "привет!"}]

    m1 = build_context_messages(
        ContextInput(
            identity="Я SAM",
            rules=("Не врать",),
            household="Дом: Володя",
            infra="CLI --help, tool_search",
            board=board,
            summaries=("Вчера обсуждали план",),
            chat_turns=chat,
            rag="Факт 1",
            time_line="2026-12-17 03:10",
            message="вопрос 1",
        )
    )

    # Меняем динамический хвост: время, RAG, незакреплённый слот доски и новое сообщение
    board.put("file_b", "содержимое файла B", pinned=False)
    m2 = build_context_messages(
        ContextInput(
            identity="Я SAM",
            rules=("Не врать",),
            household="Дом: Володя",
            infra="CLI --help, tool_search",
            board=board,
            summaries=("Вчера обсуждали план",),
            chat_turns=chat,
            rag="Совсем другой факт 2",
            time_line="2026-12-17 03:15",
            message="вопрос 2",
        )
    )

    # Блок system (и история диалога) побайтово совпали!
    assert m1[0]["role"] == "system" and m1[0]["content"] == m2[0]["content"]
    assert "### [PIN_TOP:sys_contract @" in m1[0]["content"]
    # Незакреплённые слоты, RAG и время НЕ попали в system, а ушли в последний user-блок
    assert "file_a" not in m1[0]["content"]
    assert "2026-12-17" not in m1[0]["content"]
    assert "Факт 1" not in m1[0]["content"]
    # При этом pinned не дублируется в блоке <working_board> (render_blobs рендерит только unpinned + toc)
    assert "### [PIN_TOP:sys_contract" not in m2[-1]["content"]
    assert "### [BLOB:file_b]" in m2[-1]["content"]
    assert "Совсем другой факт 2" in m2[-1]["content"]


@pytest.mark.parametrize(
    "mode, expect_chat, expect_mirror, expected_marker",
    [
        (MODE_NORMAL, True, False, "[Сжатая история предыдущего диалога]:"),
        (MODE_ISOLATED_WORKFLOW, False, False, "<omitted: isolated workflow turn>"),
        (MODE_MIRROR_FALLBACK, False, True, "<unavailable: thread storage offline>"),
    ],
)
def test_context_builder_modes_and_placeholders(
    mode: str,
    expect_chat: bool,
    expect_mirror: bool,
    expected_marker: str,
) -> None:
    inp = ContextInput(
        identity="SAM",
        thread_mode=mode,
        workflow_name="stand-health",
        summaries=("старая сводка",),
        chat_turns=[{"role": "user", "content": "обычный диалог"}],
        mirror_turns=[{"role": "user", "content": "зеркало треда"}],
        rag="рекомендация из памяти",
        message="текущий повод",
    )
    blocks = build_context_blocks(inp)
    stats = block_stats(blocks)
    assert stats["1a_identity"] > 0
    assert stats["6_associations"] > 0  # ассоциации активны во всех 3 режимах, включая alone-workflow!

    msgs = build_context_messages(inp)
    assert expected_marker in msgs[0]["content"]
    all_mid = [m["content"] for m in msgs[1:-1]]
    assert ("обычный диалог" in all_mid) is expect_chat
    assert ("зеркало треда" in all_mid) is expect_mirror
    assert "рекомендация из памяти" in msgs[-1]["content"]


def test_ingest_to_board_or_inline_and_memory_pressure_line() -> None:
    board = WorkingBoard(max_chars=10_000)
    short, slot1 = ingest_to_board_or_inline("привет", board, threshold_chars=100)
    assert short == "привет" and slot1 is None

    big = "большая копипаста\n" * 50
    stub, slot2 = ingest_to_board_or_inline(big, board, source_hint="paste", threshold_chars=100)
    assert slot2 is not None and slot2 in stub and len(stub) < 400

    line = memory_pressure_line(board, incoming_rate_per_min=2.4, active_channels=("голос", "чат"))
    assert "доска" in line and "PIN_TOP" in line and f"под вытеснением: {slot2}" in line
    assert "поток ~2.4K/мин" in line and "голос, чат" in line


def test_pre_turn_evict_acked_removes_confirmed_ids_from_any_depth(tmp_path: Path) -> None:
    store = ContextJournal(tmp_path, max_chars=50_000)
    ids = store.append([
        {"role": "user", "content": "старая 1"},
        {"role": "assistant", "content": "ответ 1"},
        {"role": "user", "content": "свежая 2"},
        {"role": "assistant", "content": "ответ 2"},
    ])
    # Подтверждаем записи из глубины (ids[0], ids[2]) -> вырезаются точно они, остальные остаются в порядке
    removed = store.evict_acked([ids[0], ids[2], "nonexistent"])
    assert removed == 2
    remaining = store.peek_tail(10)
    assert [r["id"] for r in remaining] == [ids[1], ids[3]]
    assert [r["content"] for r in remaining] == ["ответ 1", "ответ 2"]


@pytest.mark.parametrize(
    "pin_down_sequence",
    [
        ("v1 файла", "v2 с правкой", None),
        ("alpha.py код", "beta.py новый файл", "gamma.py третья замена"),
    ],
    ids=["edit-same-file", "swap-edited-files"],
)
def test_pin_down_keeps_system_prefix_and_thread_byte_identical(pin_down_sequence) -> None:
    """KV-кэш инвариант pin_down: правка, замена и снятие файла внизу НЕ меняют system и историю треда."""
    board = WorkingBoard(max_chars=10_000)
    board.put("sys_contract", "неизменный контракт", pinned=True)
    chat = [{"role": "user", "content": "привет"}, {"role": "assistant", "content": "готов к работе"}]

    def _snap(msg: str) -> list[dict]:
        return build_context_messages(
            ContextInput(
                identity="Я SAM",
                rules=("Не врать",),
                household="Дом: Володя",
                infra="CLI",
                board=board,
                summaries=("Ранняя сводка",),
                chat_turns=chat,
                rag="Факт из памяти",
                time_line="2026-12-18 03:40",
                message=msg,
            )
        )

    board.pin_bottom("active_file", pin_down_sequence[0], ttl_turns=3)
    m0 = _snap("шаг 0")
    assert "### [PIN_TOP:sys_contract @" in m0[0]["content"]
    assert "active_file" not in m0[0]["content"]
    assert "<pinned_bottom>" in m0[-1]["content"]
    assert pin_down_sequence[0] in m0[-1]["content"]
    assert "### [BLOB:active_file]" not in m0[-1]["content"]
    assert m0[-1]["content"].index("<pinned_bottom>") < m0[-1]["content"].index("шаг 0")

    for step_idx, next_val in enumerate(pin_down_sequence[1:], start=1):
        if next_val is None:
            board.drop("active_file")
        else:
            board.pin_bottom("active_file", next_val)
        mk = _snap(f"шаг {step_idx}")
        assert mk[0] == m0[0]
        assert mk[1:-1] == m0[1:-1]
        if next_val is None:
            assert "<pinned_bottom>" not in mk[-1]["content"]
            assert "<pinned_bottom />" in mk[-1]["content"]
        else:
            assert next_val in mk[-1]["content"]
            assert pin_down_sequence[step_idx - 1] not in mk[-1]["content"]


@pytest.mark.parametrize(
    "case_name, prev_text, expect_mode, expect_sec, expect_line, expect_col, expect_at_end",
    [
        ("no_base", None, "no_baseline", None, None, None, False),
        ("full_hit", "same", "full_hit", None, None, None, False),
        ("pin_top_mid_line", "edit_mid", "break", "2_pinned", 1, 6, False),
        ("pin_bot_added", "prefix_only", "break", "6b_pinned_bottom", 0, 0, False),
        ("tail_removed", "extra_tail", "break", "7_turn_context", 1, 0, True),
    ],
)
def test_compute_kv_diff_1to1_exact_line_and_col(
    case_name: str,
    prev_text: str | None,
    expect_mode: str,
    expect_sec: str | None,
    expect_line: int | None,
    expect_col: int | None,
    expect_at_end: bool,
) -> None:
    sections_base = [
        {"key": "1a_identity", "label": "[1a] Identity", "content": "Я SAM"},
        {"key": "2_pinned", "label": "[2] PIN_TOP", "content": "### [PIN_TOP:plan]\nalpha beta"},
        {"key": "6b_pinned_bottom", "label": "[6b] PIN_BOTTOM", "content": "### [PIN_BOTTOM:err]\ntrace"},
        {"key": "7_turn_context", "label": "[7] Turn", "content": "step 1"},
    ]
    curr_text, spans = build_canonical_prompt(sections_base)
    if prev_text == "same":
        baseline = curr_text
    elif prev_text == "edit_mid":
        baseline = curr_text.replace("alpha beta", "alpha Xeta")
    elif prev_text == "prefix_only":
        base_only_prefix, _ = build_canonical_prompt(sections_base[:2])
        baseline = base_only_prefix
    elif prev_text == "extra_tail":
        baseline = curr_text + "\nmore tail"
    else:
        baseline = None

    kv = compute_kv_diff(baseline, curr_text, spans, baseline_source="test", baseline_seq=7)
    assert kv["mode"] == expect_mode
    assert kv["break_section"] == expect_sec
    assert kv["break_section_line"] == expect_line
    assert kv["break_col"] == expect_col
    assert kv["break_at_end"] is expect_at_end
    if expect_mode == "full_hit":
        assert kv["hit_pct"] == 100.0
    if case_name == "pin_top_mid_line":
        assert kv["curr_line_preview"] == "alpha beta"
        assert kv["prev_line_preview"] == "alpha Xeta"


def test_extract_context_slice_guards_and_filters() -> None:
    board = WorkingBoard(max_chars=8_000)
    board.pin_top("plan", "шаг первый\nшаг второй", now=1_700_000_000.0)
    frame = inspect_context_frame(
        ContextInput(identity="SAM", board=board, chat_turns=[{"role": "user", "content": "привет"}], message="итог"),
        thread_docs=[{"_id": "msg_123456", "role": "user", "content": "привет"}],
        bucket_specs=[{"level": 0, "max_msgs": 10, "max_tokens": 1000, "evict_pct": 50}],
    )

    with pytest.raises(ValueError, match="фильтра"):
        extract_context_slice(frame, session_id="demo")

    toc = extract_context_slice(frame, session_id="demo", toc=True)
    assert "SECTIONS:" in toc["text"] and "plan" in toc["text"]

    sec = extract_context_slice(frame, session_id="demo", sections=["2_pinned"], include_headers=False)
    assert "### [PIN_TOP:plan" in sec["text"] and "шаг второй" in sec["text"]

    blk = extract_context_slice(frame, session_id="demo", blocks=["plan"])
    assert "=== slot:plan [top] ===" in blk["text"]

    msg_blk = extract_context_slice(frame, session_id="demo", blocks=["msg_12"])
    assert "[user] привет" in msg_blk["text"]

    b0 = extract_context_slice(frame, session_id="demo", buckets=["B0"])
    assert "bucket:B0" in b0["text"] and "[user] привет" in b0["text"]

    # Пагинация и жёсткая обрезка min cap=200
    long_board = WorkingBoard(max_chars=8_000)
    long_board.pin_top("big", "X" * 500, now=1_700_000_000.0)
    long_frame = inspect_context_frame(ContextInput(identity="SAM", board=long_board))
    paged = extract_context_slice(long_frame, session_id="demo", blocks=["big"], offset=50, max_chars=200)
    assert paged["truncated"] is True and paged["returned_chars"] == 200
    assert "offset=250&max_chars=200" in paged["text"]


@pytest.mark.parametrize(
    "block_name, open_tag, close_tag",
    [
        ("1a_identity", "<identity>", "</identity>"),
        ("1b_rules", "<rules>", "</rules>"),
        ("1c_household", "<household>", "</household>"),
        ("1d_infra", "<infra>", "</infra>"),
        ("2_pinned", "<pinned_top>", "</pinned_top>"),
        ("3_summaries", "<summaries>", "</summaries>"),
        ("5_board_blobs", "<working_board>", "</working_board>"),
        ("5b_tool_activity", "<tool_activity>", "</tool_activity>"),
        ("6_associations", "<associations>", "</associations>"),
        ("6b_pinned_bottom", "<pinned_bottom>", "</pinned_bottom>"),
        ("7_turn_context", "<turn_context>", "</turn_context>"),
    ],
)
def test_all_sections_have_uniform_xml_wrappers(block_name: str, open_tag: str, close_tag: str) -> None:
    board = WorkingBoard(max_chars=8_000)
    board.pin_top("p", "pinned")
    board.put("b", "blob")
    board.pin_bottom("bot", "bottom")
    blocks = {
        b.name: b
        for b in build_context_blocks(
            ContextInput(
                identity="Я SAM",
                rules=("Правило",),
                household="Дом",
                infra="Скиллы",
                board=board,
                tool_activity=("call:list_memories()",),
                summaries=("Сводка",),
                rag="Факт",
                message="Привет",
            )
        )
    }
    content = blocks[block_name].content
    assert content.startswith(open_tag) and content.endswith(close_tag)


def test_native_tools_section_renders_and_updates_prefix_hash() -> None:
    tools_v1 = [
        {
            "type": "function",
            "function": {
                "name": "list_memories",
                "description": "Поиск в памяти",
                "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
            },
        }
    ]
    tools_v2 = [
        *tools_v1,
        {
            "type": "function",
            "function": {
                "name": "remember",
                "description": "Сохранить факт",
                "parameters": {"type": "object", "properties": {"fact": {"type": "string"}}, "required": ["fact"]},
            },
        },
    ]
    f1 = inspect_context_frame(ContextInput(identity="SAM", tools=tuple(tools_v1)))
    f2 = inspect_context_frame(ContextInput(identity="SAM", tools=tuple(tools_v2)))
    sec1 = next(s for s in f1["sections"] if s["key"] == "1e_tools")
    sec2 = next(s for s in f2["sections"] if s["key"] == "1e_tools")
    assert '<tools count="1">' in sec1["content"] and "list_memories(query*)" in sec1["content"]
    assert '<tools count="2">' in sec2["content"] and "remember(fact*)" in sec2["content"]
    assert f1["totals"]["prefix_hash"] != f2["totals"]["prefix_hash"]
    msgs = build_context_messages(ContextInput(identity="SAM", tools=tuple(tools_v2), message="hi"))
    assert "<tools count=" not in msgs[0]["content"]


def test_inspect_context_frame_renders_openai_tool_calls_and_tool_names() -> None:
    chat_turns = [
        {"role": "user", "content": "прочти файл poem.md"},
        {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": "h12345678",
                    "type": "function",
                    "function": {"name": "spawn_agent", "arguments": '{"name": "read_poem", "description": "read"}'},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "h12345678", "content": "итог этого прошлого вызова в истории не сохранён"},
    ]
    thread_docs = [
        {"_id": "u1", "role": "user", "content": "прочти файл poem.md"},
        {"_id": "tc1", "role": "tool_call", "tool_name": "spawn_agent", "tool_args": {"name": "read_poem"}},
        {"_id": "tr1", "role": "tool", "tool_name": "spawn_agent", "content": "ok"},
    ]
    frame = inspect_context_frame(
        ContextInput(identity="SAM", chat_turns=chat_turns, message="дальше"),
        thread_docs=thread_docs,
    )
    sec_4 = next(s for s in frame["sections"] if s["key"] == "4_thread")
    lines = sec_4["content"].splitlines()
    assert "[assistant]" not in lines
    assert any(ln.startswith('[assistant] call:spawn_agent({"name": "read_poem"') for ln in lines)
    assert any(ln.startswith("[tool] (spawn_agent) итог этого прошлого вызова") for ln in lines)
    assert sec_4["tokens"] > 0
    all_items = [it for b in frame["thread"]["buckets"] for it in b.get("items", [])]
    tc_item = next(it for it in all_items if it["id"] == "tc1")
    assert tc_item["content"].startswith('call:spawn_agent({"name": "read_poem"})')


@pytest.mark.parametrize(
    "block_name, expected_role, expected_cacheable, expected_tag",
    [
        ("2_pinned", "system", True, "<pinned_top />"),
        ("5_board_blobs", "user", False, "<working_board />"),
        ("6b_pinned_bottom", "user", False, "<pinned_bottom />"),
    ],
)
def test_empty_working_board_renders_self_closing_xml_zones_1to1(
    block_name: str,
    expected_role: str,
    expected_cacheable: bool,
    expected_tag: str,
) -> None:
    inp = ContextInput(identity="Я SAM", board=WorkingBoard(max_chars=8_000), message="привет")
    blocks = {b.name: b for b in build_context_blocks(inp)}
    assert block_name in blocks
    assert blocks[block_name].role == expected_role
    assert blocks[block_name].cacheable is expected_cacheable
    assert blocks[block_name].content == expected_tag

    frame = inspect_context_frame(inp)
    sec = next(s for s in frame["sections"] if s["key"] == block_name)
    assert sec["content"] == expected_tag
    assert sec["chars"] == len(expected_tag)


def test_thread_turn_spans_map_metadata_structurally_without_text_parsing() -> None:
    thread_docs = [
        {
            "_id": "sum_b2",
            "role": "summary",
            "is_summary": True,
            "compression_level": 2,
            "content": "сжатый итог без префикса\nвторая строка итога",
        },
        {
            "_id": "user_quote",
            "role": "user",
            "content": "[Сводка B3] это просто цитата",
        },
    ]
    chat_turns = [
        {"role": "assistant", "content": "сжатый итог без префикса\nвторая строка итога"},
        {"role": "user", "content": "[Сводка B3] это просто цитата"},
    ]

    frame = inspect_context_frame(
        ContextInput(identity="SAM", chat_turns=chat_turns, message="дальше"),
        thread_docs=thread_docs,
        keep_recent=1,
    )
    spans = frame["thread"]["turn_spans"]
    assert len(spans) == 2
    assert spans[0] == {
        "start_line": 0,
        "end_line": 1,
        "item_id": "sum_b2",
        "role": "summary",
        "compression_level": 2,
        "is_summary": True,
        "protected_tail": False,
        "chars": len(thread_docs[0]["content"]),
    }
    assert spans[1] == {
        "start_line": 2,
        "end_line": 2,
        "item_id": "user_quote",
        "role": "user",
        "compression_level": 0,
        "is_summary": False,
        "protected_tail": True,
        "chars": len(thread_docs[1]["content"]),
    }

    # Когда сводки вынесены в [3], а chat_turns содержит только живые реплики -> сопоставление с non_sum
    frame_non_sum = inspect_context_frame(
        ContextInput(identity="SAM", chat_turns=[chat_turns[1]], message="дальше"),
        thread_docs=thread_docs,
        keep_recent=1,
    )
    spans_non_sum = frame_non_sum["thread"]["turn_spans"]
    assert len(spans_non_sum) == 1
    assert spans_non_sum[0]["item_id"] == "user_quote"
    assert spans_non_sum[0]["is_summary"] is False
    assert spans_non_sum[0]["compression_level"] == 0


@pytest.mark.parametrize("summary_turn_role", ["summary", "user", "assistant"])
def test_thread_turn_spans_no_id_shift_when_expired_tool_omitted(summary_turn_role: str) -> None:
    """Пропуск просроченного tool в chat_turns (3 vs 4) не сдвигает item_id и не путает сводку с user."""
    thread_docs = [
        {"_id": "sum_b2", "role": "summary", "is_summary": True, "compression_level": 2, "content": "итог по прошлым шагам"},
        {"_id": "u1", "role": "user", "content": "вопрос пользователя"},
        {"_id": "expired_tool", "role": "tool", "content": "просроченный вывод"},
        {"_id": "a1", "role": "assistant", "content": "ответ ассистента"},
    ]
    chat_turns = [
        {"role": summary_turn_role, "content": "[Сводка B2] итог по прошлым шагам"},
        {"role": "user", "content": "вопрос пользователя"},
        {"role": "assistant", "content": "ответ ассистента"},
    ]

    frame = inspect_context_frame(
        ContextInput(identity="SAM", chat_turns=chat_turns, message="дальше"),
        thread_docs=thread_docs,
        keep_recent=1,
    )
    spans = frame["thread"]["turn_spans"]
    assert [(s["item_id"], s["compression_level"], s["is_summary"]) for s in spans] == [
        ("sum_b2", 2, True),
        ("u1", 0, False),
        ("a1", 0, False),
    ]

    # Неизвестный синтетический tool-ход не получает чужой item_id (отдаётся None)
    frame_extra = inspect_context_frame(
        ContextInput(
            identity="SAM",
            chat_turns=[chat_turns[1], {"role": "tool", "content": "untracked"}, chat_turns[2]],
            message="дальше",
        ),
        thread_docs=[thread_docs[1], thread_docs[3]],
    )
    assert [s["item_id"] for s in frame_extra["thread"]["turn_spans"]] == ["u1", None, "a1"]
