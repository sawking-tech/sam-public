"""Тесты REST/WS API и UI Инспектора контекста (#86, ADR-MEM-004)."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from cortex.core.working_board import PIN_BOTTOM, PIN_NONE, PIN_TOP, WorkingBoard
from gateway import apps, builtin_apps, compression, context_api, event_bus as ev_mod, main as gw_main, self_config
from gateway.repos.sqlite.archive_repo import SqliteArchiveRepo
from gateway.repos.sqlite.session_repo import SqliteSessionRepo
from gateway.sqlite_store import SqliteStore
from memory import ContextInput, ContextSnapshotStore


def _build_isolated_inspector(tmp_path: Path) -> tuple[FastAPI, context_api.ContextApiDeps, SqliteSessionRepo, SqliteArchiveRepo]:
    store = SqliteStore(tmp_path / "sam.db")
    srepo = SqliteSessionRepo(store)
    arepo = SqliteArchiveRepo(store)

    boards_dir = tmp_path / "boards"
    boards_dir.mkdir(parents=True, exist_ok=True)
    snap_store = ContextSnapshotStore(tmp_path / "snapshots.db")
    cfg = self_config.SelfConfig(None)
    bus = ev_mod.EventBus()

    def get_board(sid: str) -> WorkingBoard | None:
        path = context_api.board_path_for(boards_dir, sid)
        if not path.is_file():
            return None
        return WorkingBoard.load(path)

    def save_board(sid: str, board: WorkingBoard) -> bool:
        return bool(board.save(context_api.board_path_for(boards_dir, sid)))

    def build_input(sid: str, board: WorkingBoard | None, thread_docs: list[dict[str, Any]]) -> ContextInput:
        summaries = tuple(
            f"[Сводка B{int(d.get('compression_level') or 1)}] {d.get('content', '')}"
            for d in thread_docs
            if d.get("is_summary") or d.get("role") == "summary"
        )
        turns = [
            {"role": d.get("role", "user"), "content": d.get("content", "")}
            for d in thread_docs
            if not d.get("is_summary") and d.get("role") != "summary"
        ]
        return ContextInput(
            identity="Я SAM",
            rules=("Не врать",),
            household="Дом: тест",
            infra="CLI",
            board=board,
            summaries=summaries,
            chat_turns=turns,
            rag="",
            time_line="2026-12-18 10:45",
            message="",
        )

    async def trigger_compress(sid: str, force: bool = False) -> str:
        srepo.insert_raw({
            "session_id": sid,
            "role": "summary",
            "content": f"compressed(force={force})",
            "is_summary": True,
            "compression_level": 1,
            "timestamp": datetime.now(timezone.utc),
        })
        return "сжато в B1"

    deps = context_api.ContextApiDeps(
        get_session_repo=lambda: srepo,
        get_archive_repo=lambda: arepo,
        get_board=get_board,
        save_board=save_board,
        boards_dir=boards_dir,
        snapshot_store=snap_store,
        self_config=cfg,
        event_bus=bus,
        build_context_input=build_input,
        trigger_compress=trigger_compress,
        live_buckets=compression.live_bucket_matrix,
    )
    app = FastAPI()
    app.include_router(context_api.make_router(deps))
    return app, deps, srepo, arepo


def test_context_builtin_app_and_gateway_static_routes() -> None:
    assert apps.CONTEXT_SLUG in apps.RESERVED_SLUGS
    assert apps.CONTEXT_SLUG in builtin_apps.PERMANENT
    shipped = {b.slug: b for b in builtin_apps.defaults()}
    assert apps.CONTEXT_SLUG in shipped
    assert shipped[apps.CONTEXT_SLUG].url.endswith("/context")
    assert shipped[apps.CONTEXT_SLUG].removable is False

    client = TestClient(gw_main.app)
    r_html = client.get("/context")
    assert r_html.status_code == 200
    assert "SAM / Контекст" in r_html.text
    assert "/static/context/app.js" in r_html.text

    r_css = client.get("/static/context/styles.css")
    assert r_css.status_code == 200
    assert ".ctx-kv-ruler" in r_css.text

    r_js = client.get("/static/context/app.js")
    assert r_js.status_code == 200
    assert "/sam/context/frame" in r_js.text

    r_cm6 = client.get("/static/vendor/cm6.bundle.js")
    assert r_cm6.status_code == 200
    assert "javascript" in r_cm6.headers.get("content-type", "")
    assert "MergeView" in r_cm6.text and "EditorView" in r_cm6.text


def test_context_frame_dry_run_and_board_lifecycle_with_pin_markers(tmp_path: Path) -> None:
    app, deps, srepo, _ = _build_isolated_inspector(tmp_path)
    srepo.insert_raw({"session_id": "demo", "role": "user", "content": "привет", "timestamp": datetime(2026, 12, 18, 10, 0, tzinfo=timezone.utc)})
    srepo.insert_raw({"session_id": "demo", "role": "assistant", "content": "на связи", "timestamp": datetime(2026, 12, 18, 10, 1, tzinfo=timezone.utc)})

    client = TestClient(app)

    r_sess = client.get("/sam/context/sessions")
    assert r_sess.status_code == 200
    assert any(s["id"] == "demo" for s in r_sess.json()["sessions"])

    # Добавляем старый blob, чтобы проверить порядок unpin -> head of blobs
    assert client.post("/sam/context/board/put", json={"session_id": "demo", "slot_id": "old_blob", "content": "old"}).status_code == 200
    assert client.post(
        "/sam/context/board/put",
        json={"session_id": "demo", "slot_id": "plan", "content": "draft v1", "zone": PIN_TOP},
    ).status_code == 200

    # Правим PIN_TOP слот -> revision=2, updated_by='human', предупреждение KV-кэша
    r_edit = client.post(
        "/sam/context/board/put",
        json={"session_id": "demo", "slot_id": "plan", "content": "draft v2", "zone": PIN_TOP},
    )
    assert r_edit.status_code == 200
    d_edit = r_edit.json()
    assert d_edit["kv_cache_warning"] is True
    sec_pin_top = next(s for s in d_edit["frame"]["sections"] if s["key"] == "2_pinned")
    assert "Z v2 edited:human]" in sec_pin_top["content"]
    assert d_edit["frame"]["board"]["pin_top"][0]["revision"] == 2
    assert d_edit["frame"]["board"]["pin_top"][0]["updated_by"] == "human"

    # Добавляем PIN_BOTTOM с ttl_turns=2 и проверяем, что dry-run /frame НЕ тикает TTL
    r_bot = client.post(
        "/sam/context/board/put",
        json={"session_id": "demo", "slot_id": "hot_err", "content": "traceback", "zone": PIN_BOTTOM, "ttl_turns": 2},
    )
    assert r_bot.status_code == 200
    f1 = client.get("/sam/context/frame?session=demo").json()
    f2 = client.get("/sam/context/frame?session=demo").json()
    assert f1["frame"]["board"]["pin_bottom"][0]["ttl_turns"] == 2
    assert f2["frame"]["board"]["pin_bottom"][0]["ttl_turns"] == 2
    assert [s["key"] for s in f2["frame"]["sections"]] == [
        "1a_identity", "1b_rules", "1c_household", "1d_infra", "1e_tools",
        "2_pinned", "3_summaries", "4_thread",
        "5_board_blobs", "5b_tool_activity", "6_associations", "6b_pinned_bottom", "7_turn_context",
    ]
    assert f2["frame"]["kv_break_after"] == "4_thread"

    # unpin переносит слот в голову blobs (перед old_blob!)
    r_unpin = client.post("/sam/context/board/unpin", json={"session_id": "demo", "slot_id": "hot_err"})
    assert r_unpin.status_code == 200
    board_after = r_unpin.json()["frame"]["board"]
    assert [s["id"] for s in board_after["blobs"]] == ["hot_err", "old_blob"]
    assert board_after["evict_next_id"] == "hot_err"

    # Шлейф / diff хранит дельты и отдаёт деталь шага
    trail = r_unpin.json()["trail"]
    assert trail["has_base"] is True and len(trail["steps"]) >= 3
    last_seq = trail["steps"][0]["seq"]
    r_diff = client.get(f"/sam/context/diff?session=demo&seq={last_seq}")
    assert r_diff.status_code == 200
    assert r_diff.json()["delta"]["has_changes"] is True

    # Восстановление доски после удаления файла с диска
    context_api.board_path_for(deps.boards_dir, "demo").unlink()
    restored = context_api.restore_all_boards_from_snapshots(deps)
    assert "demo" in restored


@pytest.mark.parametrize("bad_action", ["reorder", "move"])
def test_context_thread_forbids_reorder(tmp_path: Path, bad_action: str) -> None:
    app, _, _, _ = _build_isolated_inspector(tmp_path)
    client = TestClient(app)
    r = client.post(f"/sam/context/thread/{bad_action}", json={"session_id": "demo"})
    assert r.status_code == 400


def test_context_thread_actions_clear_modes_settings_and_ws(tmp_path: Path) -> None:
    app, _, srepo, arepo = _build_isolated_inspector(tmp_path)
    id1 = srepo.insert_raw({"session_id": "demo", "role": "user", "content": "msg one", "timestamp": datetime(2026, 12, 18, 10, 0, tzinfo=timezone.utc)})
    id_sum = srepo.insert_raw({"session_id": "demo", "role": "summary", "content": "old summary", "is_summary": True, "compression_level": 1, "timestamp": datetime(2026, 12, 18, 10, 1, tzinfo=timezone.utc)})
    id2 = srepo.insert_raw({"session_id": "demo", "role": "assistant", "content": "reply two", "timestamp": datetime(2026, 12, 18, 10, 2, tzinfo=timezone.utc)})

    client = TestClient(app)

    # ignore -> видно в dropped.ignored и ghost_blocks (baseline зафиксирован) -> unignore возвращает назад
    r_ign = client.post("/sam/context/thread/ignore", json={"session_id": "demo", "ids": [id1], "reason": "noise"})
    assert r_ign.status_code == 200
    assert any(d["id"] == id1 for d in r_ign.json()["frame"]["dropped"]["ignored"])
    ghosts_ign = r_ign.json()["frame"]["ghost_blocks"]
    assert any(g["id"] == id1 and g["status"] == "ignored" and g["can_restore"] is True for g in ghosts_ign)

    r_unign = client.post("/sam/context/thread/unignore", json={"session_id": "demo", "ids": [id1]})
    assert r_unign.status_code == 200
    assert not any(d["id"] == id1 for d in r_unign.json()["frame"]["dropped"]["ignored"])
    assert not any(g["id"] == id1 for g in r_unign.json()["frame"]["ghost_blocks"])

    r_del = client.post("/sam/context/thread/delete_ids", json={"session_id": "demo", "ids": [id1]})
    assert r_del.status_code == 200
    ghosts_del = r_del.json()["frame"]["ghost_blocks"]
    assert any(g["id"] == id1 and g["status"] == "deleted" and g["can_restore"] is False for g in ghosts_del)

    # Правка сводки и перенос реплики в доску
    r_esum = client.post("/sam/context/thread/edit_summary", json={"session_id": "demo", "doc_id": id_sum, "content": "clean summary"})
    assert r_esum.status_code == 200
    assert "clean summary" in next(s for s in r_esum.json()["frame"]["sections"] if s["key"] == "3_summaries")["content"]

    r_ext = client.post(
        "/sam/context/thread/extract_to_board",
        json={"session_id": "demo", "doc_id": id2, "slot_id": "extracted", "pin_zone": PIN_TOP, "ignore_source": True},
    )
    assert r_ext.status_code == 200
    assert any(s["id"] == "extracted" for s in r_ext.json()["frame"]["board"]["pin_top"])
    assert any(d["id"] == id2 for d in r_ext.json()["frame"]["dropped"]["ignored"])

    # Compress и настройки
    assert client.post("/sam/context/thread/compress", json={"session_id": "demo", "force": False}).status_code == 200
    r_set = client.post("/sam/context/settings", json={"session_id": "demo", "values": {"context_keep_recent": 8, "context_b0_pct": 25}})
    assert r_set.status_code == 200
    assert r_set.json()["settings"]["context_keep_recent"] == 8
    assert client.post("/sam/context/settings", json={"session_id": "demo", "values": {"unknown_key": 1}}).status_code == 400

    # Живой WebSocket /ws/context
    with client.websocket_connect("/ws/context?session=demo") as ws:
        init_msg = ws.receive_json()
        assert init_msg["type"] == "context_frame" and init_msg["session_id"] == "demo"
        ws.send_json({"type": "subscribe", "session": "other"})
        sub_msg = ws.receive_json()
        assert sub_msg["type"] == "context_frame" and sub_msg["session_id"] == "other"

    # Режимы /clear: blobs, soft, all
    client.post("/sam/context/board/put", json={"session_id": "demo", "slot_id": "tmp_blob", "content": "x", "zone": PIN_NONE})
    client.post("/sam/context/board/put", json={"session_id": "demo", "slot_id": "tmp_bot", "content": "y", "zone": PIN_BOTTOM, "ttl_turns": 2})
    r_c_blobs = client.post("/sam/context/clear", json={"session_id": "demo", "mode": "blobs"})
    assert r_c_blobs.status_code == 200 and r_c_blobs.json()["frame"]["board"]["blobs"] == []
    r_c_soft = client.post("/sam/context/clear", json={"session_id": "demo", "mode": "soft"})
    assert r_c_soft.status_code == 200
    assert [s["id"] for s in r_c_soft.json()["frame"]["board"]["pin_top"]] == ["extracted"]
    assert r_c_soft.json()["frame"]["board"]["pin_bottom"] == []
    assert r_c_soft.json()["frame"]["thread"]["total_items"] == 0
    assert len(arepo.search("", "demo", 20)) >= 1

    r_c_all = client.post("/sam/context/clear", json={"session_id": "demo", "mode": "all"})
    assert r_c_all.status_code == 200
    assert r_c_all.json()["frame"]["board"]["all_slots"] == []
    assert r_c_all.json()["trail"]["has_base"] is False


def test_context_api_dynamic_kv_break_and_scoped_text_slice(tmp_path: Path) -> None:
    app, deps, _, _ = _build_isolated_inspector(tmp_path)
    client = TestClient(app)

    # Первый снимок (PIN_TOP) -> фикс реального LLM-хода
    r1 = client.post(
        "/sam/context/board/put",
        json={"session_id": "kv", "slot_id": "plan", "content": "line 1\nline 2 keep", "zone": PIN_TOP},
    )
    assert r1.status_code == 200
    deps.snapshot_store.record_state(
        "kv",
        context_api.build_snapshot_state(r1.json()["frame"], r1.json()["settings"]),
        actor="model",
        action="turn",
        prompt_text=context_api.build_canonical_prompt(r1.json()["frame"]["sections"])[0],
    )

    # Добавляем PIN_BOTTOM -> toc() в 5_board_blobs меняется (кэшируемые [1..4] целы!)
    r2 = client.post(
        "/sam/context/board/put",
        json={"session_id": "kv", "slot_id": "hot", "content": "hot trace", "zone": PIN_BOTTOM, "ttl_turns": 2},
    )
    assert r2.status_code == 200
    kv2 = r2.json()["frame"]["kv_diff"]
    assert kv2["mode"] == "break"
    assert kv2["break_section"] == "5_board_blobs"
    assert ("<working_board>" in kv2["curr_line_preview"] or "L1 WorkingBoard" in kv2["curr_line_preview"])

    # Редактируем PIN_TOP -> KV-BREAK прыгает наверх прямо в 2_pinned на строку заголовка/тела!
    r3 = client.post(
        "/sam/context/board/put",
        json={"session_id": "kv", "slot_id": "plan", "content": "line 1\nline 2 CHANGED", "zone": PIN_TOP},
    )
    assert r3.status_code == 200
    kv3 = r3.json()["frame"]["kv_diff"]
    assert kv3["mode"] == "break"
    assert kv3["break_section"] == "2_pinned"
    assert kv3["hit_pct"] < kv2["hit_pct"]

    # /sam/context/text: без фильтра -> 400 + компактный TOC; с фильтром -> 200
    r_bad = client.get("/sam/context/text?session=kv")
    assert r_bad.status_code == 400
    assert "ERROR:" in r_bad.text and "SECTIONS:" in r_bad.text

    r_toc = client.get("/sam/context/text?session=kv&toc=1")
    assert r_toc.status_code == 200
    assert "SAM CONTEXT TOC" in r_toc.text and "plan" in r_toc.text

    r_sec = client.get("/sam/context/text?session=kv&section=2_pinned")
    assert r_sec.status_code == 200
    assert "line 2 CHANGED" in r_sec.text

    r_blk = client.get("/sam/context/text?session=kv&block=hot")
    assert r_blk.status_code == 200
    assert "=== slot:hot [bottom] ===" in r_blk.text and "hot trace" in r_blk.text


@pytest.mark.parametrize(
    "query, expected_status, expected_mode",
    [
        ("?session=cmp", 200, "live"),
        ("?session=cmp&seq=1", 200, "step"),
        ("?session=cmp&seq=999", 404, None),
    ],
)
def test_context_compare_endpoint(
    tmp_path: Path, query: str, expected_status: int, expected_mode: str | None
) -> None:
    app, _, _, _ = _build_isolated_inspector(tmp_path)
    client = TestClient(app)

    assert client.post(
        "/sam/context/board/put",
        json={"session_id": "cmp", "slot_id": "plan", "content": "alpha line", "zone": PIN_TOP},
    ).status_code == 200
    assert client.post(
        "/sam/context/board/put",
        json={"session_id": "cmp", "slot_id": "plan", "content": "beta line", "zone": PIN_TOP},
    ).status_code == 200

    res = client.get(f"/sam/context/compare{query}")
    assert res.status_code == expected_status
    if expected_status == 200:
        data = res.json()
        assert data["mode"] == expected_mode
        assert data["has_changes"] is True
        assert "alpha line" in data["before_text"]
        assert "beta line" in data["after_text"]


def test_context_prefix_refresh_endpoint_and_clear_resets_frozen_prefix(tmp_path: Path) -> None:
    from memory import ContextInput, resolve_static_prefix

    app, deps, _, _ = _build_isolated_inspector(tmp_path)
    live_prefix = {"identity": "SAM v2", "rules": ["r1"], "household": "home", "infra": "skills", "tools": []}
    frozen_v1 = {"identity": "SAM v1", "rules": ["r1"], "household": "home", "infra": "skills", "tools": [], "hash": "old123"}
    deps.snapshot_store.set_frozen_prefix("pfx", frozen_v1)

    deps.get_prefix_status = lambda sid: resolve_static_prefix(
        live_prefix, deps.snapshot_store.get_frozen_prefix(sid), kv_hit_pct=85.0, refresh_threshold_pct=50
    )[1]
    client = TestClient(app)

    f_before = client.get("/sam/context/frame?session=pfx").json()
    assert f_before["frame"]["prefix_freeze"]["stale"] is True

    r_ref = client.post("/sam/context/prefix/refresh", json={"session_id": "pfx"})
    assert r_ref.status_code == 200
    assert deps.snapshot_store.get_frozen_prefix("pfx") is None
    assert r_ref.json()["frame"]["prefix_freeze"]["stale"] is False

    deps.snapshot_store.set_frozen_prefix("pfx", frozen_v1)
    assert client.post("/sam/context/clear", json={"session_id": "pfx", "mode": "thread"}).status_code == 200
    assert deps.snapshot_store.get_frozen_prefix("pfx") is None


@pytest.mark.parametrize("session_id", ["voice", "default"])
def test_agent_live_static_prefix_matches_runner_and_inspector(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, session_id: str,
) -> None:
    from gateway import agent as agent_mod, runner as runner_mod
    from memory import ContextSnapshotStore, compute_static_prefix_hash

    iso_store = ContextSnapshotStore(tmp_path / f"{session_id}.db")
    monkeypatch.setattr(agent_mod, "context_snapshot_store", iso_store)

    live = agent_mod._live_static_prefix_for_session(session_id)
    assert live["identity"]
    assert live["rules"]
    assert live["infra"]
    assert live["tools"]

    status = agent_mod._get_prefix_status_for_inspector(session_id)
    assert status["state"] == "fresh"
    assert status["stale"] is False
    assert status["live_hash"] == status["frozen_hash"]

    deps = agent_mod._get_runner_deps(session_id)
    parts = runner_mod.prompt_parts(deps, session_id, "hi", [], "", {}, own_work=True)
    runner_prefix = {
        "identity": parts.system_prompt,
        "rules": list(parts.rules),
        "household": parts.household,
        "infra": parts.infra,
        "tools": list(parts.tools),
    }
    assert compute_static_prefix_hash(live) == compute_static_prefix_hash(runner_prefix)


def test_context_frame_empty_board_self_closing_xml_zones(tmp_path: Path) -> None:
    app, _, _, _ = _build_isolated_inspector(tmp_path)
    client = TestClient(app)

    res = client.get("/sam/context/frame?session=empty_board")
    assert res.status_code == 200
    sections = {s["key"]: s["content"] for s in res.json()["frame"]["sections"]}
    assert sections["2_pinned"] == "<pinned_top />"
    assert sections["5_board_blobs"] == "<working_board />"
    assert sections["6b_pinned_bottom"] == "<pinned_bottom />"


def test_context_hidden_snapshot_scoped_pagination_and_seq_lookup(tmp_path: Path) -> None:
    app, _, srepo, _ = _build_isolated_inspector(tmp_path)
    old_wf_id = srepo.insert_raw({
        "session_id": "hid",
        "role": "assistant",
        "content": "legacy workflow noise",
        "ignore": "workflow",
        "timestamp": datetime(2026, 12, 18, 9, 0, tzinfo=timezone.utc),
    })
    m1 = srepo.insert_raw({"session_id": "hid", "role": "user", "content": "msg 1", "timestamp": datetime(2026, 12, 18, 10, 0, tzinfo=timezone.utc)})
    m2 = srepo.insert_raw({"session_id": "hid", "role": "assistant", "content": "msg 2", "timestamp": datetime(2026, 12, 18, 10, 1, tzinfo=timezone.utc)})
    m3 = srepo.insert_raw({"session_id": "hid", "role": "user", "content": "msg 3", "timestamp": datetime(2026, 12, 18, 10, 2, tzinfo=timezone.utc)})
    srepo.insert_raw({"session_id": "hid", "role": "assistant", "content": "msg 4", "timestamp": datetime(2026, 12, 18, 10, 3, tzinfo=timezone.utc)})

    client = TestClient(app)

    # До ручного скрытия старая workflow-запись не протекает в dropped.ignored / ghost_blocks
    f0 = client.get("/sam/context/frame?session=hid").json()["frame"]
    assert f0["dropped"]["ignored"] == []
    assert f0["ghost_blocks"] == []
    assert f0["dropped"]["snapshot_hidden"] == []

    # Шаг 1: скрываем m1 и m2 (создаётся baseline seq=0 и дельта seq=1 с 2 скрытыми)
    r1 = client.post("/sam/context/thread/ignore", json={"session_id": "hid", "ids": [m1, m2], "reason": "noise"})
    assert r1.status_code == 200
    f1 = r1.json()["frame"]
    ignored_ids_1 = {d["id"] for d in f1["dropped"]["ignored"]}
    ghost_ids_1 = {g["id"] for g in f1["ghost_blocks"]}
    assert old_wf_id not in ignored_ids_1 and old_wf_id not in ghost_ids_1
    assert ignored_ids_1 == {m1, m2}
    assert ghost_ids_1 == {m1, m2}
    assert [g["id"] for g in f1["dropped"]["snapshot_hidden"]] == [g["id"] for g in f1["ghost_blocks"]]
    assert f1["dropped"]["snapshot_seq"] == 0

    # Шаг 2: скрываем m3 -> теперь 3 скрытых блока, проверяем пагинацию и выбор seq
    r2 = client.post("/sam/context/thread/ignore", json={"session_id": "hid", "ids": [m3], "reason": "noise2"})
    assert r2.status_code == 200

    p1 = client.get("/sam/context/hidden?session=hid&page=1&page_size=2")
    assert p1.status_code == 200
    d1 = p1.json()
    assert d1["ok"] is True and d1["total"] == 3 and d1["page"] == 1 and d1["total_pages"] == 2
    assert len(d1["items"]) == 2
    assert all(it["id"] != old_wf_id for it in d1["items"])
    assert d1["snapshots"][0]["seq"] is None and d1["snapshots"][0]["count"] == 3
    snap_counts = {s["seq"]: s["count"] for s in d1["snapshots"] if s["seq"] is not None}
    assert snap_counts[1] == 2 and snap_counts[2] == 3

    p2 = client.get("/sam/context/hidden?session=hid&page=2&page_size=2")
    assert p2.status_code == 200
    d2 = p2.json()
    assert d2["page"] == 2 and len(d2["items"]) == 1
    assert {it["id"] for it in d1["items"] + d2["items"]} == {m1, m2, m3}

    hist = client.get("/sam/context/hidden?session=hid&seq=1")
    assert hist.status_code == 200
    dh = hist.json()
    assert dh["seq"] == 1 and dh["total"] == 2
    assert {it["id"] for it in dh["items"]} == {m1, m2}

    missing = client.get("/sam/context/hidden?session=hid&seq=999")
    assert missing.status_code == 404


def test_context_frame_preserves_all_b1_b2_b3_summaries_with_15_b0_raw(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import timedelta
    from gateway import agent as agent_mod

    app, _, srepo, _ = _build_isolated_inspector(tmp_path)
    t0 = datetime(2026, 12, 18, 7, 0, tzinfo=timezone.utc)
    step = 0

    def _put(role: str, content: str, *, level: int = 0, channel: str = "") -> None:
        nonlocal step
        step += 1
        doc: dict[str, Any] = {
            "session_id": "full_buckets",
            "role": role,
            "content": content,
            "timestamp": t0 + timedelta(minutes=step),
        }
        if level > 0:
            doc["is_summary"] = True
            doc["compression_level"] = level
            if channel:
                doc[compression.SUMMARY_CHANNEL] = channel
        srepo.insert_raw(doc)

    for i in range(5):
        _put("summary", f"B3 #{i}", level=3, channel="thoughts" if i == 4 else "talk")
    for i in range(3):
        _put("summary", f"B2 #{i}", level=2, channel="thoughts" if i == 2 else "talk")
    for i in range(12):
        _put("summary", f"B1 #{i}", level=1, channel="thoughts" if i % 4 == 0 else "talk")
    for i in range(15):
        _put("user" if i % 2 == 0 else "assistant", f"raw #{i}")

    monkeypatch.setattr(agent_mod, "session_repo", srepo)
    agent_hist = agent_mod.get_session_history("full_buckets", limit=30)

    client = TestClient(app)
    res = client.get("/sam/context/frame?session=full_buckets")
    assert res.status_code == 200
    frame = res.json()["frame"]
    counts = {b["level"]: b["msgs"] for b in frame["thread"]["buckets"]}
    assert counts == {3: 5, 2: 3, 1: 12, 0: 15}
    assert frame["thread"]["total_items"] == len(agent_hist) == 35


@pytest.mark.parametrize("source", ["live_repo", "restored_snapshot"])
def test_build_dry_run_frame_orders_interleaved_buckets_strictly_b3_to_b0(
    tmp_path: Path, source: str,
) -> None:
    app, deps, srepo, _ = _build_isolated_inspector(tmp_path)
    # Имитируем реальный порядок с инлайн-сводками в chat_turns (как в runner.prompt_parts)
    deps.build_context_input = lambda sid, board, thread_docs: ContextInput(
        identity="Я SAM",
        board=board,
        chat_turns=[{"role": d.get("role", "user"), "content": d.get("content", "")} for d in thread_docs],
        message="",
    )

    interleaved = [
        {"_id": "b3-0", "role": "summary", "is_summary": True, "compression_level": 3, "summary_channel": "", "content": "B3 02:00", "timestamp": datetime(2026, 12, 18, 2, 0, tzinfo=timezone.utc)},
        {"_id": "b2-1", "role": "summary", "is_summary": True, "compression_level": 2, "summary_channel": "", "content": "B2 03:05", "timestamp": datetime(2026, 12, 18, 3, 5, tzinfo=timezone.utc)},
        {"_id": "b2-2", "role": "summary", "is_summary": True, "compression_level": 2, "summary_channel": "", "content": "B2 03:42", "timestamp": datetime(2026, 12, 18, 3, 42, tzinfo=timezone.utc)},
        {"_id": "b1-th", "role": "summary", "is_summary": True, "compression_level": 1, "summary_channel": "thoughts", "content": "B1 thoughts 05:10", "timestamp": datetime(2026, 12, 18, 5, 10, tzinfo=timezone.utc)},
        {"_id": "b2-3", "role": "summary", "is_summary": True, "compression_level": 2, "summary_channel": "", "content": "B2 07:43", "timestamp": datetime(2026, 12, 18, 7, 43, tzinfo=timezone.utc)},
        {"_id": "b1-t", "role": "summary", "is_summary": True, "compression_level": 1, "summary_channel": "", "content": "B1 talk 07:45", "timestamp": datetime(2026, 12, 18, 7, 45, tzinfo=timezone.utc)},
        {"_id": "u0", "role": "user", "content": "B0 user 07:58", "timestamp": datetime(2026, 12, 18, 7, 58, tzinfo=timezone.utc)},
        {"_id": "a0", "role": "assistant", "content": "B0 assistant 07:59", "timestamp": datetime(2026, 12, 18, 7, 59, tzinfo=timezone.utc)},
    ]

    if source == "live_repo":
        for d in interleaved:
            srepo.insert_raw({"session_id": "ord_ctx", **d})
    else:
        # Старый сохранённый снимок с перемешанным thread_items при пустом live repo
        deps.snapshot_store.record_state(
            "ord_ctx",
            {
                "prefix_hash": "h0",
                "board_meta": {"max_chars": 8000, "total_chars": 0},
                "board_slots": [],
                "thread_items": [
                    {
                        "id": d["_id"],
                        "role": d["role"],
                        "compression_level": int(d.get("compression_level") or 0),
                        "chars": len(d["content"]),
                        "preview": d["content"],
                    }
                    for d in interleaved
                ],
                "ignored_ids": [],
                "hidden_items": [],
                "settings": {},
                "totals": {"total_tokens": 100, "cache_prefix_pct": 80.0},
            },
            actor="model",
            action="turn",
        )

    payload = context_api.build_dry_run_frame(deps, "ord_ctx")
    spans = payload["frame"]["thread"]["turn_spans"]
    assert [sp["compression_level"] for sp in spans] == [3, 2, 2, 2, 1, 1, 0, 0]
    sec4 = next(s["content"] for s in payload["frame"]["sections"] if s["key"] == "4_thread")
    lines = sec4.splitlines()
    expected = [
        "B3 02:00",
        "B2 03:05",
        "B2 03:42",
        "B2 07:43",
        "B1 thoughts 05:10",
        "B1 talk 07:45",
        "B0 user 07:58",
        "B0 assistant 07:59",
    ]
    assert len(lines) == len(expected)
    for ln, needle in zip(lines, expected):
        assert needle in ln


# TODO(context-semantic-chunks-group-ops): cover group pin/ignore by stable chunk slug (<msg>.k / <slot>.k).
# TODO(kv-provider-usage-telemetry): cover 1:1 provider cached_tokens comparison and cold-routing alert.
