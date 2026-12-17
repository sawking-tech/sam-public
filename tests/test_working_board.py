"""Параметризованные тесты L1 WorkingBoard (единая очередь с pinned, бюджет, pack, move, CLI stdin)."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from cortex.core.working_board import BoardBudgetError, BoardError, WorkingBoard


def test_working_board_pinned_survives_fifo_eviction_and_rejects_pinned_overflow() -> None:
    board = WorkingBoard(max_chars=300, max_pinned_chars=250)
    board.put("sys_ref", "A" * 100, pinned=True, position="top")
    board.put("old_note", "B" * 100, pinned=False)
    board.put("mid_note", "C" * 100, pinned=False)
    assert [s.id for s in board.slots] == ["sys_ref", "old_note", "mid_note"]

    # Добавление нового блока вытесняет самый старый unpinned (`old_note`), но НЕ трогает `sys_ref`!
    board.put("hot_focus", "D" * 100, pinned=True, position="bottom")
    assert [s.id for s in board.slots] == ["sys_ref", "mid_note", "hot_focus"]

    # Если пытаемся закрепить больше `max_chars` одними pinned -> честный BoardBudgetError без порчи состояния.
    with pytest.raises(BoardBudgetError):
        board.put("too_big", "E" * 200, pinned=True)
    assert [s.id for s in board.slots] == ["sys_ref", "mid_note", "hot_focus"]


@pytest.mark.parametrize(
    "target_pos, expected_order",
    [
        ("top", ["c", "a", "b"]),
        ("bottom", ["a", "b", "c"]),
        (1, ["a", "c", "b"]),
        (0, ["c", "a", "b"]),
    ],
)
def test_working_board_move_positions(target_pos, expected_order: list[str]) -> None:
    board = WorkingBoard(max_chars=1000)
    board.put("a", "1")
    board.put("b", "2")
    board.put("c", "3")
    board.move("c", target_pos)
    assert [s.id for s in board.slots] == expected_order


def test_working_board_pack_preserves_place_and_frees_budget() -> None:
    board = WorkingBoard(max_chars=1000)
    board.put("sys", "S" * 50, pinned=True)
    board.put("file1", "X" * 200)
    board.put("file2", "Y" * 200)
    board.put("focus", "F" * 50, pinned=True)

    board.pack(["file1", "file2"], "files_summary", "compact", pinned=False)
    assert [s.id for s in board.slots] == ["sys", "files_summary", "focus"]
    assert board.total_chars == 50 + len("compact") + 50


def test_working_board_scrubs_secrets_persists_and_drops(tmp_path: Path) -> None:
    path = tmp_path / "board.json"
    board = WorkingBoard(path=path, max_chars=2000)
    board.put("cfg", '{"api_key": "secret_value_12345"}', pinned=True)
    assert board.save() is True

    reloaded = WorkingBoard.load(path)
    assert len(reloaded.slots) == 1
    assert "secret_value_12345" not in reloaded.slots[0].content
    assert "[секрет]" in reloaded.slots[0].content
    assert reloaded.drop("cfg") is True
    assert reloaded.slots == []

    with pytest.raises(BoardError):
        reloaded.move("nonexistent", "top")


def test_working_board_purge_matching_and_clear_blobs() -> None:
    board = WorkingBoard(max_chars=5000)
    board.put("safe_pin", "контракт", pinned=True)
    board.put("bad_pin", "галлюцинация X", pinned=True)
    board.put("bad_blob", "галлюцинация Y", pinned=False)
    board.put("ok_blob", "нормальный файл", pinned=False)

    # По умолчанию purge не трогает pinned
    assert board.purge_matching("галлюцинация") == ["bad_blob"]
    assert [s.id for s in board.slots] == ["safe_pin", "bad_pin", "ok_blob"]

    # С include_pinned=True вычищает даже успевший запиниться бред
    assert board.purge_matching("галлюцинация", include_pinned=True) == ["bad_pin"]
    assert [s.id for s in board.slots] == ["safe_pin", "ok_blob"]

    # clear_blobs сбрасывает все незакреплённые слоты, оставляя проверенные pinned
    assert board.clear_blobs() == 1
    assert [s.id for s in board.slots] == ["safe_pin"]


def test_working_board_cli_supports_multiline_stdin_put_move_pack_and_render(tmp_path: Path) -> None:
    board_file = tmp_path / "cli-board.json"

    def run_cli(*args: str, stdin_text: str | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", "cortex.core.working_board", "--file", str(board_file), *args],
            input=stdin_text,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )

    multiline = 'def hello():\n    return "quoted \'text\' <xml> & $var"'
    r1 = run_cli("put", "code_ref", "--pin", "--pos", "top", stdin_text=multiline)
    assert r1.returncode == 0 and "PIN:code_ref" in r1.stdout

    r2 = run_cli("put", "step1", "--content", "проверил логи")
    r3 = run_cli("put", "step2", "--content", "поднял шлюз")
    assert r2.returncode == 0 and r3.returncode == 0

    r4 = run_cli("pack", "done_steps", "--ids", "step1,step2", "--summary", "логи проверены, шлюз поднят")
    assert r4.returncode == 0 and "done_steps" in r4.stdout

    r5 = run_cli("render")
    assert r5.returncode == 0
    assert "### [L1:PIN:code_ref]" in r5.stdout
    assert 'return "quoted \'text\' <xml> & $var"' in r5.stdout
    assert "### [L1:done_steps]" in r5.stdout


def test_working_board_pin_down_budget_fifo_survival_and_ttl_tick() -> None:
    from cortex.core.working_board import BoardSlot, PIN_BOTTOM, PIN_NONE, PIN_TOP

    board = WorkingBoard(
        max_chars=380,
        max_pinned_chars=150,
        max_pinned_slots=2,
        max_pinned_bottom_chars=160,
        max_pinned_bottom_slots=2,
    )
    board.put("top_ref", "T" * 60, pinned=True, position="top")
    board.put("old_blob", "B" * 150, pinned=False)
    board.put("mid_blob", "M" * 150, pinned=False)

    # pin_down защищён от FIFO-вытеснения и не попадает в render_pinned / render_blobs
    hot = board.pin_down("hot_file", "F" * 120, ttl_turns=2)
    assert hot.pinned is True and hot.pin_zone == PIN_BOTTOM and hot.ttl_turns == 2
    assert [s.id for s in board.slots] == ["top_ref", "mid_blob", "hot_file"]
    assert "### [PIN:hot_file]" not in board.render_pinned()
    assert "### [BLOB:hot_file]" not in board.render_blobs()
    assert "hot_file" not in board.render_pinned()
    assert "### [PIN_DOWN:hot_file (ttl=2)]" in board.render_pinned_bottom()
    assert "PIN_DOWN:hot_file(120,ttl=2)" in board.toc()
    assert "pin_down 120/160 (1/2)" in board.pressure_summary()

    # Отдельная квота pin_down: превышение max_pinned_bottom_chars даёт BoardBudgetError без порчи состояния
    with pytest.raises(BoardBudgetError):
        board.pin_down("hot_2", "G" * 50)
    assert [s.id for s in board.slots] == ["top_ref", "mid_blob", "hot_file"]

    # clear_blobs сохраняет как PIN_TOP, так и PIN_BOTTOM
    assert board.clear_blobs() == 1
    assert [s.id for s in board.slots] == ["top_ref", "hot_file"]

    # tick_turn уменьшает ttl и автоматически размораживает слот на 0 -> PIN_NONE
    assert board.tick_turn() == []
    assert board.slots[1].ttl_turns == 1 and board.slots[1].pin_zone == PIN_BOTTOM
    assert board.tick_turn() == ["hot_file"]
    assert board.slots[1].pinned is False and board.slots[1].pin_zone == PIN_NONE and board.slots[1].ttl_turns is None

    # Обратная совместимость старого формата снимка без pin_zone
    legacy = BoardSlot.from_dict({"id": "old", "content": "abc", "pinned": True})
    assert legacy.pin_zone == PIN_TOP and legacy.pinned is True
    with pytest.raises(BoardError):
        board.put("bad", "x", pinned=True, ttl_turns=2)


def test_working_board_cli_pin_down_and_tick(tmp_path: Path) -> None:
    board_file = tmp_path / "pin-down-board.json"

    def run_cli(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-m", "cortex.core.working_board", "--file", str(board_file), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )

    assert run_cli("put", "draft", "--content", "v1").returncode == 0
    r_down = run_cli("pin-down", "draft", "--ttl", "1")
    assert r_down.returncode == 0 and "PIN_DOWN:draft(2,ttl=1)" in r_down.stdout
    r_put_down = run_cli("put", "live_cfg", "--content", "cfg v1", "--pin-down", "--ttl", "2")
    assert r_put_down.returncode == 0 and "PIN_DOWN:live_cfg(6,ttl=2)" in r_put_down.stdout
    r_tick = run_cli("tick")
    assert r_tick.returncode == 0 and "expired=draft" in r_tick.stdout and "PIN_DOWN:live_cfg(6,ttl=1)" in r_tick.stdout
    r_bad = run_cli("put", "bad", "--content", "x", "--pin", "--pin-down")
    assert r_bad.returncode == 2
