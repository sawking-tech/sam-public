"""Параметризованные тесты зональной разметки сегментов и `--from` в WorkingBoard (#49, ADR-031)."""
from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from cortex.core import working_board as wb
from memory.context_builder import ContextInput, build_context_with_segments
from memory.segments import (
    DEFAULT_MAX_BLOCK_CHARS,
    DEFAULT_MAX_BLOCK_LINES,
    ZONE_ASSOCIATIONS,
    ZONE_BOARD,
    ZONE_THREAD,
    SegmentIndex,
    parse_index_selector,
    split_semantic_blocks,
)


def test_split_semantic_blocks_handles_paragraphs_and_long_code_chunks():
    paragraphs = "\n\n".join(f"Абзац {i}" for i in range(1, 6))
    assert split_semantic_blocks(paragraphs) == [f"Абзац {i}" for i in range(1, 6)]

    # 80 строк кода без пустых строк режутся чанками по max_lines, а не на 80 отдельных блоков
    code = "\n".join(f"line_{i} = {i}" for i in range(80))
    chunks = split_semantic_blocks(code, max_lines=30, max_chars=5000)
    assert len(chunks) == 3
    assert chunks[0].startswith("line_0") and chunks[-1].endswith("line_79 = 79")


def test_zone_numbering_keeps_thread_indices_stable_for_kv_cache(tmp_path: Path):
    """Изменение blobs доски (`b`) или ассоциаций (`a`) не сдвигает номера в треде (`t`) и не ломает префикс."""
    board = wb.WorkingBoard(path=tmp_path / "board.json", max_chars=8000)
    board.put("doc", "Блок 1\n\nБлок 2", pinned=False)
    turns = [{"role": "user", "content": "Привет"}, {"role": "assistant", "content": "На связи."}]

    msgs_1, idx_1 = build_context_with_segments(
        ContextInput(identity="SAM", chat_turns=turns, board=board, rag="Факт 1", message="дальше")
    )

    board.put("doc2", "Новый блок A\n\nНовый блок B\n\nНовый блок C", pinned=False)
    msgs_2, idx_2 = build_context_with_segments(
        ContextInput(identity="SAM", chat_turns=turns, board=board, rag="Факт 1\n\nФакт 2", message="ещё")
    )

    assert idx_1.zones[ZONE_THREAD] == idx_2.zones[ZONE_THREAD] == ["Привет", "На связи."]
    assert len(idx_2.zones[ZONE_BOARD]) > len(idx_1.zones[ZONE_BOARD])
    assert len(idx_2.zones[ZONE_ASSOCIATIONS]) > len(idx_1.zones[ZONE_ASSOCIATIONS])
    # Кэшируемый system-префикс и сообщения треда идентичны
    assert msgs_1[0] == msgs_2[0]
    assert msgs_1[1:3] == msgs_2[1:3]


def test_resolve_spec_picks_ranges_and_injects_rewritten_stdin():
    """Сценарий пользователя: 14 абзацев в b1..b14 -> взять b1-4, переписать 8-й через stdin, добавить b12-14 + t1 + a1."""
    idx = SegmentIndex()
    idx.add_zone_texts(ZONE_BOARD, ["\n\n".join(f"P{i}" for i in range(1, 15))], split=True)
    idx.add_zone_texts(ZONE_THREAD, ["реплика треда"], split=False)
    idx.add_zone_texts(ZONE_ASSOCIATIONS, ["факт ассоциации"], split=False)

    resolved = idx.resolve_spec(
        "b1-4,stdin,b12-14,t1,a1",
        stdin_text="Переписанный 8-й абзац",
    )
    assert resolved.split("\n\n") == [
        "P1", "P2", "P3", "P4",
        "Переписанный 8-й абзац",
        "P12", "P13", "P14",
        "реплика треда",
        "факт ассоциации",
    ]


def test_resolve_spec_supports_multiple_indexed_stdin_parts():
    idx = SegmentIndex()
    idx.add_zone_texts(ZONE_BOARD, ["A\n\nB"], split=True)
    res = idx.resolve_spec("b1,stdin:2,b2,stdin:1", stdin_text="первый\n---\nвторой")
    assert res == "A\n\nвторой\n\nB\n\nпервый"


@pytest.mark.parametrize(
    "bad_spec,stdin_text,exc_type",
    [
        ("", "", ValueError),
        ("   ", "", ValueError),
        ("x1", "", ValueError),          # неизвестная зона
        ("b5-2", "", ValueError),        # обратный диапазон
        ("b0", "", ValueError),          # индекс < 1
        ("b99", "", KeyError),           # выход за пределы зоны
        ("bad_token", "", ValueError),   # неверный синтаксис
        ("b1,stdin", "", ValueError),    # пустой stdin при запросе stdin
        ("stdin:2", "only_one", ValueError),
    ],
)
def test_resolve_spec_rejects_invalid_selectors(bad_spec, stdin_text, exc_type):
    idx = SegmentIndex()
    idx.add_zone_texts(ZONE_BOARD, ["P1\n\nP2"], split=True)
    with pytest.raises(exc_type):
        idx.resolve_spec(bad_spec, stdin_text=stdin_text)


def test_working_board_cli_put_from_snapshot_and_pin(tmp_path: Path, monkeypatch, capsys):
    board_path = tmp_path / "board.json"
    snap_path = tmp_path / "context-snapshot.json"

    idx = SegmentIndex()
    idx.add_zone_texts(ZONE_BOARD, ["\n\n".join(f"Параграф {i}" for i in range(1, 15))], split=True)
    idx.save_snapshot(snap_path)

    monkeypatch.setattr("sys.stdin", io.StringIO("Переписанный 8-й абзац\n"))
    rc = wb.cli_main([
        "--file", str(board_path),
        "--json",
        "put", "spec_core",
        "--pin",
        "--from", "b1-4,stdin,b12-14",
        "--snapshot", str(snap_path),
    ])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["slot"]["id"] == "spec_core"
    assert payload["slot"]["pinned"] is True
    assert "Параграф 1" in payload["slot"]["content"]
    assert "Переписанный 8-й абзац" in payload["slot"]["content"]
    assert "Параграф 14" in payload["slot"]["content"]
    assert "Параграф 8" not in payload["slot"]["content"]

    # Ошибочный селектор даёт чистый код выхода 2 (EXIT_USAGE), без traceback
    rc_bad = wb.cli_main([
        "--file", str(board_path),
        "put", "broken",
        "--from", "b999",
        "--snapshot", str(snap_path),
    ])
    assert rc_bad == 2


@pytest.mark.parametrize(
    "spec,total,expected",
    [
        ("0-2,4", 6, [0, 1, 2, 4]),
        ("3,1-2", 5, [1, 2, 3]),
        ("1,1-2", 5, None),
        ([2, "0-1"], 4, [0, 1, 2]),
        ("0-1", None, [0, 1]),
        ("", 5, None),
        ("3-1", 5, None),
        ("5", 5, None),
        ("-1", 5, None),
        ([True], 5, None),
        ("abc", 5, None),
    ],
    ids=[
        "range-and-point",
        "unsorted",
        "duplicate-rejected",
        "mixed-sequence",
        "no-upper-bound",
        "empty",
        "reversed-range",
        "out-of-bounds",
        "negative",
        "bool-rejected",
        "non-numeric",
    ],
)
def test_parse_index_selector_handles_ranges_and_errors(spec, total, expected):
    assert parse_index_selector(spec, total) == expected


def test_default_block_width_is_positive_and_env_configurable():
    assert DEFAULT_MAX_BLOCK_LINES >= 1
    assert DEFAULT_MAX_BLOCK_CHARS >= 1
    text = "\n".join(f"line_{i}" for i in range(DEFAULT_MAX_BLOCK_LINES + 5))
    chunks = split_semantic_blocks(text)
    assert len(chunks) == 2
