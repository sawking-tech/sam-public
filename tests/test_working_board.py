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
    r1 = run_cli("put", "code_ref", "--pin-top", "--pos", "top", stdin_text=multiline)
    assert r1.returncode == 0 and "PIN_TOP:code_ref" in r1.stdout

    r2 = run_cli("put", "step1", "--content", "проверил логи")
    r3 = run_cli("put", "step2", "--content", "поднял шлюз")
    assert r2.returncode == 0 and r3.returncode == 0

    r4 = run_cli("pack", "done_steps", "--ids", "step1,step2", "--summary", "логи проверены, шлюз поднят")
    assert r4.returncode == 0 and "done_steps" in r4.stdout

    r5 = run_cli("render")
    assert r5.returncode == 0
    assert "### [L1:PIN_TOP:code_ref]" in r5.stdout
    assert 'return "quoted \'text\' <xml> & $var"' in r5.stdout
    assert "### [L1:done_steps]" in r5.stdout


def test_working_board_pin_bottom_budget_fifo_survival_and_ttl_tick() -> None:
    from cortex.core.working_board import BoardSlot, PIN_BOTTOM, PIN_NONE, PIN_TOP

    board = WorkingBoard(
        max_chars=380,
        max_pinned_chars=150,
        max_pinned_slots=2,
        max_pinned_bottom_chars=160,
        max_pinned_bottom_slots=2,
    )
    assert "PIN_TOP 0/150 (0/2)" in board.pressure_summary()
    assert "PIN_BOTTOM 0/160 (0/2)" in board.pressure_summary()
    board.put("top_ref", "T" * 60, pinned=True, position="top")
    board.put("old_blob", "B" * 150, pinned=False)
    board.put("mid_blob", "M" * 150, pinned=False)

    # PIN_BOTTOM защищён от FIFO-вытеснения и не попадает в render_pinned / render_blobs
    hot = board.pin_bottom("hot_file", "F" * 120, ttl_turns=2)
    assert hot.pinned is True and hot.pin_zone == PIN_BOTTOM and hot.ttl_turns == 2
    assert [s.id for s in board.slots] == ["top_ref", "mid_blob", "hot_file"]
    assert "### [PIN_TOP:hot_file]" not in board.render_pinned()
    assert "### [BLOB:hot_file]" not in board.render_blobs()
    assert "hot_file" not in board.render_pinned()
    assert "### [PIN_BOTTOM:hot_file @" in board.render_pinned_bottom()
    assert "(ttl=2)]" in board.render_pinned_bottom()
    assert "PIN_BOTTOM:hot_file(120,ttl=2)" in board.toc()
    assert "PIN_BOTTOM 120/160 (1/2)" in board.pressure_summary()

    # Отдельная квота PIN_BOTTOM: превышение max_pinned_bottom_chars даёт BoardBudgetError без порчи состояния
    with pytest.raises(BoardBudgetError):
        board.pin_bottom("hot_2", "G" * 50)
    assert [s.id for s in board.slots] == ["top_ref", "mid_blob", "hot_file"]

    # tick_turn уменьшает ttl и при истечении переносит слот в голову очереди blobs (перед mid_blob!)
    assert board.tick_turn() == []
    assert board.slots[2].ttl_turns == 1 and board.slots[2].pin_zone == PIN_BOTTOM
    assert board.tick_turn() == ["hot_file"]
    assert [s.id for s in board.slots] == ["top_ref", "hot_file", "mid_blob"]
    assert board.slots[1].pinned is False and board.slots[1].pin_zone == PIN_NONE and board.slots[1].ttl_turns is None
    assert board.evict_next_id() == "hot_file"

    # clear_blobs сохраняет только оставшиеся пины (здесь top_ref)
    assert board.clear_blobs() == 2
    assert [s.id for s in board.slots] == ["top_ref"]

    # Обратная совместимость старого формата снимка без pin_zone
    legacy = BoardSlot.from_dict({"id": "old", "content": "abc", "pinned": True})
    assert legacy.pin_zone == PIN_TOP and legacy.pinned is True
    with pytest.raises(BoardError):
        board.put("bad", "x", pinned=True, ttl_turns=2)


@pytest.mark.parametrize("source_zone", ["top", "bottom"])
def test_working_board_unpin_moves_slot_to_head_of_blobs_and_evicts_first(source_zone: str) -> None:
    board = WorkingBoard(max_chars=260, max_pinned_chars=200, max_pinned_bottom_chars=200)
    board.pin_top("anchor", "A" * 40)
    board.put("blob_old", "B" * 80)
    board.put("blob_new", "C" * 80)
    if source_zone == "top":
        board.pin_top("target", "T" * 50)
    else:
        board.pin_bottom("target", "T" * 50, ttl_turns=3)

    unpinned = board.unpin("target")
    assert unpinned.pinned is False and unpinned.ttl_turns is None
    # target встал в голову blobs (сразу после anchor и ДО blob_old)
    assert [s.id for s in board.slots] == ["anchor", "target", "blob_old", "blob_new"]
    assert board.evict_next_id() == "target"

    # При добавлении нового слота именно разпиненный target вытесняется первым, а blob_old/blob_new живут дольше
    board.put("fresh", "F" * 60)
    assert "target" not in [s.id for s in board.slots]
    assert "blob_old" in [s.id for s in board.slots]


def test_working_board_clear_modes() -> None:
    board = WorkingBoard(max_chars=2000)
    board.pin_top("sys", "S" * 20)
    board.put("mid", "M" * 20)
    board.pin_bottom("hot", "H" * 20, ttl_turns=2)

    assert board.clear_except_pin_top() == 2
    assert [s.id for s in board.slots] == ["sys"]
    assert board.clear_all() == 1
    assert board.slots == []


def test_working_board_cli_pin_bottom_unpin_and_tick(tmp_path: Path) -> None:
    board_file = tmp_path / "pin-bottom-board.json"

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
    r_bottom = run_cli("pin-bottom", "draft", "--ttl", "1")
    assert r_bottom.returncode == 0 and "PIN_BOTTOM:draft(2,ttl=1)" in r_bottom.stdout
    r_put_bottom = run_cli("put", "live_cfg", "--content", "cfg v1", "--pin-bottom", "--ttl", "2")
    assert r_put_bottom.returncode == 0 and "PIN_BOTTOM:live_cfg(6,ttl=2)" in r_put_bottom.stdout
    r_unpin = run_cli("unpin", "live_cfg")
    assert r_unpin.returncode == 0 and "PIN_BOTTOM:live_cfg" not in r_unpin.stdout
    r_tick = run_cli("tick")
    assert r_tick.returncode == 0 and "expired=draft" in r_tick.stdout
    r_bad = run_cli("put", "bad", "--content", "x", "--pin", "--pin-bottom")
    assert r_bad.returncode == 2


@pytest.mark.parametrize("zone,author", [("top", "human"), ("bottom", "model")])
def test_working_board_pin_revision_and_timestamp_kv_stability(zone: str, author: str) -> None:
    import time
    from cortex.core.working_board import BoardSlot

    t1 = 1_700_000_000.0
    t2 = t1 + 3600.0
    hhmm1 = time.strftime("%H:%MZ", time.gmtime(t1))
    hhmm2 = time.strftime("%H:%MZ", time.gmtime(t2))

    board = WorkingBoard(max_chars=2000)
    if zone == "top":
        s1 = board.pin_top("spec", "v1 body", now=t1, updated_by="model")
        rendered1 = board.render_pinned()
        assert f"### [PIN_TOP:spec @{hhmm1}]" in rendered1
    else:
        s1 = board.pin_bottom("spec", "v1 body", ttl_turns=2, now=t1, updated_by="model")
        rendered1 = board.render_pinned_bottom()
        assert f"### [PIN_BOTTOM:spec @{hhmm1} (ttl=2)]" in rendered1
    assert s1.revision == 1
    assert "edited:" not in rendered1

    # Повторный put с тем же текстом не сбрасывает ревизию, время и KV-префикс
    s_same = board.put("spec", "v1 body", now=t2)
    assert s_same.revision == 1 and s_same.updated_at == t1
    rendered_same = board.render_pinned() if zone == "top" else board.render_pinned_bottom()
    assert rendered_same == rendered1

    # Правка контента поднимает ревизию и добавляет edited:<actor>
    if zone == "top":
        s2 = board.pin_top("spec", "v2 body", now=t2, updated_by=author)
        rendered2 = board.render_pinned()
        assert f"### [PIN_TOP:spec @{hhmm2} v2 edited:{author}]" in rendered2
    else:
        s2 = board.pin_bottom("spec", "v2 body", ttl_turns=2, now=t2, updated_by=author)
        rendered2 = board.render_pinned_bottom()
        assert f"### [PIN_BOTTOM:spec @{hhmm2} v2 edited:{author} (ttl=2)]" in rendered2
    assert s2.revision == 2 and s2.updated_by == author

    # Roundtrip to_dict / from_dict и совместимость со старыми JSON без revision/updated_by
    reloaded = BoardSlot.from_dict(s2.to_dict())
    assert reloaded.revision == 2 and reloaded.updated_by == author
    legacy = BoardSlot.from_dict({"id": "old", "content": "x", "pinned": True})
    assert legacy.revision == 1 and legacy.updated_by == ""
    assert "### [PIN_TOP:old]" in WorkingBoard(slots=[legacy]).render_pinned()
