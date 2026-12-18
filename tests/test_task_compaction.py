"""Параметризованные тесты рабочего режима памяти задач `TaskCompaction` и квоты `pinned` (#46, ADR-031)."""
from __future__ import annotations

import pytest

from cortex.core.task_compaction import (
    compact_for_storage,
    compact_task_messages,
    offload_tool_result,
)
from cortex.core.working_board import BoardBudgetError, WorkingBoard


def test_working_board_enforces_pinned_chars_and_slots_quota() -> None:
    board = WorkingBoard(max_chars=1000, max_pinned_chars=400, max_pinned_slots=2)
    board.put("p1", "A" * 200, pinned=True)
    board.put("p2", "B" * 150, pinned=True)

    # 3-й pinned превышает max_pinned_slots=2
    with pytest.raises(BoardBudgetError, match="квота PIN_TOP"):
        board.put("p3", "C" * 10, pinned=True)

    # Превышение max_pinned_chars=400 с подсказкой самых тяжёлых слотов
    with pytest.raises(BoardBudgetError, match="p1\\(200\\)"):
        board.put("p2", "B" * 250, pinned=True)

    # При этом незакреплённые слоты спокойно используют оставшийся бюджет до 1000
    board.put("u1", "X" * 500, pinned=False)
    assert board.total_chars == 850


def test_offload_tool_result_keeps_small_inline_and_offloads_large_to_board() -> None:
    board = WorkingBoard(max_chars=20_000)

    small_text, small_slot = offload_tool_result("read_file", {"path": "a.py"}, "short", board, threshold_chars=100)
    assert small_text == "short" and small_slot is None and board.slots == []

    big = "def foo():\n    return 1\n" * 100
    stub, slot_id = offload_tool_result("read_file", {"path": "gateway/runner.py"}, big, board, threshold_chars=100)
    assert slot_id is not None and slot_id in stub
    assert "свёрнутый вывод read_file" in stub
    assert len(stub) < 400
    assert board.slots[0].id == slot_id and board.slots[0].content == big and board.slots[0].pinned is False


@pytest.mark.parametrize("trigger_ratio, expect_compact", [(0.75, True), (0.95, False)])
def test_compact_task_messages_triggers_only_near_window_cap_and_protects_tail(
    trigger_ratio: float,
    expect_compact: bool,
) -> None:
    msgs = [
        {"role": "system", "content": "SYS"},
        {"role": "user", "content": "Напиши код"},
        {"role": "tool", "name": "read_file", "content": "OLD_FILE_CONTENT\n" * 400},
        {"role": "assistant", "content": "Понял сигнатуры old_file"},
        {"role": "tool", "name": "read_file", "content": "RECENT_FILE_CONTENT\n" * 80},
        {"role": "assistant", "content": "Правлю recent_file"},
    ]
    out, did = compact_task_messages(msgs, max_window_chars=10_000, trigger_ratio=trigger_ratio, protected_tail=2)
    assert did is expect_compact
    if expect_compact:
        assert out[2]["content"].startswith("[свёрнутый вывод read_file:")
        assert "RECENT_FILE_CONTENT" in out[4]["content"]  # защищённый хвост не тронут
        assert out[3]["content"] == "Понял сигнатуры old_file"  # рассуждения не тронуты


def test_compact_for_storage_strips_repo_dumps_from_db_payload() -> None:
    msgs = [
        {"role": "user", "content": "Разбери репо"},
        {"role": "tool", "name": "read_file", "content": "class Big:\n    pass\n" * 500},
        {"role": "assistant", "content": "Готово, поправил баг."},
    ]
    stored = compact_for_storage(msgs, max_tool_chars=300)
    assert stored[0]["content"] == "Разбери репо"
    assert stored[2]["content"] == "Готово, поправил баг."
    assert len(stored[1]["content"]) < 400
    assert stored[1]["content"].startswith("[свёрнутый вывод read_file:")
