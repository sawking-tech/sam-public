"""Тесты автономного восстановительного агента Cortex: JSONL-память, плавающее окно, тулколлинг и гарды."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from cortex.supervisor.escalation import BreakGlassLease
from cortex.supervisor.recovery_agent import (
    CortexInboxBuffer,
    RecoverySessionStore,
    RecoveryToolbox,
    run_recovery_agent_async,
    trim_sliding_window,
)
from cortex.supervisor.runner import RecoveryMission
from cortex.supervisor.topology import plan_recovery_order


def _make_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "gateway").mkdir(parents=True)
    (repo / "data" / "secrets").mkdir(parents=True)
    (repo / ".agents" / "skills" / "self-recovery").mkdir(parents=True)
    (repo / "gateway" / "tool_policy.json").write_text('{"rules": []}', encoding="utf-8")
    (repo / "data" / "secrets" / "privilege.key").write_text("TOP_SECRET_PRIV_KEY_999", encoding="utf-8")
    (repo / ".agents" / "skills" / "self-recovery" / "SKILL.md").write_text("# self-recovery\nP0->P1", encoding="utf-8")
    (repo / "README.md").write_text("SAM README\n", encoding="utf-8")
    return repo


def _make_mission(incident_id: str = "inc-42", reason: str = "gateway down") -> RecoveryMission:
    return RecoveryMission(
        lease=BreakGlassLease(mission_id="m-1", incident_id=incident_id, reason=reason, granted_at=100.0),
        incident_id=incident_id,
        reason=reason,
        recovery_plan=tuple(plan_recovery_order(["gateway"])),
        events=(),
        anomalies=(),
        gateway_health=None,
        log_tails={"gateway": "ERROR crash"},
        system_map="# SYSTEM MAP",
    )


def test_sliding_window_keeps_system_drops_oldest_and_no_orphan_tool() -> None:
    msgs = [
        {"role": "system", "content": "SYS"},
        {"role": "user", "content": "U1 " + ("a" * 600)},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "function": {"name": "probe_health", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "name": "probe_health", "content": "T1 " + ("b" * 600)},
        {"role": "assistant", "content": "A1 " + ("c" * 400)},
        {"role": "user", "content": "U2 short"},
    ]
    trimmed = trim_sliding_window(msgs, max_chars=1200)
    assert trimmed[0]["role"] == "system"
    assert trimmed[-1]["content"] == "U2 short"
    assert trimmed[1]["role"] != "tool"  # нет сиротского ответа tool в начале окна


def test_session_store_persists_full_dialogue_and_scrubs_secrets(tmp_path: Path) -> None:
    store = RecoverySessionStore(tmp_path, "inc-77", max_chars=50_000)
    ids = store.append([
        {"role": "user", "content": "Проверь шлюз"},
        {"role": "assistant", "content": 'Нашёл ключ {"api_key": "secret_leak_999"}'},
    ])
    assert len(ids) == 2
    loaded = store.load()
    assert len(loaded) == 2
    assert "id" not in loaded[0] and "at" not in loaded[0]  # чистые OpenAI-поля для LLM
    assert "secret_leak_999" not in loaded[1]["content"]
    assert "[секрет]" in loaded[1]["content"]


def test_session_store_peek_tail_and_cas_pop_tail(tmp_path: Path) -> None:
    store = RecoverySessionStore(tmp_path, max_chars=50_000)
    assert store.peek_tail(5) == []
    assert store.pop_tail(1, "missing-id") == (False, [])

    ids = store.append([
        {"role": "user", "content": "шаг 1"},
        {"role": "assistant", "content": "шаг 2"},
        {"role": "assistant", "content": "бред модели"},
    ])
    tail = store.peek_tail(2)
    assert [t["id"] for t in tail] == ids[1:]

    # Конфликт CAS: передан устаревший id -> ничего не удаляется
    ok_bad, removed_bad = store.pop_tail(1, ids[1])
    assert ok_bad is False and removed_bad == []
    assert len(store.peek_tail(10)) == 3

    # Совпадение expected_last_id -> последняя запись снята атомарно
    ok, removed = store.pop_tail(1, ids[2])
    assert ok is True
    assert len(removed) == 1 and removed[0]["content"] == "бред модели"
    remaining = store.peek_tail(10)
    assert [r["content"] for r in remaining] == ["шаг 1", "шаг 2"]

    # Можно продолжить запись с новой точки
    new_ids = store.append([{"role": "user", "content": "новые вводные"}])
    assert store.peek_tail(1)[0]["id"] == new_ids[0]


def test_inbox_buffer_merges_pulse_with_pending_messages_and_drains(tmp_path: Path) -> None:
    inbox = CortexInboxBuffer(tmp_path, max_items=3)
    # Пустой буфер -> отдаёт сам пульс без обёрток
    assert inbox.drain_with_pulse("пульс") == "пульс"

    # Несколько сообщений в буфере -> подмешивает пульс к ним и очищает буфер
    inbox.enqueue("Привет, как дела?", source="human", at=100.0)
    inbox.enqueue("Проверь статус", source="human", at=105.0)
    merged = inbox.drain_with_pulse("проверь хелсчеки")
    assert "Привет, как дела?" in merged and "Проверь статус" in merged and "проверь хелсчеки" in merged
    # После drain буфер пуст
    assert inbox.drain_with_pulse("второй пульс") == "второй пульс"


@pytest.mark.asyncio
async def test_recovery_toolbox_reads_skills_logs_health_and_enforces_guards(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "gateway.log").write_text("line1\nERROR bind failed\n", encoding="utf-8")

    box = RecoveryToolbox(
        repo_root=repo,
        logs_dir=logs,
        probe_gateway=lambda: {"status": "ok", "components": {"sqlite": "ok", "cortex": "ok"}},
    )

    health = json.loads(await box.call("probe_health", {}))
    assert health["all_green"] is True

    skill = await box.call("load_skill", {"name": "self-recovery"})
    assert "P0->P1" in skill

    tail = await box.call("read_log_tail", {"name": "gateway", "lines": 5})
    assert "ERROR bind failed" in tail

    # Секреты и traversal заблокированы
    assert "запрещён" in await box.call("read_file", {"path": "data/secrets/privilege.key"})
    assert "запрещён" in await box.call("read_file", {"path": "../outside.txt"})

    # Опасная команда заблокирована неотключаемым гардом
    blocked = await box.call("run_shell", {"command": "rm -rf /"})
    assert "Заблокировано" in blocked


@pytest.mark.asyncio
async def test_recovery_agent_runs_multistep_loop_and_keeps_own_voice_across_attempts(tmp_path: Path) -> None:
    from types import SimpleNamespace

    repo = _make_repo(tmp_path)
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "gateway.log").write_text("boom\n", encoding="utf-8")

    seen_histories: list[list[dict]] = []
    call_idx = [0]

    class _FakeLLMClient:
        @staticmethod
        def _effective_adapter(cfg):
            return "litellm"

        @staticmethod
        def inc_parse_fail():
            pass

        @staticmethod
        async def make_llm_call(llm_config, messages, **kwargs):
            seen_histories.append([dict(m) for m in messages])
            idx = call_idx[0]
            call_idx[0] += 1
            if idx == 0:
                tc = SimpleNamespace(
                    id="tc1",
                    type="function",
                    function=SimpleNamespace(name="probe_health", arguments="{}"),
                )
                msg = SimpleNamespace(content="Сначала проверю /health шлюза.", tool_calls=[tc], reasoning_content=None)
                return SimpleNamespace(choices=[SimpleNamespace(message=msg, finish_reason="tool_calls")])
            if idx == 1:
                msg = SimpleNamespace(
                    content="Попытка 1: проверил /health, шлюз ещё лежит, пробую поднять.",
                    tool_calls=None,
                    reasoning_content=None,
                )
                return SimpleNamespace(choices=[SimpleNamespace(message=msg, finish_reason="stop")])
            msg = SimpleNamespace(
                content="Попытка 2: вижу свой прошлый разбор, шлюз поднят.",
                tool_calls=None,
                reasoning_content=None,
            )
            return SimpleNamespace(choices=[SimpleNamespace(message=msg, finish_reason="stop")])

    cfg = {"source": "test", "model": "fake-model"}
    mission = _make_mission(incident_id="inc-chain")

    out1 = await run_recovery_agent_async(
        mission,
        state_dir=tmp_path,
        repo_root=repo,
        logs_dir=logs,
        probe_gateway=lambda: None,
        llm_config=cfg,
        llm_client_mod=_FakeLLMClient,
        max_turns=5,
    )
    assert "Попытка 1" in out1

    # Вторая попытка по тому же инциденту -> в messages уже есть прошлый ответ модели!
    out2 = await run_recovery_agent_async(
        mission,
        state_dir=tmp_path,
        repo_root=repo,
        logs_dir=logs,
        probe_gateway=lambda: {"status": "ok", "components": {"sqlite": "ok", "cortex": "ok"}},
        llm_config=cfg,
        llm_client_mod=_FakeLLMClient,
        max_turns=5,
    )
    assert "Попытка 2" in out2
    second_attempt_msgs = seen_histories[2]
    assert any(
        m.get("role") == "assistant" and "Попытка 1" in str(m.get("content") or "")
        for m in second_attempt_msgs
    )


@pytest.mark.asyncio
async def test_recovery_agent_resolves_llm_via_get_best_llm_when_config_omitted(tmp_path: Path, monkeypatch):
    """Регрессия с живого стенда: без явного llm_config recovery_agent зовёт llm_router.get_best_llm('task')."""
    from types import SimpleNamespace
    from cortex.core import llm_router

    repo = tmp_path / "repo"
    logs = tmp_path / "logs"
    repo.mkdir()
    logs.mkdir()
    called_with: list[str] = []

    async def _fake_best(task: str = "default", skip_sources=None):
        called_with.append(task)
        return {"source": "zai", "model": "glm-5.3", "prompt_format": "standard"}

    class _FakeLLMClient:
        @staticmethod
        def _effective_adapter(cfg):
            return "native"

        @staticmethod
        async def make_llm_call(cfg, messages=None, tools=None, **kwargs):
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="OK", tool_calls=None))]
            )

    monkeypatch.setattr(llm_router, "get_best_llm", _fake_best)
    mission = _make_mission(incident_id="inc-router", reason="probe")
    out = await run_recovery_agent_async(
        mission,
        state_dir=tmp_path,
        repo_root=repo,
        logs_dir=logs,
        probe_gateway=lambda: {"status": "ok"},
        llm_config=None,
        llm_client_mod=_FakeLLMClient,
        max_turns=2,
    )
    assert called_with == ["task"]
    assert "OK" in out
