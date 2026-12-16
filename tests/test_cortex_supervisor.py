"""Тесты автономного надзора, 3-уровневой эскалации, взаимного контроля и детекции аномалий (ADR-030, #34)."""
from __future__ import annotations

import json

import pytest

from cortex.supervisor import (
    Action,
    EscalationPolicy,
    RecoveryState,
    Severity,
    check_security_perimeter,
    check_supervisor_health,
    decide_recovery,
)
from cortex.supervisor.escalation import EVENTS_FILE, emit_bus_event


def test_escalation_ladder_restart_then_escalate_then_reset():
    policy = EscalationPolicy(max_restarts=2, base_backoff_s=10.0, max_backoff_s=60.0)
    st = RecoveryState()

    # Попытка 1 -> RESTART
    assert decide_recovery("mcp", False, 100.0, st, policy) == Action.RESTART
    # Внутри backoff -> NONE
    assert decide_recovery("mcp", False, 105.0, st, policy) == Action.NONE
    # После backoff -> попытка 2 -> RESTART
    assert decide_recovery("mcp", False, 111.0, st, policy) == Action.RESTART
    # Попытки исчерпаны -> эскалация в Cortex (ровно один раз)
    assert decide_recovery("mcp", False, 140.0, st, policy) == Action.ESCALATE_CORTEX
    assert decide_recovery("mcp", False, 160.0, st, policy) == Action.NONE

    # Служба поднялась -> счётчики сброшены
    assert decide_recovery("mcp", True, 170.0, st, policy) == Action.NONE
    assert st.failures == {} and st.escalated == set()


def test_break_glass_granted_on_bus_failure_and_revoked_on_channel_return():
    st = RecoveryState()
    act = decide_recovery("gateway", False, 100.0, st, bus_healthy=False, channel_to_human_alive=False)
    assert act == Action.BREAK_GLASS
    assert st.lease is not None and st.lease.active is True and st.lease.audit_required is True
    mission_id = st.lease.mission_id

    # Повторный тик держит ту же одну миссию и не флудит шину повторным BREAK_GLASS
    assert decide_recovery("gateway", False, 110.0, st, bus_healthy=False, channel_to_human_alive=False) == Action.NONE
    assert st.lease.mission_id == mission_id

    # Канал и шина вернулись -> права автоматически снимаются
    assert decide_recovery("gateway", True, 200.0, st, bus_healthy=True, channel_to_human_alive=True) == Action.NONE
    assert st.lease.active is False and st.lease.revoked_at == 200.0


def test_break_glass_on_critical_anomaly_without_human_channel():
    st = RecoveryState()
    act = decide_recovery(
        "gateway", False, 50.0, st,
        channel_to_human_alive=False,
        critical_anomaly="tool_policy_corrupt",
    )
    assert act == Action.BREAK_GLASS
    assert st.lease is not None and "tool_policy_corrupt" in st.lease.reason


@pytest.mark.parametrize("doc, now, expected_code", [
    (None, 100.0, "supervisor_missing"),
    ({"at": 50.0, "status": "ok"}, 100.0, "supervisor_unhealthy"),
    ({"at": 99.0, "status": "degraded"}, 100.0, "supervisor_unhealthy"),
    ({"at": 99.0, "status": "ok"}, 100.0, None),
])
def test_mutual_watchdog_cortex_checks_supervisor_health(doc, now, expected_code):
    got = check_supervisor_health(doc, now, stale_s=10.0)
    if expected_code is None:
        assert got is None
    else:
        assert got is not None and got.code == expected_code and got.severity == Severity.CRITICAL


def test_security_perimeter_detects_missing_corrupt_and_tampered_files(tmp_path):
    # Отсутствует tool_policy.json + шина недоступна + грязный common/access.py
    anomalies = check_security_perimeter(
        tmp_path, dirty_paths=["common/access.py", "README.md"], bus_writable=False
    )
    codes = {a.code for a in anomalies}
    assert {"bus_unavailable", "tool_policy_missing", "security_files_modified"} <= codes

    # Валидный tool_policy.json + чистый git + живая шина -> 0 аномалий
    (tmp_path / "gateway").mkdir()
    (tmp_path / "gateway" / "tool_policy.json").write_text('{"deny": ["rm -rf"]}', encoding="utf-8")
    assert check_security_perimeter(tmp_path, dirty_paths=["README.md"], bus_writable=True) == []


def test_emit_bus_event_writes_jsonl_to_single_bus(tmp_path):
    ok = emit_bus_event({"type": "escalate", "component": "mcp"}, bus_dir=tmp_path)
    assert ok is True
    lines = (tmp_path / EVENTS_FILE).read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 1 and json.loads(lines[0])["component"] == "mcp"


def test_stand_watch_supervisor_bridge_escalates_and_emits_anomalies(tmp_path):
    from cortex.supervisor import hand_off_to_cortex, is_blackholed_for_supervisor, release_to_supervisor
    from scripts import stand_watch

    (tmp_path / "gateway").mkdir()
    (tmp_path / "gateway" / "tool_policy.json").write_text('{"deny": ["rm -rf"]}', encoding="utf-8")
    bus_dir = tmp_path / "bus"

    now = [100.0]
    events: list[dict] = []
    bridge = stand_watch.SupervisorBridge(
        repo_root=tmp_path,
        policy=EscalationPolicy(max_restarts=1, base_backoff_s=5.0, max_backoff_s=10.0),
        emit=lambda ev: events.append(ev) or True,
        read_log=lambda comp: f"tail:{comp}",
        hand_off=lambda comp, reason: hand_off_to_cortex(comp, reason, bus_dir=bus_dir, now=now[0]),
        is_blackholed=lambda comp: is_blackholed_for_supervisor(comp, bus_dir=bus_dir),
        clock=lambda: now[0],
        log=lambda _: None,
    )

    # Попытка 1 (RESTART) -> в шину эскалации ещё не пишем
    assert bridge.tick({"gateway": "up", "mcp": "down"}) == []
    # Попытка 2 (исчерпали max_restarts=1) -> ESCALATE_CORTEX + перевод mcp в helpless (блэкхол)
    now[0] = 110.0
    out = bridge.tick({"gateway": "up", "mcp": "down"})
    assert len(out) == 1 and out[0]["type"] == "escalate_cortex" and out[0]["component"] == "mcp"
    assert out[0]["log_tail"] == "tail:mcp"
    assert is_blackholed_for_supervisor("mcp", bus_dir=bus_dir) is True
    assert is_blackholed_for_supervisor("gateway", bus_dir=bus_dir) is False

    # Повреждение контура при упавшем шлюзе -> security_anomaly + BREAK_GLASS
    now[0] = 120.0
    out2 = bridge.tick({"gateway": "down", "mcp": "down"}, dirty_paths=("common/access.py",))
    types = {e["type"] for e in out2}
    assert {"security_anomaly", "break_glass"} <= types
    assert bridge.state.lease is not None and bridge.state.lease.active is True

    # Cortex явно взводит надзор обратно -> канал и чистота вернулись -> BreakGlassLease снят
    release_to_supervisor(release_all=True, bus_dir=bus_dir, now=125.0)
    now[0] = 130.0
    bridge.tick({"gateway": "up", "mcp": "up"}, dirty_paths=())
    assert bridge.state.lease.active is False

