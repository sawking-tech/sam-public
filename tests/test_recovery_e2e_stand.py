"""End-to-end сценарий автономного восстановления на живом локальном контуре (#45, ADR-030).

Проверяет всю цепочку целиком без моков файловой шины и HTTP:
1. Поднят реальный локальный HTTP `/health` сервер (имитирует шлюз).
2. `stand_watch.SupervisorBridge` видит падение компонента, делает `max_restarts`, переводит компонент
   в `helpless` (`BUS_DIR/control-ownership.json` — блэкхол для надзора) и пишет событие с `log_tail`
   в `BUS_DIR/supervisor-events.jsonl`.
3. `cortex.supervisor.SupervisorRunner` (в режиме `--once`, каждый тик с новым экземпляром) перехватывает
   инцидент, проверяет реальный HTTP `/health`, фиксирует `recovery.lease.json`, `recovery-state.json`
   и write-ahead SHA-256 аудит `recovery-audit.jsonl`, запускает миссию восстановления с `WorkingBoard`.
4. После возврата HTTP `/health` к `200 ok` (гистерезис 3 подряд зелёных тика) Cortex снимает
   `BreakGlassLease`, явно взводит надзор обратно (`release_to_supervisor`), цепочка аудита валидна
   (`verify_audit_chain == True`), и снимок `read_recovery_snapshot` согласован.
"""
from __future__ import annotations

import http.server
import json
import socketserver
import threading
from pathlib import Path

from common import bus_health
from cortex.core.working_board import WorkingBoard
from cortex.supervisor import (
    Effect,
    EscalationPolicy,
    FsmConfig,
    SupervisorRunner,
    SupervisorState,
    hand_off_to_cortex,
    is_blackholed_for_supervisor,
    is_recovery_lease_active,
    read_recovery_snapshot,
    verify_audit_chain,
)
from cortex.supervisor.escalation import emit_bus_event
from cortex.supervisor.runner import AUDIT_FILE, probe_gateway_health_http
from scripts import stand_watch


def test_e2e_stand_failure_handoff_recovery_and_return_to_green(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "gateway").mkdir(parents=True)
    (repo / "cortex").mkdir(parents=True)
    (repo / "gateway" / "tool_policy.json").write_text('{"rules": []}', encoding="utf-8")
    (repo / "cortex" / "SYSTEM_MAP.md").write_text("# MAP\nP0 -> P1 -> P2", encoding="utf-8")

    bus = tmp_path / "bus"
    bus.mkdir()
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "gateway.log").write_text("INFO boot\nERROR port 8000 bind failed\n", encoding="utf-8")

    # Реальный локальный HTTP-сервер /health с переключаемым состоянием.
    health_state = {"alive": True, "components": {"sqlite": "ok", "qdrant": "ok", "cortex": "ok", "mcp": "ok"}}

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if not health_state["alive"]:
                self.send_response(503)
                self.end_headers()
                return
            payload = json.dumps({"status": "ok", "components": health_state["components"]}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args) -> None:
            return

    server = socketserver.TCPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        health_url = f"http://127.0.0.1:{port}/health"
        now = [1000.0]

        # Записываем живой пульс stand_watch.health
        bus_health.write(bus / "stand_watch.health", {"at": now[0], "status": "ok", "parts": {"loop": True}})

        # 1. Надзор: падение gateway + исчерпание max_restarts=1 -> перевод в helpless и событие в шину.
        bridge = stand_watch.SupervisorBridge(
            repo_root=repo,
            policy=EscalationPolicy(max_restarts=1, base_backoff_s=5.0, max_backoff_s=10.0),
            emit=lambda ev: emit_bus_event(ev, bus_dir=bus),
            read_log=lambda comp: f"tail:{comp}",
            hand_off=lambda comp, reason: hand_off_to_cortex(comp, reason, bus_dir=bus, now=now[0]),
            is_blackholed=lambda comp: is_blackholed_for_supervisor(comp, bus_dir=bus),
            clock=lambda: now[0],
            log=lambda _: None,
        )

        health_state["alive"] = False
        assert bridge.tick({"gateway": "down", "mcp": "up"}) == []
        now[0] += 10.0
        bus_health.write(bus / "stand_watch.health", {"at": now[0], "status": "ok", "parts": {"loop": True}})
        emitted = bridge.tick({"gateway": "down", "mcp": "up"})
        assert len(emitted) == 1 and emitted[0]["type"] == "break_glass"
        assert is_blackholed_for_supervisor("gateway", bus_dir=bus) is True
        # Повторный тик надзора по gateway уже в блэкхоле (не спамит события).
        now[0] += 10.0
        assert bridge.tick({"gateway": "down", "mcp": "up"}) == []

        # 2. Автономный Cortex (новые экземпляры, как --once из крона) подхватывает аварию.
        board = WorkingBoard(path=bus / "cortex-board.json", max_chars=4000)
        board.put("sys_map", "P0->P1->P2", pinned=True, position="top")
        board.save()

        missions_ran: list[str] = []

        def _fake_recovery(mission) -> str:
            missions_ran.append(mission.lease.mission_id)
            # Имитируем успешную починку шлюза миссией Cortex
            health_state["alive"] = True
            return "restarted gateway"

        def _make_runner() -> SupervisorRunner:
            return SupervisorRunner(
                bus_dir=bus,
                repo_root=repo,
                logs_dir=logs,
                fallback_dir=tmp_path / "fallback",
                fsm_config=FsmConfig(suspect_threshold=2, recovery_confirm_ticks=3, max_missions=3),
                probe_gateway_health=lambda: probe_gateway_health_http(health_url, timeout_s=2.0),
                git_dirty_paths=lambda: (),
                check_disk=lambda _: None,
                stopped=lambda: False,
                clock=lambda: now[0],
                log=lambda _: None,
                run_recovery=_fake_recovery,
            )

        # Явная эскалация из шины -> сразу RECOVERING + RUN_RECOVERY (без debounce).
        bus_health.write(bus / "stand_watch.health", {"at": now[0], "status": "ok", "parts": {"loop": True}})
        r1 = _make_runner().tick()
        assert r1.state == SupervisorState.RECOVERING
        assert Effect.RUN_RECOVERY in r1.effects
        assert len(missions_ran) == 1
        assert is_recovery_lease_active(bus, now=now[0]) is True

        # 3. Шлюз уже отвечает 200 ok: требуются 3 подряд зелёных тика (гистерезис).
        for tick_idx in range(2):
            now[0] += 5.0
            bus_health.write(bus / "stand_watch.health", {"at": now[0], "status": "ok", "parts": {"loop": True}})
            r_mid = _make_runner().tick()
            assert r_mid.state == SupervisorState.RECOVERING, f"ожидали гистерезис на тике {tick_idx + 1}"
            assert is_recovery_lease_active(bus, now=now[0]) is True

        # 3-й подряд зелёный тик -> GREEN, BreakGlassLease снят, надзор явно взведён обратно!
        now[0] += 5.0
        bus_health.write(bus / "stand_watch.health", {"at": now[0], "status": "ok", "parts": {"loop": True}})
        r_ok = _make_runner().tick()
        assert r_ok.state == SupervisorState.GREEN
        assert Effect.REVOKE_LEASE in r_ok.effects
        assert is_recovery_lease_active(bus, now=now[0]) is False
        assert is_blackholed_for_supervisor("gateway", bus_dir=bus) is False

        # 4. Проверяем целостность SHA-256 аудита и снимок для GET /sam/stand/recovery.
        chain_ok, chain_len = verify_audit_chain(bus / AUDIT_FILE)
        assert chain_ok is True and chain_len == 3
        snap = read_recovery_snapshot(bus)
        assert snap["state"] == "green"
        assert snap["audit_chain_ok"] is True
        assert [e["type"] for e in snap["recent_audit"]] == ["lease_granted", "mission_executed", "lease_revoked"]
    finally:
        server.shutdown()
        server.server_close()
