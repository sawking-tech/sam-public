"""Полная трассировка wire-запросов LLM (cortex/core/llm_trace.py) и побайтовый дифф KV-префикса."""
import json
from types import SimpleNamespace

import pytest

from cortex.core import llm_client, llm_trace, token_usage
from tests.fakes_core import FakeOpenAI

CFG = {"model": "glm-test", "source": "zai"}
TOOLS_A = [
    {"type": "function", "function": {"name": "spawn_agent", "parameters": {"type": "object"}}},
    {"type": "function", "function": {"name": "remember", "parameters": {"type": "object"}}},
]
TOOLS_B = [
    {"type": "function", "function": {"name": "spawn_agent", "parameters": {"type": "object"}}},
]


def _make_response(content: str = "ok", input_tok: int = 1000, cached_tok: int = 850, tool_calls=None):
    msg = SimpleNamespace(content=content, tool_calls=tool_calls)
    usage = SimpleNamespace(
        prompt_tokens=input_tok,
        completion_tokens=12,
        total_tokens=input_tok + 12,
        prompt_tokens_details=SimpleNamespace(cached_tokens=cached_tok),
    )
    return SimpleNamespace(choices=[SimpleNamespace(message=msg, finish_reason="stop")], usage=usage)


@pytest.fixture(autouse=True)
def _clean_trace_state(monkeypatch):
    monkeypatch.setattr(llm_trace, "_seen_tools_hashes", set())
    monkeypatch.setattr(llm_trace, "_scrub", lambda v: v)
    monkeypatch.delenv(llm_trace.TRACE_FILE_ENV, raising=False)
    monkeypatch.delenv(llm_trace.TRACE_FULL_TOOLS_ENV, raising=False)


def test_trace_disabled_creates_no_file(tmp_path):
    target = tmp_path / "trace.jsonl"
    llm_trace.record(CFG, {"messages": [{"role": "user", "content": "hi"}]}, _make_response(), 15)
    assert not target.exists()


async def test_trace_writes_untruncated_messages_tool_args_and_scrubs(tmp_path, monkeypatch):
    trace_file = tmp_path / "llm_trace.jsonl"
    monkeypatch.setenv(llm_trace.TRACE_FILE_ENV, str(trace_file))
    llm_trace.set_scrubber(
        lambda v: v.replace("SECRET99", "[masked]") if isinstance(v, str)
        else {k: llm_trace._scrub(val) for k, val in v.items()} if isinstance(v, dict)
        else [llm_trace._scrub(x) for x in v] if isinstance(v, list)
        else v
    )

    resp_tc = SimpleNamespace(
        id="call_1",
        type="function",
        function=SimpleNamespace(name="spawn_agent", arguments='{"task":"check SECRET99"}'),
    )
    fake = FakeOpenAI(
        _make_response(content="done", tool_calls=[resp_tc]),
        _make_response(content="done2"),
    )
    monkeypatch.setattr(llm_client, "_openai_client", fake.client)
    monkeypatch.setattr(llm_client, "_adapter", "openai")

    huge_system = "S" * 12000 + " SECRET99"
    req_tc = SimpleNamespace(
        id="call_0",
        type="function",
        function=SimpleNamespace(name="remember", arguments='{"fact":"alpha"}'),
    )
    messages = [
        {"role": "system", "content": huge_system},
        {"role": "assistant", "content": "", "tool_calls": [req_tc]},
        {"role": "tool", "tool_call_id": "call_0", "content": "saved"},
        {"role": "user", "content": "следующий шаг"},
    ]

    with token_usage.usage_scope("cache_probe", token_usage.ROLE_MAIN):
        await llm_client.make_llm_call(dict(CFG), messages=messages, tools=TOOLS_A)
        await llm_client.make_llm_call(dict(CFG), messages=messages, tools=TOOLS_A)

    lines = [json.loads(ln) for ln in trace_file.read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 2

    first, second = lines
    assert first["session"] == "cache_probe"
    assert first["role"] == token_usage.ROLE_MAIN
    assert first["usage"]["cache_pct"] == 85.0
    assert len(first["messages"][0]["content"]) > 10000
    assert "SECRET99" not in first["messages"][0]["content"]
    assert "[masked]" in first["messages"][0]["content"]
    assert first["messages"][1]["tool_calls"][0]["function"]["arguments"] == '{"fact":"alpha"}'
    assert "SECRET99" not in first["response"]["tool_calls"][0]["function"]["arguments"]
    assert first["tools_sha256"] == second["tools_sha256"]
    assert "tools" in first
    assert "tools" not in second


@pytest.mark.parametrize(
    "prev_override, curr_override, expected_tools_changed, expected_idx, expected_field, expected_common",
    [
        pytest.param(
            {},
            {},
            False, None, "identical", 2,
            id="identical",
        ),
        pytest.param(
            {},
            {"tools_sha256": "hash_b"},
            True, None, "tools", 2,
            id="tools-changed",
        ),
        pytest.param(
            {},
            {"messages": [{"role": "system", "content": "base system prompt v2"}, {"role": "user", "content": "hello"}]},
            False, 0, "content", 0,
            id="system-tail-changed",
        ),
        pytest.param(
            {"messages": [{"role": "system", "content": "sys"}, {"role": "user", "content": "turn1"}, {"role": "user", "content": "turn2"}]},
            {"messages": [{"role": "system", "content": "sys"}, {"role": "user", "content": "turn2"}, {"role": "user", "content": "turn3"}]},
            False, 1, "content", 1,
            id="history-window-shifted",
        ),
        pytest.param(
            {},
            {"messages": [
                {"role": "system", "content": "base system prompt v1"},
                {"role": "user", "content": "hello"},
                {"role": "assistant", "content": "hi"},
                {"role": "user", "content": "next"},
            ]},
            False, 2, "length", 2,
            id="ideal-cache-append",
        ),
    ],
)
def test_diff_wire_requests(
    prev_override,
    curr_override,
    expected_tools_changed,
    expected_idx,
    expected_field,
    expected_common,
):
    base = {
        "tools_sha256": "hash_a",
        "messages": [
            {"role": "system", "content": "base system prompt v1"},
            {"role": "user", "content": "hello"},
        ],
        "usage": {"input": 100, "cached": 0, "cache_pct": 0.0},
    }
    prev = {**base, **prev_override}
    curr = {**base, **curr_override}

    diff = llm_trace.diff_wire_requests(prev, curr)
    assert diff["tools_changed"] is expected_tools_changed
    assert diff["first_diff_index"] == expected_idx
    assert diff["first_diff_field"] == expected_field
    assert diff["common_messages"] == expected_common
    if expected_field == "content" and expected_idx == 0:
        assert diff["first_diff_offset"] == len("base system prompt v")
        assert "v1" in diff["prev_snippet"]
        assert "v2" in diff["curr_snippet"]
