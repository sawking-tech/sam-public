"""Параметризованные тесты внешнего Супервизора (`supervisor/` и `SupervisorRunner`)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from supervisor import (
    BUILTIN_SERVICE_NAMES,
    CRITICAL_SECURITY_PATHS,
    EVENTS_FILE,
    GREEN_STREAK_AUTO_CLEAR,
    Action,
    EscalationPolicy,
    PluginRegistry,
    ProbeContext,
    ProbeSpec,
    ServiceFailureState,
    backoff_s,
    check_disk_space,
    check_security_perimeter,
    clear_helpless,
    decide_action,
    emit_bus_event,
    evaluate_probe,
    is_critical_component,
    is_helpless,
    list_plugin_files,
    load_state,
    mark_helpless,
    plan_recovery_order,
    read_ownership,
    read_recent_events,
    read_supervisor_snapshot,
    record_health,
    register_plugin_file,
    resolve_watch_plan,
    setup_supervisor_logger,
    unregister_plugin_file,
)
from supervisor.runner import SupervisorRunner


@pytest.mark.parametrize("fail_count, expected", [
    (0, 0.0),
    (1, 10.0),
    (2, 20.0),
    (3, 40.0),
    (10, 120.0),
])
def test_backoff_s_respects_exponential_cap(fail_count: int, expected: float) -> None:
    policy = EscalationPolicy(max_retries=3, backoff_base_s=10.0, backoff_max_s=120.0)
    assert backoff_s(fail_count, policy) == expected


@pytest.mark.parametrize("fail_count, last_retry_ts, escalated, now, expected", [
    (0, 0.0, False, 100.0, Action.NOOP),
    (1, 0.0, False, 100.0, Action.RETRY),
    (1, 95.0, False, 100.0, Action.NOOP),
    (2, 80.0, False, 100.0, Action.RETRY),
    (4, 95.0, False, 100.0, Action.MARK_HELPLESS),
    (5, 95.0, True, 200.0, Action.NOOP),
])
def test_decide_action_transitions(
    fail_count: int, last_retry_ts: float, escalated: bool, now: float, expected: Action,
) -> None:
    policy = EscalationPolicy(max_retries=3, backoff_base_s=10.0, backoff_max_s=120.0)
    state = ServiceFailureState(fail_count=fail_count, last_retry_ts=last_retry_ts, escalated=escalated)
    assert decide_action(state, policy, now=now) is expected


def test_ownership_helpless_and_auto_clear_on_green_streak(tmp_path: Path) -> None:
    bus = tmp_path / "bus"
    assert not is_helpless(bus, "mcp")
    assert record_health(bus, "mcp", healthy=True) is None

    entry = mark_helpless(bus, "mcp", reason="порт :3000 молчит", fail_count=4, log_tail="err", now=100.0)
    assert entry["mode"] == "helpless"
    assert entry["green_streak"] == 0
    assert is_helpless(bus, "mcp")

    # Первая зелёная проверка увеличивает streak, но не снимает helpless
    first = record_health(bus, "mcp", healthy=True, now=110.0)
    assert first == {"cleared": False, "component": "mcp", "green_streak": 1, "ts": 110.0}
    assert is_helpless(bus, "mcp")

    # Красная проверка сбрасывает серию в 0
    reset = record_health(bus, "mcp", healthy=False, now=120.0)
    assert reset == {"cleared": False, "component": "mcp", "green_streak": 0, "ts": 120.0}
    assert read_ownership(bus)["mcp"]["green_streak"] == 0

    # Две подряд зелёные проверки снимают helpless автоматически
    for i in range(GREEN_STREAK_AUTO_CLEAR - 1):
        res = record_health(bus, "mcp", healthy=True, now=130.0 + i)
        assert res is not None and not res["cleared"]
    cleared = record_health(bus, "mcp", healthy=True, now=140.0)
    assert cleared == {
        "cleared": True,
        "component": "mcp",
        "green_streak": GREEN_STREAK_AUTO_CLEAR,
        "ts": 140.0,
    }
    assert not is_helpless(bus, "mcp")
    assert read_ownership(bus) == {}


def test_clear_helpless_explicit(tmp_path: Path) -> None:
    bus = tmp_path / "bus"
    assert not clear_helpless(bus, "gateway")
    mark_helpless(bus, "gateway", reason="crashed", now=10.0)
    assert clear_helpless(bus, "gateway")
    assert not is_helpless(bus, "gateway")


def test_emit_bus_event_rotates_and_reads_recent(tmp_path: Path) -> None:
    bus = tmp_path / "bus"
    for idx in range(5):
        emit_bus_event(bus, {"event": "service_helpless", "idx": idx, "pad": "x" * 60}, rotate_bytes=220)

    assert (bus / f"{EVENTS_FILE}.1").is_file()
    recent = read_recent_events(bus, limit=10)
    assert recent and recent[-1]["idx"] == 4


def test_topology_recovery_order_and_critical_flags() -> None:
    ordered = [s.name for s in plan_recovery_order(["voice", "custom_worker", "gateway", "mongo", "mcp", "logs"])]
    assert ordered == ["logs", "storage", "gateway", "mcp", "voice", "custom_worker"]
    assert is_critical_component("gateway")
    assert is_critical_component("cortex")
    assert not is_critical_component("radar")


def test_security_perimeter_and_snapshot_states(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    bus = tmp_path / "bus"
    (repo / "gateway").mkdir(parents=True)
    (repo / "gateway" / "tool_policy.json").write_text('{"rules": []}', encoding="utf-8")
    (repo / "config").mkdir()
    (repo / "config" / "features.json").write_text('{"deps": {}}', encoding="utf-8")
    key = tmp_path / "privilege.key"
    key.write_text("priv-ok", encoding="utf-8")

    assert check_security_perimeter(repo, privilege_key_file=key) == []
    assert check_disk_space(repo, min_free_mb=1) is None

    clean_snap = read_supervisor_snapshot(bus_dir=bus, repo_root=repo, dirty_paths=[])
    assert clean_snap["schema_version"] == 2
    assert clean_snap["state"] == "green"
    assert clean_snap["helpless"] == {}

    tamper_file = next(iter(CRITICAL_SECURITY_PATHS))
    bad = check_security_perimeter(repo, dirty_paths=[tamper_file], privilege_key_file=key)
    assert [a.code for a in bad] == ["security_files_modified"]

    mark_helpless(bus, "mcp", reason="timeout", fail_count=4, now=100.0)
    degraded_snap = read_supervisor_snapshot(bus_dir=bus, repo_root=repo, dirty_paths=[])
    assert degraded_snap["state"] == "degraded"
    assert "mcp" in degraded_snap["helpless"]


def test_supervisor_runner_helpless_and_auto_clear_flow(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    bus = tmp_path / "bus"
    (repo / "gateway").mkdir(parents=True)
    (repo / "gateway" / "tool_policy.json").write_text('{"rules": []}', encoding="utf-8")

    now = [1000.0]
    emitted: list[dict] = []
    bridge = SupervisorRunner(
        repo_root=repo,
        bus_dir=bus,
        policy=EscalationPolicy(max_retries=2, backoff_base_s=10.0, backoff_max_s=60.0, green_streak_to_clear=2),
        emit=lambda ev: (emitted.append(ev), True)[1],
        read_log=lambda comp: f"tail:{comp}:ConnectionRefused",
        clock=lambda: now[0],
        log=lambda _msg: None,
    )

    down_snap = {"gateway": "up", "mcp": "down"}
    # Попытки 1 и 2: RETRY с учётом backoff, сервис ещё не в helpless
    bridge.tick(down_snap)
    assert not is_helpless(bus, "mcp")
    now[0] += 15.0
    bridge.tick(down_snap)
    assert not is_helpless(bus, "mcp")

    # Попытка 3 (> max_retries=2): переводим в helpless и пишем событие в шину
    now[0] += 30.0
    events = bridge.tick(down_snap)
    assert is_helpless(bus, "mcp")
    assert any(ev.get("event") == "service_helpless" and ev.get("component") == "mcp" for ev in events)
    assert any("ConnectionRefused" in ev.get("log_tail", "") for ev in events if ev.get("component") == "mcp")

    # Пока mcp красный и уже в helpless, повторные тики не дублируют событие
    now[0] += 30.0
    assert bridge.tick(down_snap) == []

    # Первый зелёный тик: счётчик 1/2, ещё в helpless
    up_snap = {"gateway": "up", "mcp": "up"}
    now[0] += 15.0
    assert bridge.tick(up_snap) == []
    assert is_helpless(bus, "mcp")

    # Второй зелёный тик: автоснятие helpless и событие service_recovered
    now[0] += 15.0
    rec_events = bridge.tick(up_snap)
    assert not is_helpless(bus, "mcp")
    assert any(
        ev.get("event") == "service_recovered" and ev.get("component") == "mcp" and ev.get("green_streak") == 2
        for ev in rec_events
    )
    assert json.loads((bus / "supervisor-ownership.json").read_text(encoding="utf-8")) == {}


def test_plugin_registry_respects_features_apps_and_dropin(tmp_path: Path) -> None:
    from common.features import FeatureCatalog

    repo = tmp_path / "repo"
    (repo / "config" / "supervisor.d").mkdir(parents=True)
    (repo / "data" / "apps" / "notes").mkdir(parents=True)
    (repo / "config" / "features.json").write_text(
        json.dumps(
            {
                "features": {
                    "radar": {"enabled": False},
                    "apps": {"enabled": True},
                },
                "dependencies": {
                    "docker": {"enabled": True},
                    "mongo": {"enabled": True},
                    "qdrant": {"enabled": True},
                    "mcp": {"enabled": True},
                    "embedder": {"enabled": False},
                    "voice": {"enabled": False},
                    "tts": {"enabled": False},
                },
            }
        ),
        encoding="utf-8",
    )
    (repo / "data" / "apps" / "notes" / "app.json").write_text(
        json.dumps({"id": "notes", "name": "Notes", "runtime": "docker", "wanted": "running"}),
        encoding="utf-8",
    )
    (repo / "config" / "supervisor.d" / "_ignored.json").write_text(
        json.dumps({"name": "ignored", "probe": {"type": "tcp", "port": 1}}),
        encoding="utf-8",
    )
    (repo / "config" / "supervisor.d" / "redis.json").write_text(
        json.dumps(
            {
                "name": "db:redis",
                "tier": "P2",
                "role": "кэш Redis",
                "probe": {"type": "command", "cmd": "redis-cli ping", "expect_contains": "PONG"},
                "restart": {"type": "docker_container", "container": "sam-redis"},
            }
        ),
        encoding="utf-8",
    )

    env = {"SAM_STORE": "mongo", "QDRANT_URL": "http://127.0.0.1:6333"}
    cat = FeatureCatalog(path=repo / "config" / "features.json", environ=env)
    plan = resolve_watch_plan(repo, environ=env, catalog=cat)
    active_names = {p.name for p in plan.active}

    assert {"docker:sam-mongo", "docker:sam-qdrant", "gateway", "cortex", "mcp", "db:redis"} <= active_names
    assert {"docker:sam-app-notes", "docker:sam-app-notes-edge"} <= active_names
    assert "ignored" not in active_names
    assert "embedder" in plan.disabled
    assert "radar" in plan.disabled
    assert plan.docker_needed is True


@pytest.mark.parametrize("builtin_name", sorted(BUILTIN_SERVICE_NAMES))
def test_builtin_services_cannot_be_removed_or_overridden(tmp_path: Path, builtin_name: str) -> None:
    repo = tmp_path / "repo"
    plugins_dir = repo / "config" / "supervisor.d"
    plugins_dir.mkdir(parents=True)
    (repo / "config" / "features.json").write_text(
        json.dumps(
            {
                "features": {"radar": {"enabled": True}, "apps": {"enabled": True}},
                "dependencies": {"docker": {"enabled": True}, "mongo": {"enabled": True}, "qdrant": {"enabled": True}},
            }
        ),
        encoding="utf-8",
    )

    reg = PluginRegistry()
    with pytest.raises(ValueError):
        reg.unregister(builtin_name)
    with pytest.raises(ValueError):
        unregister_plugin_file(builtin_name, plugins_dir)
    with pytest.raises(ValueError):
        register_plugin_file({"name": builtin_name, "probe": {"type": "tcp", "port": 1}}, plugins_dir)

    # Даже при ручной подкладке JSON в config/supervisor.d/ базовая служба защищена
    (plugins_dir / "override.json").write_text(
        json.dumps({"name": builtin_name, "enabled": False, "probe": {"type": "tcp", "port": 1}}),
        encoding="utf-8",
    )
    env = {"SAM_STORE": "mongo", "QDRANT_URL": "http://127.0.0.1:6333"}
    plan = reg.resolve(repo, environ=env, plugins_dir=plugins_dir)
    assert any(builtin_name in err for err in plan.errors)
    assert any(pl.name == builtin_name and pl.source == "builtin" for pl in plan.active)


@pytest.mark.parametrize(
    "probe_spec, expected_status",
    [
        (ProbeSpec("http", {"url": "http://svc/health", "expect_path": "service.state", "status_map": {"alive": "up", "bad": "down"}}), "up"),
        (ProbeSpec("http", {"url": "http://svc/health", "expect_path": "service.state", "status_map": {"other": "up"}}), "down"),
        (ProbeSpec("http", {"url": "http://svc/health", "expect_path": "service.state", "expect_in": ["alive", "ok"]}), "up"),
        (ProbeSpec("http", {"url": "http://svc/health", "expect_contains": "alive", "expect_regex": r"ready.*42"}), "up"),
        (ProbeSpec("http", {"url": "http://svc/nocontent", "expect_status": [204, 401]}), "up"),
        (ProbeSpec("command", {"cmd": "redis-cli ping", "ok_exit_codes": [0, 2], "expect_contains": "PONG"}), "up"),
        (ProbeSpec("command", {"cmd": "bad-cmd", "expect_contains": "PONG"}), "down"),
        (ProbeSpec("pulse", {"file": "ext.health", "ts_field": "timestamp", "status_field": "state", "ok_values": ["alive"], "stale_s": 30}), "up"),
        (ProbeSpec("pulse", {"file": "stale.health", "ts_field": "timestamp", "status_field": "state", "ok_values": ["alive"], "stale_s": 30}), "down"),
    ],
)
def test_probe_contract_normalization(tmp_path: Path, probe_spec: ProbeSpec, expected_status: str) -> None:
    def _fetch(url: str, _timeout: float):
        if url.endswith("/nocontent"):
            return 204, None, "", ""
        body = {"service": {"state": "alive"}, "msg": "ready 42"}
        return 200, body, "", json.dumps(body)

    def _run_cmd(cmd: str, _cwd: Path, _timeout: float):
        if "redis-cli" in str(cmd):
            return 2, "PONG\n", ""
        return 0, "ERR\n", ""

    def _read_pulse(_bus: Path, filename: str):
        if filename == "ext.health":
            return {"timestamp": "2026-12-18T00:00:50Z", "state": "alive"}
        return {"timestamp": "2026-12-18T00:00:00Z", "state": "alive"}

    # 2026-12-18T00:01:00Z == 1797552060.0
    from datetime import datetime, timezone

    now_ts = datetime(2026, 12, 18, 0, 1, 0, tzinfo=timezone.utc).timestamp()
    ctx = ProbeContext(
        repo_root=tmp_path,
        bus_dir=tmp_path / "bus",
        now=now_ts,
        fetch_http=_fetch,
        run_command=_run_cmd,
        read_pulse=_read_pulse,
    )
    res = evaluate_probe("ext", probe_spec, ctx)
    assert res.status == expected_status


def test_supervisor_state_persistence_periodic_pings_and_log(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    bus = tmp_path / "bus"
    (repo / "gateway").mkdir(parents=True)
    (repo / "gateway" / "tool_policy.json").write_text('{"rules": []}', encoding="utf-8")
    log_file = tmp_path / "logs" / "supervisor.log"
    logger = setup_supervisor_logger(log_file, stream=False, name="test.sam.supervisor")

    now = [1000.0]
    pings: list[dict] = []
    restarts: list[str] = []
    emitted: list[dict] = []
    policy = EscalationPolicy(
        max_retries=1,
        first_retry_delay_s=0.0,
        backoff_base_s=10.0,
        backoff_max_s=60.0,
        ping_interval_s=300.0,
        green_streak_to_clear=2,
    )

    bridge1 = SupervisorRunner(
        repo_root=repo,
        bus_dir=bus,
        policy=policy,
        emit=lambda ev: (emitted.append(ev), True)[1],
        read_log=lambda comp: f"err:{comp}:token=sk-secret-value-1234567890",
        clock=lambda: now[0],
        logger=logger,
        restart_fn=lambda pl, _ds: (restarts.append(pl.name), (1, "err apikey=sk-secret-xyz123456789"))[1],
        ping_cortex_fn=lambda ev: (pings.append(ev), (True, "ok"))[1],
        check_disk=False,
    )
    bridge1.tick({"mcp": "down"})
    assert restarts == ["mcp"]
    persisted1 = load_state(bus)
    assert persisted1.services["mcp"].retry_attempts == 1
    assert persisted1.services["mcp"].consecutive_failures == 1

    # Симулируем рестарт самого Супервизора: создаём bridge2 на той же bus_dir
    now[0] += 20.0
    bridge2 = SupervisorRunner(
        repo_root=repo,
        bus_dir=bus,
        policy=policy,
        emit=lambda ev: (emitted.append(ev), True)[1],
        read_log=lambda comp: f"err:{comp}",
        clock=lambda: now[0],
        logger=logger,
        restart_fn=lambda pl, _ds: (restarts.append(pl.name), (1, "fail"))[1],
        ping_cortex_fn=lambda ev: (pings.append(ev), (True, "ok"))[1],
        check_disk=False,
    )
    evs2 = bridge2.tick({"mcp": "down"})
    # Retry исчерпан уже с учётом состояния от bridge1 -> сразу helpless + первый пинг Cortex
    assert is_helpless(bus, "mcp")
    assert any(ev["event"] == "service_helpless" and ev["component"] == "mcp" for ev in evs2)
    assert len(pings) == 1

    # Через 300с без починки уходит периодический пинг service_helpless_ping
    now[0] += 305.0
    evs3 = bridge2.tick({"mcp": "down"})
    assert any(ev["event"] == "service_helpless_ping" and ev["ping_count"] == 2 for ev in evs3)
    assert len(pings) == 2

    for h in list(logger.handlers):
        h.close()
        logger.removeHandler(h)
    log_text = log_file.read_text(encoding="utf-8")
    assert "восстановлено персистентное состояние" in log_text
    assert "переведён в helpless" in log_text
    assert "пинг Cortex #2" in log_text
    assert "sk-secret-" not in log_text


def test_supervisor_plugin_tool_and_self_recovery_workflow(tmp_path: Path) -> None:
    from gateway.tools.supervisor import supervisor_plugin_impl
    from workflow_engine.spec import load_dir

    plugins_dir = tmp_path / "supervisor.d"
    res_reg = json.loads(
        supervisor_plugin_impl(
            {
                "action": "register",
                "plugin": {
                    "name": "mcp:vector-new",
                    "tier": "P2",
                    "role": "новый векторный MCP",
                    "probe": {"type": "http", "url": "http://127.0.0.1:3200/health", "expect_path": "ok", "expect_value": True},
                    "restart": {"type": "command", "cmd": "python -m vec_mcp"},
                },
            },
            plugins_dir=plugins_dir,
        )
    )
    assert res_reg["ok"] is True
    assert len(list_plugin_files(plugins_dir)) == 1

    res_list = json.loads(supervisor_plugin_impl({"action": "list"}, plugins_dir=plugins_dir))
    assert res_list["ok"] is True
    assert [p["name"] for p in res_list["plugins"]] == ["mcp:vector-new"]
    assert "gateway" in res_list["protected_builtins"]

    # Защита базовых служб от снятия и переопределения
    deny_reg = json.loads(
        supervisor_plugin_impl(
            {"action": "register", "plugin": {"name": "gateway", "probe": {"type": "tcp", "port": 8000}}},
            plugins_dir=plugins_dir,
        )
    )
    assert deny_reg["ok"] is False
    deny_del = json.loads(supervisor_plugin_impl({"action": "unregister", "name": "cortex"}, plugins_dir=plugins_dir))
    assert deny_del["ok"] is False

    res_del = json.loads(supervisor_plugin_impl({"action": "unregister", "name": "mcp:vector-new"}, plugins_dir=plugins_dir))
    assert res_del == {"ok": True, "removed": "mcp:vector-new"}

    wfs = {wf.name: wf for wf in load_dir(Path(__file__).resolve().parents[1] / "workflows")}
    assert "self-recovery" in wfs
    wf = wfs["self-recovery"]
    assert wf.event is not None
    assert wf.event.name == "service_helpless_ping"


def test_supervisor_runner_report_path_matches_gateway_and_ping_sets_component(monkeypatch: pytest.MonkeyPatch) -> None:
    """Путь отбивки совпадает со шлюзом (`/sam/stand/watch`), а ping периметра всегда несёт `component`."""
    import urllib.request
    from gateway.stand_report import REPORT_PATH as GATEWAY_REPORT_PATH
    from supervisor import runner as sup_runner

    assert sup_runner.REPORT_PATH == GATEWAY_REPORT_PATH == "/sam/stand/watch"

    sent: list[dict] = []

    class _FakeResp:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self) -> bytes:
            return b'{"ok":true}'

    def _fake_urlopen(req, timeout=3):
        sent.append(json.loads(req.data.decode("utf-8")))
        return _FakeResp()

    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)
    delivered, note = sup_runner.ping_cortex_recovery(
        {"event": "perimeter_anomaly", "code": "security_files_modified", "detail": "dirty"},
        url="http://127.0.0.1:8000/sam/stand/recovery/ping",
        environ={},
    )
    assert delivered is True
    assert "HTTP 200" in note
    assert sent[0]["component"] == "security_files_modified"
