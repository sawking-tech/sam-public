"""Регресс-тесты фиксов живого аудита харнеса (2026-12-20):
1. Self-deadlock фонового сжатия (`schedule_background_compression` -> `compress_session_history`).
2. Честный MCP URL и capabilities в `mcp/client_agent.py` + `control` в `mcp/configs/local.json`.
3. Закрытие обхода гарда удаления через `update_memory(new_text="")`.
4. Не отравлять `seen_calls` в `[Dedup]` ошибками и отказами гарда.
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from cortex.core import agent_loop
from gateway import agent as gw_agent
from gateway import compression
from gateway.tools.memory import update_memory_impl

_CLIENT_AGENT_PATH = Path(__file__).resolve().parents[1] / "mcp" / "client_agent.py"
_CLIENT_SPEC = importlib.util.spec_from_file_location("sam_client_agent_under_test", _CLIENT_AGENT_PATH)
assert _CLIENT_SPEC is not None and _CLIENT_SPEC.loader is not None
client_agent = importlib.util.module_from_spec(_CLIENT_SPEC)
_CLIENT_SPEC.loader.exec_module(client_agent)


class _FakeResponse:
    def __init__(self, status: int, payload: dict) -> None:
        self.status = status
        self._body = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


async def test_schedule_background_compression_does_not_self_deadlock(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[str] = []
    monkeypatch.setattr(gw_agent, "_mongo_ok", True)
    compression._compress_in_progress.discard("s-bg-fix")
    compression._failed_at.pop("s-bg-fix", None)

    async def fake_history(session_id: str, llm_config: dict, **kwargs) -> str:
        assert session_id in compression._compress_in_progress
        captured.append("history_ok")
        return "Сжато ок"

    monkeypatch.setattr(compression, "compress_session_history", fake_history)
    monkeypatch.setattr(compression, "live_bucket_matrix", lambda: compression.build_bucket_matrix())

    async def fake_llm() -> dict:
        return {"source": "test", "model": "tm"}

    monkeypatch.setattr(gw_agent, "get_service_llm", fake_llm)
    assert gw_agent.schedule_background_compression("s-bg-fix", urgent=True) is True
    await asyncio.sleep(0.05)
    assert captured == ["history_ok"]
    assert "s-bg-fix" not in compression._compress_in_progress


@pytest.mark.parametrize(
    "server_url, local_ip, port, expected",
    [
        ("http://localhost:8000", "10.139.97.93", 3000, "http://127.0.0.1:3000"),
        ("http://127.0.0.1:8000", "10.139.97.93", 3000, "http://127.0.0.1:3000"),
        ("http://192.168.1.10:8000", "10.139.97.93", 3005, "http://10.139.97.93:3005"),
    ],
)
def test_mcp_url_for_server_local_vs_remote(server_url: str, local_ip: str, port: int, expected: str) -> None:
    assert client_agent.mcp_url_for_server(server_url, local_ip, port) == expected


@pytest.mark.parametrize(
    "resp_or_exc, expected_caps",
    [
        (_FakeResponse(200, {"status": "ok", "servers": ["time", "control", "skills", "control"]}), ["control", "skills", "time"]),
        (_FakeResponse(503, {"servers": ["control"]}), []),
        (OSError("conn refused"), []),
    ],
)
def test_fetch_mcp_capabilities_reads_real_health_only(
    monkeypatch: pytest.MonkeyPatch, resp_or_exc, expected_caps: list[str]
) -> None:
    def fake_urlopen(url: str, timeout: float = 2.0):
        if isinstance(resp_or_exc, Exception):
            raise resp_or_exc
        return resp_or_exc

    monkeypatch.setattr(client_agent.urllib.request, "urlopen", fake_urlopen)
    assert client_agent.fetch_mcp_capabilities(3000) == expected_caps


def test_start_mcp_proxy_reuses_running_aggregator_and_local_json_has_control(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client_agent, "mcp_already_running", lambda port: True)
    called = []
    monkeypatch.setattr(client_agent.subprocess, "Popen", lambda *a, **k: called.append(a))
    assert client_agent.start_mcp_proxy() is None
    assert called == []

    cfg = json.loads((Path(__file__).resolve().parents[1] / "mcp" / "configs" / "local.json").read_text(encoding="utf-8"))
    by_name = {s["name"]: s for s in cfg["servers"]}
    assert "control" in by_name
    assert by_name["control"]["args"] == ["mcp/windows_control_server.py"]


@pytest.mark.parametrize(
    "new_text, allow_delete, expect_deleted, expect_updated, expect_guard",
    [
        ("", False, False, False, True),
        ("   ", False, False, False, True),
        ("", True, True, False, False),
        ("новый текст факта", False, False, True, False),
    ],
)
def test_update_memory_delete_requires_command_key(
    new_text: str,
    allow_delete: bool,
    expect_deleted: bool,
    expect_updated: bool,
    expect_guard: bool,
) -> None:
    store = MagicMock()
    store.update.return_value = True
    repo = MagicMock()
    repo.find_one.return_value = {"_id": "m1", "text": "старый факт"}

    out = update_memory_impl({"tag": "test", "new_text": new_text}, store, repo, allow_delete=allow_delete)
    assert ("[GUARD]" in out) is expect_guard
    assert store.forget_by_id.called is expect_deleted
    assert store.update.called is expect_updated


@pytest.mark.parametrize(
    "first_result, expect_second_runs",
    [
        ("mcp_call ошибка (run_command на sawkingpc): All connection attempts failed", True),
        ("Ошибка: timeout", True),
        ("[GUARD] Нужен ключ", True),
        ("ок: окно открыто", False),
    ],
)
async def test_dedup_seen_calls_skips_only_successful_calls(first_result: str, expect_second_runs: bool) -> None:
    calls = 0

    async def impl(args: dict) -> str:
        nonlocal calls
        calls += 1
        return first_result if calls == 1 else "второй вызов ок"

    async def allow_priv(name: str, args: dict) -> bool:
        return True

    async def allow_guard(name: str, args: dict, cfg: dict) -> bool:
        return True

    deps = SimpleNamespace(
        event_bus=SimpleNamespace(emit=lambda *a, **k: None),
        tool_policy=lambda name, args: "allow",
        dangerous_patterns=(),
        privilege_check=allow_priv,
        high_risk_tools=frozenset(),
        guard_tool_check=allow_guard,
        tool_impl={"mcp_call": impl},
        refusal_reason=lambda *a: "",
        need_secret_message="[GUARD] Нужен ключ",
        agent_secret_message="[GUARD] Отказ",
        linger_tools=frozenset(),
    )
    tc1 = SimpleNamespace(id="c1", function=SimpleNamespace(name="mcp_call", arguments='{"device":"pc","tool":"run_command","args":{"command":"dir"}}'))
    tc2 = SimpleNamespace(id="c2", function=SimpleNamespace(name="mcp_call", arguments='{"device":"pc","tool":"run_command","args":{"command":"dir"}}'))
    seen: set[str] = set()

    await agent_loop.execute_tool(deps, tc1, {"model": "tm"}, "s1", seen)
    res2 = await agent_loop.execute_tool(deps, tc2, {"model": "tm"}, "s1", seen)
    assert (calls == 2) is expect_second_runs
    if not expect_second_runs:
        assert "дублирующий вызов проигнорирован" in res2["content"]
