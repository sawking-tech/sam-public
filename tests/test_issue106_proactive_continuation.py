"""Parametrized tests for #106: mcp_call observer dedup, bounded auto-continuation, and 1-shot promise nudge."""
from __future__ import annotations

import asyncio
import contextvars
import json
from types import SimpleNamespace

import pytest

from cortex.core import agent_loop
from cortex.core.agent_loop import (
    MAX_PROMISE_NUDGES,
    REPEATABLE_MCP_TOOLS,
    STEP_LIMIT_REPLY,
    AgentLoopDeps,
    execute_tool,
    run_agent_loop,
)
from gateway import cortex_workers, worker, worker_partial
from gateway.acp.prompt import TEXT, Piece


class _FakeBus:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []
        self._injects: dict[str, list[str]] = {}

    def emit(self, kind: str, data: dict) -> None:
        self.events.append((kind, data))

    def pop_inject(self, session_id: str):
        q = self._injects.get(session_id) or []
        return q.pop(0) if q else None


class _FakeLLM:
    def __init__(self, responses: list[object]) -> None:
        self._responses = list(responses)
        self.calls: list[list[dict]] = []

    def _effective_adapter(self, _cfg: dict) -> str:
        return "openai"

    async def make_llm_call(self, _cfg: dict, *, messages: list[dict], **_kw):
        self.calls.append([dict(m) for m in messages])
        item = self._responses.pop(0)
        return item

    def inc_parse_fail(self) -> None:
        pass


def _resp(content: str = "", tool_calls: list | None = None, finish: str = "stop"):
    msg = SimpleNamespace(content=content, tool_calls=tool_calls or [])
    return SimpleNamespace(choices=[SimpleNamespace(message=msg, finish_reason=finish)])


def _tc(call_id: str, name: str, args: dict):
    return SimpleNamespace(
        id=call_id,
        function=SimpleNamespace(name=name, arguments=json.dumps(args, ensure_ascii=False)),
    )


def _deps(tool_impl: dict, *, llm=None, has_active_tasks=lambda: False) -> AgentLoopDeps:
    bus = _FakeBus()
    return AgentLoopDeps(
        llm_client=llm or _FakeLLM([]),
        event_bus=bus,
        tool_impl=tool_impl,
        build_tools_schema=lambda _names: [],
        provider_transform=SimpleNamespace(
            sanitize_tools_for_provider=lambda tools, *_a: tools,
            normalize_messages_for_provider=lambda msgs, *_a: msgs,
            sampling_for_provider=lambda *_a: {},
        ),
        guard_syntax_check=lambda *_a: asyncio.sleep(0, result=True),
        guard_tool_check=lambda *_a: asyncio.sleep(0, result=True),
        dangerous_patterns=[],
        high_risk_tools=set(),
        parse_channel_format=lambda _s: [],
        strip_thinking=lambda s: s,
        worker_last_answer_var=contextvars.ContextVar("test_last_answer", default=None),
        has_active_tasks=has_active_tasks,
    )


# ─── Part 1: mcp_call read-only observer dedup ────────────────────────────────

@pytest.mark.parametrize("observer_tool", sorted(REPEATABLE_MCP_TOOLS))
@pytest.mark.asyncio
async def test_mcp_call_observer_tools_bypass_seen_calls_dedup(observer_tool: str):
    calls: list[str] = []

    async def _fake_mcp(args: dict) -> str:
        calls.append(f"{args['tool']}:{len(calls)}")
        return f"state-{len(calls)}"

    deps = _deps({"mcp_call": _fake_mcp})
    seen: set[str] = set()
    r1 = await execute_tool(deps, _tc("1", "mcp_call", {"tool": observer_tool}), {}, seen_calls=seen)
    r2 = await execute_tool(deps, _tc("2", "mcp_call", {"tool": observer_tool}), {}, seen_calls=seen)
    assert r1["content"] == "state-1"
    assert r2["content"] == "state-2"
    assert seen == set()


@pytest.mark.asyncio
async def test_mcp_call_open_observe_close_observe_and_mutating_dedup():
    log: list[str] = []

    async def _fake_mcp(args: dict) -> str:
        t = args["tool"]
        log.append(f"{t}:{args.get('command', '')}")
        return f"ok-{len(log)}"

    deps = _deps({"mcp_call": _fake_mcp})
    seen: set[str] = set()
    assert (await execute_tool(deps, _tc("1", "mcp_call", {"tool": "run_command", "command": "start notepad"}), {}, seen_calls=seen))["content"] == "ok-1"
    assert (await execute_tool(deps, _tc("2", "mcp_call", {"tool": "get_windows"}), {}, seen_calls=seen))["content"] == "ok-2"
    assert (await execute_tool(deps, _tc("3", "mcp_call", {"tool": "run_command", "command": "taskkill /IM notepad.exe"}), {}, seen_calls=seen))["content"] == "ok-3"
    assert (await execute_tool(deps, _tc("4", "mcp_call", {"tool": "get_windows"}), {}, seen_calls=seen))["content"] == "ok-4"
    # Mutating call repeated with identical args is still deduplicated.
    dup = await execute_tool(deps, _tc("5", "mcp_call", {"tool": "run_command", "command": "taskkill /IM notepad.exe"}), {}, seen_calls=seen)
    assert "дублирующий" in dup["content"]
    assert len(log) == 4


# ─── Part 2: bounded deterministic auto-continuation ──────────────────────────

@pytest.mark.parametrize("result, ok, cancelled, expected", [
    (worker_partial.STOPPED, True, False, True),
    (f"часть работы\n{worker_partial.STOPPED}", True, False, True),
    (STEP_LIMIT_REPLY, True, False, True),
    (f"почти готово\n{STEP_LIMIT_REPLY}", True, False, True),
    ("Всё готово, тесты зелёные.", True, False, False),
    (worker_partial.STOPPED, False, False, False),
    (STEP_LIMIT_REPLY, False, False, False),
    (worker_partial.STOPPED, True, True, False),
    (STEP_LIMIT_REPLY, True, True, False),
    ("Ошибка: connection refused", False, False, False),
])
def test_needs_auto_continuation_matrix(result: str, ok: bool, cancelled: bool, expected: bool):
    assert worker_partial.needs_auto_continuation(result, ok=ok, cancelled=cancelled) is expected


@pytest.mark.asyncio
async def test_worker_loop_does_not_auto_continue_after_unanswered_request_steps():
    calls = 0

    async def _request_and_limit(messages, _cfg, _tools, *, max_turns, session_id):
        nonlocal calls
        calls += 1
        messages.append({
            "role": "assistant",
            "tool_calls": [{"id": "rs1", "function": {"name": worker.REQUEST_STEPS_TOOL, "arguments": "{}"}}],
        })
        return STEP_LIMIT_REPLY, set()

    waits = 0

    async def _fake_sleep(_s: float) -> None:
        nonlocal waits
        waits += 1

    deps = worker.WorkerDeps(
        db=None,
        event_bus=_FakeBus(),
        tasks_module=None,
        worker_session_module=None,
        agent_loop=_request_and_limit,
        worker_tool_names=[],
        worker_system="sys",
        answer_wait_s=0.0,
        sleep=_fake_sleep,
    )
    worker.worker_last_answer_var.set({"text": None})
    out = await worker._loop_until_answered(deps, [{"role": "user", "content": "do task"}], {}, "task:rs1")
    assert calls == 1
    assert worker_partial.UNANSWERED in out


@pytest.mark.asyncio
async def test_worker_loop_auto_continues_exactly_max_times_on_step_limit():
    calls = 0

    async def _always_limit(messages, _cfg, _tools, *, max_turns, session_id):
        nonlocal calls
        calls += 1
        return STEP_LIMIT_REPLY, set()

    deps = worker.WorkerDeps(
        db=None,
        event_bus=_FakeBus(),
        tasks_module=None,
        worker_session_module=None,
        agent_loop=_always_limit,
        worker_tool_names=[],
        worker_system="sys",
    )
    worker.worker_last_answer_var.set({"text": None})
    msgs = [{"role": "user", "content": "do task"}]
    out = await worker._loop_until_answered(deps, msgs, {}, "task:abc12345")
    assert calls == 1 + worker_partial.MAX_AUTO_CONTINUATIONS
    assert worker_partial.STOPPED_PREFIX in out


@pytest.mark.parametrize("marker, fail, expected_turns", [
    (STEP_LIMIT_REPLY, False, 1 + worker_partial.MAX_AUTO_CONTINUATIONS),
    (worker_partial.STOPPED, False, 1 + worker_partial.MAX_AUTO_CONTINUATIONS),
    ("Готово, всё проверено.", False, 1),
    (STEP_LIMIT_REPLY, True, 1),
])
@pytest.mark.asyncio
async def test_cortex_workers_auto_continuation_and_hard_error_stop(marker: str, fail: bool, expected_turns: int):
    turns = 0
    done_calls: list[tuple[str, str, bool]] = []

    class _FakeAcpAgent:
        async def turn(self, _text: str, *, meta: dict, on_session):
            nonlocal turns
            turns += 1
            on_session(f"s-{turns}")
            if fail:
                raise RuntimeError("hard boom")
            yield Piece(kind=TEXT, text=marker)

        async def ext(self, *_a):
            return {"granted": True}

        async def inject(self, *_a):
            return False

    deps = cortex_workers.WorkerDeps(
        agent=_FakeAcpAgent(),
        ask=lambda *_a: "ok",
        status=lambda *_a: "ok",
        done=lambda sid, res, _parent, ok: done_calls.append((sid, res, ok)),
        pop_inbox=lambda _k: None,
        requeue=lambda *_a: None,
        sleep=lambda _s: asyncio.sleep(0),
    )
    cw = cortex_workers.CortexWorkers(deps)
    await cw.run("t1", "fix bug", {}, "main", "task:t1")
    assert turns == expected_turns
    assert len(done_calls) == 1
    assert done_calls[0][2] is (not fail)


# ─── Part 3: 1-shot unfulfilled action promise nudge ──────────────────────────

@pytest.mark.parametrize("reply, has_active, expected_calls, expected_nudges", [
    ("Воркеров живых нет. Запускаю.", False, 2, MAX_PROMISE_NUDGES),
    ("Сейчас проверю статус задачи и вернусь.", False, 2, MAX_PROMISE_NUDGES),
    ("Теперь посмотрю тесты в репозитории.", False, 2, MAX_PROMISE_NUDGES),
    ("Приступаю к правке файла.", False, 2, MAX_PROMISE_NUDGES),
    ("Запустила воркера, жду итог.", False, 1, 0),
    ("Я не запускаю лишние процессы.", False, 1, 0),
    ("Воркеров живых нет. Запускаю.", True, 1, 0),
    ("Всё готово, проблема исправлена.", False, 1, 0),
])
@pytest.mark.asyncio
async def test_promise_nudge_fires_at_most_once_when_appropriate(
    reply: str, has_active: bool, expected_calls: int, expected_nudges: int
):
    llm = _FakeLLM([_resp(reply), _resp(reply), _resp(reply)])
    deps = _deps({}, llm=llm, has_active_tasks=lambda: has_active)
    out, used = await run_agent_loop(
        deps,
        [{"role": "user", "content": "check"}],
        {"model": "fake"},
        [],
        max_turns=5,
        session_id="test-session",
    )
    assert out == reply
    assert used == set()
    assert len(llm.calls) == expected_calls
    nudges = [ev for ev in deps.event_bus.events if ev[0] == "promise_nudge"]
    assert len(nudges) == expected_nudges


@pytest.mark.asyncio
async def test_promise_nudge_ignores_think_tag_only_promise():
    class _StripLLM(_FakeLLM):
        pass

    llm = _StripLLM([_resp("<think>сейчас запущу воркера</think>Готово, файл уже проверен.")])
    deps = _deps({}, llm=llm)
    deps.strip_thinking = lambda s: s.split("</think>", 1)[-1].strip()
    out, _ = await run_agent_loop(
        deps, [{"role": "user", "content": "check"}], {"model": "fake"}, [], max_turns=4, session_id="s"
    )
    assert out == "Готово, файл уже проверен."
    assert len(llm.calls) == 1
    assert not [ev for ev in deps.event_bus.events if ev[0] == "promise_nudge"]


@pytest.mark.asyncio
async def test_promise_nudge_does_not_fire_after_tool_already_used():
    async def _noop(_args: dict) -> str:
        return "ok"

    llm = _FakeLLM([
        _resp("", tool_calls=[_tc("c1", "repo_read", {"path": "a.py"})], finish="tool_calls"),
        _resp("Прочитала, сейчас сделаю сводку."),
    ])
    deps = _deps({"repo_read": _noop}, llm=llm)
    out, used = await run_agent_loop(
        deps,
        [{"role": "user", "content": "read"}],
        {"model": "fake"},
        ["repo_read"],
        max_turns=5,
        session_id="s",
    )
    assert used == {"repo_read"}
    assert "сводку" in out
    assert not [ev for ev in deps.event_bus.events if ev[0] == "promise_nudge"]
