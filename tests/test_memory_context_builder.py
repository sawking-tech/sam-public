"""Параметризованные тесты модуля сборки контекста `memory/context_builder.py` и pre-turn ACK (#47, ADR-031)."""
from __future__ import annotations

from pathlib import Path

import pytest

from cortex.core.working_board import WorkingBoard
from cortex.supervisor.recovery_agent import RecoverySessionStore
from memory import (
    MODE_ISOLATED_WORKFLOW,
    MODE_MIRROR_FALLBACK,
    MODE_NORMAL,
    ContextInput,
    block_stats,
    build_context_blocks,
    build_context_messages,
    ingest_to_board_or_inline,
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
    assert "### [PIN:sys_contract]" in m1[0]["content"]
    # Незакреплённые слоты, RAG и время НЕ попали в system, а ушли в последний user-блок
    assert "file_a" not in m1[0]["content"]
    assert "2026-12-17" not in m1[0]["content"]
    assert "Факт 1" not in m1[0]["content"]
    # При этом pinned не дублируется в блоке <working_board> (render_blobs рендерит только unpinned + toc)
    assert "### [PIN:sys_contract]" not in m2[-1]["content"]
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
    assert stats["6_recommendations"] > 0  # рекомендации активны во всех 3 режимах, включая alone-workflow!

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
    assert "доска" in line and "pinned" in line and f"под вытеснением: {slot2}" in line
    assert "поток ~2.4K/мин" in line and "голос, чат" in line


def test_pre_turn_evict_acked_removes_confirmed_ids_from_any_depth(tmp_path: Path) -> None:
    store = RecoverySessionStore(tmp_path, max_chars=50_000)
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

    board.pin_down("active_file", pin_down_sequence[0], ttl_turns=3)
    m0 = _snap("шаг 0")
    assert "### [PIN:sys_contract]" in m0[0]["content"]
    assert "active_file" not in m0[0]["content"]
    assert "<pinned_bottom>" in m0[-1]["content"]
    assert pin_down_sequence[0] in m0[-1]["content"]
    assert "### [BLOB:active_file]" not in m0[-1]["content"]
    assert m0[-1]["content"].index("<pinned_bottom>") < m0[-1]["content"].index("шаг 0")

    for step_idx, next_val in enumerate(pin_down_sequence[1:], start=1):
        if next_val is None:
            board.drop("active_file")
        else:
            board.pin_down("active_file", next_val)
        mk = _snap(f"шаг {step_idx}")
        assert mk[0] == m0[0]
        assert mk[1:-1] == m0[1:-1]
        if next_val is None:
            assert "<pinned_bottom>" not in mk[-1]["content"]
        else:
            assert next_val in mk[-1]["content"]
            assert pin_down_sequence[step_idx - 1] not in mk[-1]["content"]
