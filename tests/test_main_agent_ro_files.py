"""Тесты прямого read-only чтения репозитория для главной SAM (`gateway/tools/repo_readonly.py`)."""
from __future__ import annotations

from pathlib import Path

import pytest

from cortex.core.tool_policy import parse_policy
from cortex.core.working_board import PIN_BOTTOM, WorkingBoard
from gateway import agent as gw_agent
from gateway import runner
from gateway.text_utils import transparent_speech
from gateway.tools.capabilities import capability_groups
from gateway.tools.repo_readonly import (
    READONLY_TOOL_NAMES,
    async_call_readonly_repo_tool,
    board_slot_id_for_read,
    call_readonly_repo_tool,
)
from tests.test_runner import FakeEventBus


def _seed_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "small.txt").write_text("alpha\nbeta\ngamma\n", encoding="utf-8")
    (repo / "src" / "medium.py").write_text(
        "\n".join(f"LINE_{i:03d} = {'m' * 35}" for i in range(1, 55)) + "\n",
        encoding="utf-8",
    )
    (repo / "src" / "large.py").write_text(
        "\n".join(f"ROW_{i:03d} = {'x' * 55}" for i in range(1, 95)) + "\n",
        encoding="utf-8",
    )
    (repo / "data" / "secrets").mkdir(parents=True)
    (repo / "data" / "secrets" / "privilege.key").write_text("top-secret-privilege", encoding="utf-8")
    (repo / ".env").write_text("OPENAI_API_KEY=sk-secret-value\n", encoding="utf-8")
    (repo / "cert.pem").write_text("-----BEGIN PRIVATE KEY-----\n", encoding="utf-8")
    (repo / ".env.example").write_text("OPENAI_API_KEY=\n", encoding="utf-8")
    (tmp_path / "outside.txt").write_text("outside-secret\n", encoding="utf-8")
    return repo


def test_main_agent_ro_tools_registered_and_mutating_excluded() -> None:
    expected = {"repo_list", "repo_search", "repo_read"}
    assert set(READONLY_TOOL_NAMES) == expected
    assert expected <= set(gw_agent.MAIN_TOOL_NAMES)
    assert expected <= set(gw_agent.TOOL_IMPL)
    assert {"repo_edit", "repo_exec"}.isdisjoint(gw_agent.MAIN_TOOL_NAMES)

    schema_names = {entry["function"]["name"] for entry in gw_agent._build_tools_schema(gw_agent.MAIN_TOOL_NAMES)}
    assert expected <= schema_names
    assert {"repo_edit", "repo_exec"}.isdisjoint(schema_names)

    caps = capability_groups({n: gw_agent.TOOL_REGISTRY[n] for n in gw_agent.MAIN_TOOL_NAMES if n in gw_agent.TOOL_REGISTRY})
    assert "repo_list" in caps and "repo_search" in caps and "repo_read" in caps


@pytest.mark.parametrize("bad_tool", ["repo_edit", "repo_exec", "unknown_tool"])
def test_readonly_dispatcher_rejects_mutating_and_unknown_tools(tmp_path: Path, bad_tool: str) -> None:
    repo = _seed_repo(tmp_path)
    out = call_readonly_repo_tool(bad_tool, {"path": "src/small.txt"}, repo_root=repo)
    assert out.startswith("Ошибка:") and "недоступен" in out


@pytest.mark.parametrize(
    "blocked_path",
    [".env", "data/secrets/privilege.key", "cert.pem", "../outside.txt"],
)
def test_readonly_tools_block_secrets_and_traversal_without_touching_board(
    tmp_path: Path, blocked_path: str
) -> None:
    repo = _seed_repo(tmp_path)
    board_path = tmp_path / "board.json"
    board = WorkingBoard(path=board_path)

    out = call_readonly_repo_tool(
        "repo_read",
        {"path": blocked_path},
        repo_root=repo,
        ensure_board=lambda: board,
        save_board=lambda b: b.save(),
    )
    assert out.startswith("Ошибка:")
    assert not board.slots
    assert not board_path.exists()


def test_readonly_enforces_tool_policy_deny(tmp_path: Path) -> None:
    repo = _seed_repo(tmp_path)
    policy = parse_policy({"rules": [{"rule": "repo_read(*small.txt*)", "action": "deny"}]})
    out = call_readonly_repo_tool("repo_read", {"path": "src/small.txt"}, repo_root=repo, policy=policy)
    assert out.startswith("Ошибка:") and "tool_policy" in out


def test_repo_list_and_repo_search_work_and_hide_secrets(tmp_path: Path) -> None:
    repo = _seed_repo(tmp_path)
    listed = call_readonly_repo_tool("repo_list", {"path": ""}, repo_root=repo)
    assert "src/small.txt" in listed and ".env.example" in listed
    assert "privilege.key" not in listed and "OPENAI_API_KEY=sk-" not in listed

    hits = call_readonly_repo_tool("repo_search", {"query": "beta", "glob": "*.txt"}, repo_root=repo)
    assert "src/small.txt:2: beta" in hits

    secret_hits = call_readonly_repo_tool("repo_search", {"query": "sk-secret-value"}, repo_root=repo)
    assert secret_hits == "(совпадений нет)"


def test_repo_read_routes_small_medium_and_large_to_working_board(tmp_path: Path) -> None:
    repo = _seed_repo(tmp_path)
    board_path = tmp_path / "board.json"

    def ensure_board() -> WorkingBoard:
        return WorkingBoard.load(board_path) if board_path.is_file() else WorkingBoard(path=board_path)

    # 1. Маленький файл остаётся inline без записи в WorkingBoard
    small_out = call_readonly_repo_tool(
        "repo_read",
        {"path": "src/small.txt"},
        repo_root=repo,
        ensure_board=ensure_board,
        save_board=lambda b: b.save(),
    )
    assert "1: alpha" in small_out and "WorkingBoard" not in small_out
    assert not board_path.exists()

    # 2. Средний файл (>= threshold, <= inline_limit) сохраняется в доску и возвращается с заголовком слота
    medium_out = call_readonly_repo_tool(
        "repo_read",
        {"path": "src/medium.py"},
        repo_root=repo,
        ensure_board=ensure_board,
        save_board=lambda b: b.save(),
    )
    med_slot = board_slot_id_for_read("src/medium.py", 1, None)
    assert f"[WorkingBoard slot={med_slot}" in medium_out and "LINE_054" in medium_out

    # 3. Крупный файл (> inline_limit) сохраняется в WorkingBoard полностью и отдаёт компактное превью
    large_out = call_readonly_repo_tool(
        "repo_read",
        {"path": "src/large.py"},
        repo_root=repo,
        ensure_board=ensure_board,
        save_board=lambda b: b.save(),
    )
    large_slot = board_slot_id_for_read("src/large.py", 1, None)
    assert f"[WorkingBoard slot={large_slot}" in large_out
    assert "... [скрыто " in large_out and "ROW_001" in large_out and "ROW_094" in large_out
    reloaded = WorkingBoard.load(board_path)
    saved_slot = next(s for s in reloaded.slots if s.id == large_slot)
    assert saved_slot.pinned is False and saved_slot.updated_by == "repo_read"
    assert "ROW_050" in saved_slot.content


def test_repo_read_never_overwrites_pinned_slot_and_handles_full_budget(tmp_path: Path) -> None:
    repo = _seed_repo(tmp_path)
    slot_id = board_slot_id_for_read("src/medium.py", 1, None)

    board = WorkingBoard(max_chars=5000, max_pinned_chars=4000)
    board.pin_top(slot_id, "PINNED REFERENCE CONTENT")
    out = call_readonly_repo_tool(
        "repo_read",
        {"path": "src/medium.py"},
        repo_root=repo,
        ensure_board=lambda: board,
        save_board=lambda _b: True,
    )
    alt_id = f"{slot_id[:61]}:ro"
    assert f"[WorkingBoard slot={alt_id}" in out
    pinned_orig = next(s for s in board.slots if s.id == slot_id)
    assert pinned_orig.pinned is True and pinned_orig.content == "PINNED REFERENCE CONTENT"

    tight = WorkingBoard(max_chars=2500, max_pinned_chars=2400)
    tight.pin_top("lock1", "P" * 2350)
    out_full = call_readonly_repo_tool(
        "repo_read",
        {"path": "src/large.py"},
        repo_root=repo,
        ensure_board=lambda: tight,
        save_board=lambda _b: True,
    )
    assert "нет свободного бюджета" in out_full and "ROW_094" in out_full


async def test_async_call_readonly_and_runner_preserves_mid_turn_board_slot(tmp_path: Path) -> None:
    repo = _seed_repo(tmp_path)
    board_path = tmp_path / "session_board.json"
    board = WorkingBoard(path=board_path)
    board.pin_bottom("hot_err", "ERR", ttl_turns=2)
    board.save()

    async def _llm():
        return {"source": "test", "model": "tm", "prompt_format": "standard"}

    async def _guard(msg, cfg):
        return True

    async def _loop(messages, cfg, names, session_id="default", max_turns=20):
        res = await async_call_readonly_repo_tool(
            "repo_read",
            {"path": "src/large.py"},
            repo_root=repo,
            ensure_board=lambda: WorkingBoard.load(board_path),
            save_board=lambda b: b.save(),
        )
        assert "WorkingBoard slot=" in res
        return "готово", {"repo_read"}

    deps = runner.RunnerDeps(
        event_bus=FakeEventBus(),
        get_best_llm=_llm,
        get_session_history=lambda sid, limit: [],
        get_rag_context=lambda q, limit: "",
        guard_check=_guard,
        agent_loop=_loop,
        system_prompt="ROOT SYS",
        main_tool_names=["repo_read"],
        speech_of=transparent_speech,
        get_board=lambda sid: WorkingBoard.load(board_path),
    )

    await runner.run_turn(deps, "прочти src/large.py", device_id="workpc")
    reloaded = WorkingBoard.load(board_path)
    ids = {s.id for s in reloaded.slots}
    large_slot = board_slot_id_for_read("src/large.py", 1, None)
    assert large_slot in ids
    hot = next(s for s in reloaded.slots if s.id == "hot_err")
    assert hot.pin_zone == PIN_BOTTOM and hot.ttl_turns == 1
