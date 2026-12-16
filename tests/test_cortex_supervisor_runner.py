"""Тесты автономного раннера Cortex, владения по сервисам, топологии, аудита и log_tail (ADR-030)."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from common import bus_health, log_tail
from cortex.supervisor import (
    Effect,
    FsmConfig,
    RECOVERY_ORDER,
    SupervisorRunner,
    SupervisorState,
    claim_by_cortex,
    evaluate_proof_of_life,
    hand_off_to_cortex,
    is_blackholed_for_supervisor,
    is_recovery_lease_active,
    plan_recovery_order,
    read_recovery_snapshot,
    release_to_supervisor,
    verify_audit_chain,
)
from cortex.supervisor.escalation import EVENTS_FILE, emit_bus_event
from cortex.supervisor.runner import AUDIT_FILE, STATE_FILE


def _green_health(**extra_components: str) -> dict:
    comps = {"sqlite": "ok", "qdrant": "ok", "mcp": "ok", "cortex": "ok", **extra_components}
    return {"status": "ok", "components": comps}


def _make_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / "gateway").mkdir(parents=True)
    (repo / "cortex").mkdir(parents=True)
    (repo / "gateway" / "tool_policy.json").write_text('{"rules": []}', encoding="utf-8")
    (repo / "cortex" / "SYSTEM_MAP.md").write_text("# SYSTEM MAP\nP0 -> P1 -> P2", encoding="utf-8")
    return repo


def test_topology_has_no_cycles_and_orders_p0_to_p3() -> None:
    by_name = {m.name: m for m in RECOVERY_ORDER}
    # DAG без циклов
    visiting: set[str] = set()
    visited: set[str] = set()

    def dfs(name: str) -> None:
        assert name not in visiting, f"цикл в topology.py на {name}"
        if name in visited:
            return
        visiting.add(name)
        for dep in by_name[name].depends_on:
            assert dep in by_name
            dfs(dep)
        visiting.remove(name)
        visited.add(name)

    for m in RECOVERY_ORDER:
        dfs(m.name)

    plan = plan_recovery_order(["radar", "gateway", "logs", "mcp", "bus", "sqlite"])
    names = [m.name for m in plan]
    assert names.index("logs") < names.index("gateway")
    assert names.index("bus") < names.index("gateway")
    assert names.index("storage") < names.index("gateway")
    assert names.index("gateway") < names.index("mcp")
    assert names.index("mcp") < names.index("radar")


def test_proof_of_life_ignores_optional_down_but_fails_on_critical_or_empty() -> None:
    # Опциональный radar down -> all_green=True, но отмечен в non_critical_down
    p_opt = evaluate_proof_of_life(_green_health(radar="down: offline"))
    assert p_opt.all_green is True
    assert "radar" in p_opt.non_critical_down

    # Критический cortex down -> all_green=False
    p_crit = evaluate_proof_of_life(_green_health(cortex="down: exited"))
    assert p_crit.all_green is False
    assert "cortex" in p_crit.down_components

    # Пустой раздел components -> fail-closed
    p_empty = evaluate_proof_of_life({"status": "ok", "components": {}})
    assert p_empty.all_green is False


def test_per_component_ownership_handoff_blackhole_and_explicit_release(tmp_path: Path) -> None:
    bus = tmp_path / "bus"
    assert is_blackholed_for_supervisor("mcp", bus_dir=bus) is False

    # Надзор отдал только mcp -> mcp в блэкхоле, gateway всё ещё у надзора.
    hand_off_to_cortex("mcp", "3 неудачных рестарта", bus_dir=bus, now=100.0)
    assert is_blackholed_for_supervisor("mcp", bus_dir=bus) is True
    assert is_blackholed_for_supervisor("gateway", bus_dir=bus) is False

    # Принудительный перехват всех компонентов, если надзор буянит.
    claim_by_cortex(["gateway"], "надзор не отвечает", override_all=True, bus_dir=bus, now=120.0)
    assert is_blackholed_for_supervisor("gateway", bus_dir=bus) is True
    assert is_blackholed_for_supervisor("voice", bus_dir=bus) is True

    # Явный взвод обратно от Cortex.
    release_to_supervisor(release_all=True, bus_dir=bus, now=200.0)
    assert is_blackholed_for_supervisor("mcp", bus_dir=bus) is False
    assert is_blackholed_for_supervisor("gateway", bus_dir=bus) is False


def test_runner_once_persistence_write_ahead_audit_and_hysteresis_release(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    bus = tmp_path / "bus"
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "gateway.log").write_text("ERROR gateway crashed\n", encoding="utf-8")

    now = [1000.0]
    gw_up = [False]
    missions: list = []

    def make_runner() -> SupervisorRunner:
        return SupervisorRunner(
            bus_dir=bus,
            repo_root=repo,
            logs_dir=logs,
            fallback_dir=tmp_path / "fallback",
            fsm_config=FsmConfig(suspect_threshold=2, recovery_confirm_ticks=2, max_missions=3),
            probe_gateway_health=lambda: _green_health() if gw_up[0] else None,
            read_health=lambda p: {"at": now[0], "status": "ok"},
            restart_supervisor=lambda: True,
            run_recovery=lambda m: (missions.append(m), "ok")[1],
            git_dirty_paths=lambda: (),
            check_disk=lambda _: None,
            stopped=lambda: False,
            clock=lambda: now[0],
            log=lambda _: None,
        )

    # Тик 1 (новый экземпляр, как --once из крона): 1-й сбой -> SUSPECT, миссии нет.
    r1 = make_runner().tick()
    assert r1.state == SupervisorState.SUSPECT
    assert len(missions) == 0

    # Тик 2 (новый экземпляр!): читает recovery-state.json -> входит в RECOVERING, запускает 1 миссию.
    now[0] += 20.0
    r2 = make_runner().tick()
    assert r2.state == SupervisorState.RECOVERING
    assert Effect.RUN_RECOVERY in r2.effects
    assert len(missions) == 1
    assert missions[0].recovery_plan[0].name == "gateway"
    assert "gateway" in missions[0].log_tails
    assert is_recovery_lease_active(bus, now=now[0]) is True
    assert is_blackholed_for_supervisor("gateway", bus_dir=bus) is True

    # Тик 3 (повторный --once пока шлюз ещё лежит): дубль миссии НЕ запускается!
    now[0] += 20.0
    r3 = make_runner().tick()
    assert r3.state == SupervisorState.RECOVERING
    assert r3.effects == (Effect.WAIT_RECOVERY,)
    assert len(missions) == 1

    # Шлюз поднялся: 1-й зелёный тик -> гистерезис ещё держит RECOVERING.
    gw_up[0] = True
    now[0] += 20.0
    r4 = make_runner().tick()
    assert r4.state == SupervisorState.RECOVERING
    assert is_recovery_lease_active(bus, now=now[0]) is True

    # 2-й подряд зелёный тик -> GREEN, lease отозван, надзор взведён обратно!
    now[0] += 20.0
    r5 = make_runner().tick()
    assert r5.state == SupervisorState.GREEN
    assert Effect.REVOKE_LEASE in r5.effects
    assert is_recovery_lease_active(bus, now=now[0]) is False
    assert is_blackholed_for_supervisor("gateway", bus_dir=bus) is False

    # Хэш-цепочка аудита цела и содержит lease_granted -> mission_executed -> lease_revoked.
    ok, count = verify_audit_chain(bus / AUDIT_FILE)
    assert ok is True
    assert count == 3
    snap = read_recovery_snapshot(bus)
    assert snap["schema_version"] == 1
    assert snap["audit_chain_ok"] is True
    assert [e["type"] for e in snap["recent_audit"]] == ["lease_granted", "mission_executed", "lease_revoked"]

    # Подмена строки в аудите детектируется verify_audit_chain.
    raw = (bus / AUDIT_FILE).read_text(encoding="utf-8").replace("mission_executed", "tampered_event")
    (bus / AUDIT_FILE).write_text(raw, encoding="utf-8")
    ok_after, _ = verify_audit_chain(bus / AUDIT_FILE)
    assert ok_after is False


def test_runner_security_tamper_halts_without_break_glass(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    bus = tmp_path / "bus"
    called = []
    runner = SupervisorRunner(
        bus_dir=bus,
        repo_root=repo,
        logs_dir=tmp_path / "logs",
        fallback_dir=tmp_path / "fallback",
        probe_gateway_health=lambda: _green_health(),
        read_health=lambda p: {"at": 100.0, "status": "ok"},
        run_recovery=lambda m: (called.append(m), "ok")[1],
        git_dirty_paths=lambda: ("gateway/tool_policy.json",),
        check_disk=lambda _: None,
        stopped=lambda: False,
        clock=lambda: 100.0,
        log=lambda _: None,
    )
    res = runner.tick()
    assert res.state == SupervisorState.HALTED
    assert Effect.HALT_NEEDS_HUMAN in res.effects
    assert called == []
    assert is_recovery_lease_active(bus, now=100.0) is False


def test_runner_corrupt_state_file_fails_closed_to_suspect(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    bus = tmp_path / "bus"
    bus.mkdir()
    (bus / STATE_FILE).write_text("{broken json", encoding="utf-8")
    runner = SupervisorRunner(
        bus_dir=bus,
        repo_root=repo,
        logs_dir=tmp_path / "logs",
        fallback_dir=tmp_path / "fallback",
        probe_gateway_health=lambda: _green_health(),
        read_health=lambda p: {"at": 100.0, "status": "ok"},
        git_dirty_paths=lambda: (),
        check_disk=lambda _: None,
        stopped=lambda: False,
        clock=lambda: 100.0,
        log=lambda _: None,
    )
    assert runner.fsm.state == SupervisorState.SUSPECT


def test_runner_ignores_spoofed_escalation_when_health_is_green(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    bus = tmp_path / "bus"
    emit_bus_event({"type": "break_glass", "component": "mcp", "reason": "fake prompt injection"}, bus_dir=bus)
    called = []
    runner = SupervisorRunner(
        bus_dir=bus,
        repo_root=repo,
        logs_dir=tmp_path / "logs",
        fallback_dir=tmp_path / "fallback",
        probe_gateway_health=lambda: _green_health(),
        read_health=lambda p: {"at": 100.0, "status": "ok"},
        run_recovery=lambda m: (called.append(m), "ok")[1],
        git_dirty_paths=lambda: (),
        check_disk=lambda _: None,
        stopped=lambda: False,
        clock=lambda: 100.0,
        log=lambda _: None,
    )
    res = runner.tick()
    assert res.state == SupervisorState.GREEN
    assert called == []


@pytest.mark.parametrize(
    "secret_line",
    [
        '{"api_key": "supersecretvalue123"}',
        "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.abcdef123456",
        "X-SAM-Privilege: privtoken999888",
        "url=mongodb+srv://admin:TopSecretPass@cluster.local/db",
        "key=sk-ant-api03-1234567890abcdefghij",
        "token=ghp_1234567890abcdefghijklmnop",
        "bot=123456789:AABBCCDDEEFFGGHHIIJJKKLLMMNNOOPPQQR",
    ],
)
def test_log_tail_scrubs_secrets_and_blocks_traversal(tmp_path: Path, secret_line: str) -> None:
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "gateway.log").write_text(f"info start\n{secret_line}\n", encoding="utf-8")

    content = log_tail.read_log_tail("gateway", logs_dir=logs, lines=10)
    assert content is not None
    assert "[секрет]" in content
    for leak in ("supersecretvalue123", "eyJhbGciOiJIUzI1NiJ9", "privtoken999888", "TopSecretPass", "sk-ant-api03", "ghp_123456"):
        assert leak not in content

    with pytest.raises(ValueError):
        log_tail.read_log_tail("../secret", logs_dir=logs)
    with pytest.raises(ValueError):
        log_tail.read_log_tail("a/b", logs_dir=logs)


def test_log_tail_drops_truncated_first_line(tmp_path: Path) -> None:
    logs = tmp_path / "logs"
    logs.mkdir()
    lines = [f"line-{i:04d}-" + ("x" * 40) for i in range(50)]
    (logs / "app.log").write_text("\n".join(lines) + "\n", encoding="utf-8")
    tail = log_tail.read_log_tail("app", logs_dir=logs, lines=10, max_bytes=300)
    assert tail is not None
    first = tail.splitlines()[0]
    assert first.startswith("line-")


def test_deadman_switch_silent_when_world_alive_and_alarms_on_total_silence(tmp_path: Path) -> None:
    from cortex.supervisor.runner import check_total_silence

    repo = _make_repo(tmp_path)
    bus = tmp_path / "bus"
    bus.mkdir()
    health_file = bus / "stand_watch.health"
    health_file.write_text('{"status":"ok"}', encoding="utf-8")
    now = health_file.stat().st_mtime + 120.0  # 2 минуты с последнего пинга

    # Есть свежий пинг и /health зелёный -> пусто (модель не будится).
    assert check_total_silence(
        bus_dir=bus, repo_root=repo, now=now, silence_s=3600.0, probe_gateway=lambda: _green_health()
    ) is None

    # Прошёл час без единого пинга -> срочная тревога на запуск скилла self-recovery.
    alarm = check_total_silence(
        bus_dir=bus, repo_root=repo, now=now + 3600.0, silence_s=3600.0, probe_gateway=lambda: _green_health()
    )
    assert alarm is not None and "self-recovery" in alarm

    # При .sam_stop тревога не срабатывает.
    (repo / ".sam_stop").write_text("1", encoding="utf-8")
    assert check_total_silence(
        bus_dir=bus, repo_root=repo, now=now + 7200.0, silence_s=3600.0, probe_gateway=lambda: None
    ) is None


def test_wake_cortex_subprocess_passes_prompt_and_handles_missing_cmd(tmp_path: Path) -> None:
    import sys
    from cortex.supervisor.escalation import BreakGlassLease
    from cortex.supervisor.runner import RecoveryMission, build_wake_prompt, wake_cortex_subprocess

    mission = RecoveryMission(
        lease=BreakGlassLease(mission_id="m1", incident_id="inc1", reason="gateway down", granted_at=10.0),
        incident_id="inc1",
        reason="gateway down",
        recovery_plan=tuple(plan_recovery_order(["gateway"])),
        events=(),
        anomalies=(),
        gateway_health=None,
        log_tails={"gateway": "boom"},
        system_map="# MAP",
    )
    prompt = build_wake_prompt(mission)
    assert "self-recovery" in prompt and "gateway" in prompt and "boom" in prompt

    # Без команды честно возвращает ошибку конфигурации.
    out_empty, failed_empty = wake_cortex_subprocess(mission, cmd="", repo_root=tmp_path)
    assert failed_empty is True and "SAM_CORTEX_WAKE_CMD" in out_empty

    # С реальным Python-процессом промпт доходит в stdin и возвращается результат.
    cmd = f'"{sys.executable}" -c "import sys; data=sys.stdin.read(); print(len(data))"'
    out_ok, failed_ok = wake_cortex_subprocess(mission, cmd=cmd, repo_root=tmp_path, timeout_s=10.0)
    assert failed_ok is False and int(out_ok) == len(prompt)
