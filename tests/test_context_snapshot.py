"""Параметризованные тесты dry-run инспекции кадра и SQLite Base+10 дельт (#86, ADR-MEM-004)."""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from cortex.core.working_board import WorkingBoard
from memory import (
    ContextInput,
    ContextSnapshotStore,
    apply_delta,
    build_snapshot_state,
    diff_states,
    inspect_context_frame,
)


def _sample_state(step: int, *, pin_zone: str = "top", prefix_hash: str = "h1") -> dict:
    return {
        "prefix_hash": prefix_hash,
        "board_meta": {"max_chars": 8000, "total_chars": 10 + step},
        "board_slots": [
            {"id": f"slot_{i}", "pin_zone": pin_zone if i == 0 else "", "pinned": (i == 0 and bool(pin_zone)), "ttl_turns": None, "content": f"val_{i}_{step}"}
            for i in range(max(1, step % 3 + 1))
        ],
        "thread_items": [
            {"id": f"m{j}", "role": "user" if j % 2 == 0 else "assistant", "compression_level": 0, "chars": 20, "preview": f"msg {j} s{step}"}
            for j in range(1, min(step + 2, 6))
        ],
        "ignored_ids": ["ign_1"] if step % 2 == 1 else [],
        "settings": {"context_keep_recent": 6 + (step % 2)},
        "totals": {"total_tokens": 100 + step * 10, "cache_prefix_pct": 75.0},
    }


def test_inspect_context_frame_is_pure_and_splits_sections_buckets_and_shield() -> None:
    board = WorkingBoard(max_chars=5_000)
    board.pin_top("spec", "стабильный контракт")
    board.put("old_blob", "старый вывод")
    board.pin_bottom("hot", "активный файл", ttl_turns=2)

    docs = [
        {"_id": "s3", "role": "summary", "is_summary": True, "compression_level": 3, "content": "давняя эпоха"},
        {"_id": "s1", "role": "summary", "is_summary": True, "compression_level": 1, "content": "вчерашний блок"},
        {"_id": "u1", "role": "user", "content": "сообщение 1"},
        {"_id": "a1", "role": "assistant", "content": "ответ 1"},
        {"_id": "u2", "role": "user", "content": "сообщение 2"},
        {"_id": "a2", "role": "assistant", "content": "ответ 2", "summary_channel": "thoughts"},
    ]
    inp = ContextInput(
        identity="SAM",
        rules=("Правило 1",),
        household="Володя дома",
        infra="CLI",
        board=board,
        tool_activity=("read_file(a.py) -> 20 lines",),
        summaries=("сводка",),
        chat_turns=[{"role": d["role"], "content": d["content"]} for d in docs[2:]],
        rag="факт из RAG",
        time_line="2026-12-18 10:30",
        message="текущий запрос",
        reasoning_instruction="think briefly",
    )

    frame = inspect_context_frame(
        inp,
        thread_docs=docs,
        ignored_docs=[{"_id": "ign1", "role": "assistant", "content": "бред", "ignore": "manual"}],
        archived_docs=[{"_id": "arch1", "_orig_id": "u0", "role": "user", "content": "архив", "archive_reason": "compress"}],
        bucket_specs=[
            {"level": 0, "max_msgs": 6, "max_tokens": 1200, "evict_pct": 60},
            {"level": 1, "max_msgs": 12, "max_tokens": 1980, "evict_pct": 60},
            {"level": 2, "max_msgs": 7, "max_tokens": 1505, "evict_pct": 60},
            {"level": 3, "max_msgs": 5, "max_tokens": 2500, "evict_pct": 60},
        ],
        keep_recent=2,
        window_limit_tokens=10_000,
    )

    # Dry-run не мутирует доску и не тикает TTL
    assert board.slots[2].ttl_turns == 2
    assert frame["kv_break_after"] == "4_thread"
    keys = [s["key"] for s in frame["sections"]]
    assert "5b_tool_activity" in keys and keys.index("4_thread") < keys.index("5_board_blobs")
    assert "think briefly" in next(s["content"] for s in frame["sections"] if s["key"] == "7_turn_context")

    # В B0 последние keep_recent=2 под щитом protected_tail
    b0 = next(b for b in frame["thread"]["buckets"] if b["level"] == 0)
    assert [it["id"] for it in b0["items"]] == ["u1", "a1", "u2", "a2"]
    assert [it["protected_tail"] for it in b0["items"]] == [False, False, True, True]

    assert frame["board"]["evict_next_id"] == "old_blob"
    assert [s["id"] for s in frame["board"]["pin_top"]] == ["spec"]
    assert [s["id"] for s in frame["board"]["pin_bottom"]] == ["hot"]
    assert frame["dropped"]["ignored"][0]["id"] == "ign1"
    assert frame["dropped"]["archived_recent"][0]["id"] == "arch1"

    snap = build_snapshot_state(frame, {"context_keep_recent": 2})
    assert snap["prefix_hash"] == frame["totals"]["prefix_hash"]
    assert len(snap["board_slots"]) == 3


def test_snapshot_store_base_plus_10_deltas_fold_and_restart_restore(tmp_path: Path) -> None:
    db_file = tmp_path / "sam.db"
    store = ContextSnapshotStore(db_file, max_deltas=10)

    # Шаг 0 -> база
    s0 = _sample_state(0)
    r0 = store.record_state("default", s0, actor="model", action="init")
    assert r0 is not None and r0["kind"] == "base"

    # Повтор того же состояния ничего не пишет
    assert store.record_state("default", s0, actor="model", action="noop") is None

    # Записываем 14 дельт подряд: в таблице остаётся ровно 10, а base_seq становится 4!
    last_state = s0
    for step in range(1, 15):
        actor = "human" if step % 3 == 0 else ("compressor" if step % 5 == 0 else "model")
        last_state = _sample_state(step, prefix_hash=f"h{step // 4}")
        res = store.record_state("default", last_state, actor=actor, action=f"step_{step}")
        assert res is not None and res["seq"] == step

    trail = store.list_trail("default")
    assert trail["has_base"] is True
    assert trail["base_seq"] == 4
    assert [s["seq"] for s in trail["steps"]] == list(range(14, 4, -1))

    # Симулируем полный рестарт процесса — новый инстанс на том же файле SQLite
    store.close()
    restarted = ContextSnapshotStore(db_file, max_deltas=10)
    restored = restarted.restore_context("default")
    assert restored == last_state

    # Проверяем diff по конкретному шагу
    step_diff = restarted.get_step_diff("default", 14)
    assert step_diff is not None and step_diff["delta"]["has_changes"] is True

    # Явная очистка стирает и базу, и шлейф
    restarted.clear_session("default", drop_all=True)
    assert restarted.restore_context("default") is None
    assert restarted.list_trail("default")["has_base"] is False
    restarted.close()

    with sqlite3.connect(db_file) as conn:
        cnt = conn.execute("SELECT COUNT(*) FROM context_deltas").fetchone()[0]
        assert cnt == 0


@pytest.mark.parametrize(
    "zone_from, zone_to, expect_prefix_changed",
    [
        ("bottom", "", False),
        ("top", "", True),
    ],
)
def test_diff_states_and_apply_delta_preserve_zone_move(zone_from: str, zone_to: str, expect_prefix_changed: bool) -> None:
    prev = _sample_state(1, pin_zone=zone_from, prefix_hash="abc1")
    curr = _sample_state(1, pin_zone=zone_to, prefix_hash="abc2" if expect_prefix_changed else "abc1")
    delta = diff_states(prev, curr)
    assert delta["prefix_changed"] is expect_prefix_changed
    assert delta["board"]["modified"][0]["from_zone"] == zone_from
    assert delta["board"]["modified"][0]["to_zone"] == zone_to
    assert apply_delta(prev, delta) == curr


def test_kv_baseline_priority_and_legacy_db_migration(tmp_path: Path) -> None:
    db_file = tmp_path / "legacy.db"
    # Имитируем старую таблицу context_snapshots без 6 новых prompt-колонок
    with sqlite3.connect(db_file) as conn:
        conn.execute(
            "CREATE TABLE context_snapshots (session_id TEXT PRIMARY KEY, base_seq INTEGER NOT NULL DEFAULT 0, "
            "base_json TEXT NOT NULL, updated_at TEXT NOT NULL)"
        )
        conn.execute(
            "CREATE TABLE context_deltas (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL, "
            "seq INTEGER NOT NULL, ts TEXT NOT NULL, actor TEXT NOT NULL, action TEXT NOT NULL, "
            "summary TEXT NOT NULL DEFAULT '', delta_json TEXT NOT NULL, UNIQUE (session_id, seq))"
        )
        conn.execute(
            "INSERT INTO context_snapshots (session_id, base_seq, base_json, updated_at) VALUES (?, 0, '{}', '2026-01-01T00:00:00Z')",
            ("legacy",),
        )

    store = ContextSnapshotStore(db_file)
    # Должна пережить миграцию без падения и иметь все колонки
    assert store.restore_context("legacy") == {}
    assert store.get_kv_baseline("s1", "abc") == (None, "", 0)

    store.record_state("s1", _sample_state(1), actor="human", action="edit", prompt_text="P1")
    store.record_state("s1", _sample_state(2), actor="human", action="edit", prompt_text="P2")
    # Без LLM-ходов сравниваемся с прошлым снимком (prev_prompt=P1 если curr_prompt==P2)
    base, src, seq = store.get_kv_baseline("s1", "P2")
    assert base == "P1" and src == "prev_snapshot" and seq == 0

    # После реального хода модели (actor="model") приоритет у last_llm_request
    store.record_state("s1", _sample_state(3), actor="model", action="turn", prompt_text="P_LLM")
    store.record_state("s1", _sample_state(4), actor="human", action="edit", prompt_text="P_EDIT")
    base2, src2, seq2 = store.get_kv_baseline("s1", "P_EDIT")
    assert base2 == "P_LLM" and src2 == "last_llm_request" and seq2 == 2
    step1 = store.get_step_diff("s1", 1)
    assert step1 is not None and step1["before_prompt"] == "P1" and step1["after_prompt"] == "P2"
    store.close()


@pytest.mark.parametrize(
    "p0, p1, pass_prompt_on_step1, exp_before, exp_after",
    [
        ("INIT", "NEXT", True, "INIT", "NEXT"),
        ("INIT", None, False, "INIT", "INIT"),
    ],
)
def test_step_diff_records_before_and_after_prompts(
    tmp_path: Path,
    p0: str,
    p1: str | None,
    pass_prompt_on_step1: bool,
    exp_before: str,
    exp_after: str,
) -> None:
    store = ContextSnapshotStore(tmp_path / "cmp.db")
    store.record_state("s", _sample_state(0), actor="model", action="init", prompt_text=p0)
    store.record_state(
        "s",
        _sample_state(1),
        actor="human",
        action="edit",
        prompt_text=p1 if pass_prompt_on_step1 else None,
    )
    step = store.get_step_diff("s", 1)
    store.close()
    assert step is not None
    assert step["before_prompt"] == exp_before
    assert step["after_prompt"] == exp_after


@pytest.mark.parametrize(
    "case_name, has_frozen, same_content, kv_hit, force, exp_state, exp_stale, exp_persist",
    [
        ("first_turn", False, True, None, False, "fresh", False, True),
        ("unchanged_synced", True, True, 92.0, False, "frozen_synced", False, False),
        ("changed_high_kv_keeps_frozen", True, False, 88.0, False, "frozen_pending_update", True, False),
        ("changed_low_kv_refreshes", True, False, 45.0, False, "fresh", False, True),
        ("changed_exact_threshold_refreshes", True, False, 50.0, False, "fresh", False, True),
        ("force_refresh", True, False, 95.0, True, "fresh", False, True),
    ],
)
def test_resolve_static_prefix_freeze_and_refresh_window(
    tmp_path: Path,
    case_name: str,
    has_frozen: bool,
    same_content: bool,
    kv_hit: float | None,
    force: bool,
    exp_state: str,
    exp_stale: bool,
    exp_persist: bool,
) -> None:
    from memory import compute_static_prefix_hash, resolve_static_prefix

    frozen_in = {"identity": "SAM v1", "rules": ["r1"], "household": "home", "infra": "skills", "tools": []}
    live_in = dict(frozen_in) if same_content else {**frozen_in, "identity": "SAM v2"}
    if has_frozen:
        frozen_in["hash"] = compute_static_prefix_hash(frozen_in)
    active, status, persist = resolve_static_prefix(
        live_in,
        frozen_in if has_frozen else None,
        kv_hit_pct=kv_hit,
        refresh_threshold_pct=50,
        force_refresh=force,
    )
    assert status["state"] == exp_state
    assert status["stale"] is exp_stale
    assert persist is exp_persist
    if exp_state == "frozen_pending_update":
        assert active["identity"] == "SAM v1"
    else:
        assert active["identity"] == live_in["identity"]

    store = ContextSnapshotStore(tmp_path / "prefix.db")
    if persist:
        store.set_frozen_prefix("demo", active)
        got = store.get_frozen_prefix("demo")
        assert got is not None and got["hash"] == active["hash"]
        assert store.clear_frozen_prefix("demo") is True
        assert store.get_frozen_prefix("demo") is None
    store.close()


def test_snapshot_store_hidden_items_across_fold_and_lookup(tmp_path: Path) -> None:
    db_file = tmp_path / "hidden.db"
    store = ContextSnapshotStore(db_file, max_deltas=10)

    assert store.get_snapshot_hidden("missing") == {
        "session_id": "missing",
        "seq": 0,
        "items": [],
        "has_base": False,
    }
    assert store.get_snapshot_hidden("missing", seq=0) is None

    def _hidden_for(step: int) -> list[dict]:
        return [
            {
                "id": f"h{i}",
                "role": "user",
                "compression_level": 0,
                "chars": 10 + i,
                "preview": f"hidden {i}",
                "status": "ignored",
                "reason": "manual_inspector",
                "can_restore": True,
            }
            for i in range(step % 4)
        ]

    for step in range(13):
        st = {**_sample_state(step), "hidden_items": _hidden_for(step)}
        store.record_state("s_hid", st, actor="human" if step else "system", action=f"step_{step}")

    trail = store.list_trail("s_hid")
    assert trail["base_seq"] == 2
    assert [s["seq"] for s in trail["steps"]] == list(range(12, 2, -1))
    assert {s["seq"]: s["hidden_count"] for s in trail["steps"]} == {seq: seq % 4 for seq in range(3, 13)}

    store.close()
    reopened = ContextSnapshotStore(db_file, max_deltas=10)

    latest = reopened.get_snapshot_hidden("s_hid")
    assert latest is not None and latest["seq"] == 12 and latest["has_base"] is True
    assert latest["items"] == _hidden_for(12)

    at_base = reopened.get_snapshot_hidden("s_hid", seq=2)
    assert at_base is not None and at_base["seq"] == 2 and at_base["items"] == _hidden_for(2)

    at_mid = reopened.get_snapshot_hidden("s_hid", seq=7)
    assert at_mid is not None and at_mid["seq"] == 7 and at_mid["items"] == _hidden_for(7)

    assert reopened.get_snapshot_hidden("s_hid", seq=1) is None
    assert reopened.get_snapshot_hidden("s_hid", seq=999) is None
    reopened.close()


def test_legacy_snapshot_and_delta_without_hidden_items_key_backward_compat(tmp_path: Path) -> None:
    import json

    prev_legacy = _sample_state(1)
    curr_legacy = _sample_state(2)
    assert "hidden_items" not in prev_legacy and "hidden_items" not in curr_legacy

    delta = diff_states(prev_legacy, curr_legacy)
    assert delta["hidden_items"] is None
    applied = apply_delta(prev_legacy, delta)
    assert applied == curr_legacy
    assert "hidden_items" not in applied

    # Симулируем старую запись в SQLite, где ни в base_json, ни в delta_json нет ключа hidden_items
    legacy_delta_without_key = {k: v for k, v in delta.items() if k != "hidden_items"}
    db_file = tmp_path / "legacy_hidden.db"
    store = ContextSnapshotStore(db_file)
    store.close()
    with sqlite3.connect(db_file) as conn:
        conn.execute(
            "INSERT INTO context_snapshots (session_id, base_seq, base_json, updated_at) VALUES (?, 0, ?, '2026-01-01T00:00:00Z')",
            ("old", json.dumps(prev_legacy)),
        )
        conn.execute(
            "INSERT INTO context_deltas (session_id, seq, ts, actor, action, summary, delta_json) "
            "VALUES (?, 1, '2026-01-01T00:01:00Z', 'model', 'turn', 'legacy', ?)",
            ("old", json.dumps(legacy_delta_without_key)),
        )

    reopened = ContextSnapshotStore(db_file)
    trail = reopened.list_trail("old")
    assert trail["has_base"] is True and len(trail["steps"]) == 1
    assert trail["steps"][0]["hidden_count"] == 0

    for q_seq in (None, 0, 1):
        hid = reopened.get_snapshot_hidden("old", seq=q_seq)
        assert hid is not None and hid["has_base"] is True and hid["items"] == []

    # Новая запись с hidden_items поверх старой базы работает без сбоев
    next_state = {**_sample_state(3), "hidden_items": [{"id": "m1", "status": "ignored"}]}
    reopened.record_state("old", next_state, actor="human", action="thread.ignore")
    assert reopened.list_trail("old")["steps"][0]["hidden_count"] == 1
    latest = reopened.get_snapshot_hidden("old")
    assert latest is not None and latest["seq"] == 2 and latest["items"] == [{"id": "m1", "status": "ignored"}]
    reopened.close()


# TODO(kv-provider-usage-telemetry): cover provider_usage persistence across base+delta compaction.
# TODO(context-semantic-chunks-group-ops): cover chunk-level ignore_blocks diffing in ContextSnapshotStore.
