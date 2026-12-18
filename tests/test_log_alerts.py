"""Тесты динамических правил-хелсчеков по логам (common/log_alerts.py, gateway/tools/log_alerts.py, API, #74)."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from common import log_alerts as la
from gateway import main as gw_main
from gateway.tools.log_alerts import log_alert_impl


@pytest.mark.parametrize("bad_rule,err_part", [
    ({"name": ""}, "name"),
    ({"name": "ok", "id": "../bad"}, "id"),
    ({"name": "ok", "service": "../secret"}, "недопустимое имя"),
    ({"name": "ok", "pattern": "[unclosed"}, "regex"),
    ({"name": "ok", "query": 'raw:~"[unclosed"'}, "невалидная RE2"),
    ({"name": "ok", "query": "level: AND service:gateway"}, "значение"),
    ({"name": "ok", "window_s": 5}, "window_s"),
    ({"name": "ok", "threshold": 0}, "threshold"),
    ({"name": "ok", "severity": "fatal"}, "severity"),
    ({"name": "ok", "action": "nuke"}, "action"),
])
def test_validate_rule_rejects_invalid_inputs(bad_rule, err_part):
    with pytest.raises(ValueError, match=err_part):
        la.validate_rule(bad_rule)


def test_store_crud_and_defaults(tmp_path):
    store = la.LogAlertStore(tmp_path / "log_alerts.json")
    defaults = store.list_rules()
    assert {r.id for r in defaults} == {"log-storm", "error-spike", "http-5xx", "mcp-tool-fail", "supervisor-halt"}

    created = store.upsert_rule(
        {"id": "mcp-err", "name": "Ошибки MCP", "service": "mcp", "query": "level:ERROR", "threshold": 5},
        default_creator="sam",
    )
    assert created.created_by == "sam"
    assert created.query == "level:ERROR"
    assert len(store.list_rules()) == 6

    toggled = store.toggle_rule("mcp-err", False)
    assert toggled is not None and toggled.enabled is False

    assert store.delete_rule("mcp-err") is True
    assert store.delete_rule("mcp-err") is False


def test_evaluate_rules_fires_respects_cooldown_and_status_only(tmp_path):
    now = 1_700_000_000.0
    gw_log = tmp_path / "gateway.log"
    gw_log.write_text("\n".join(["ERROR: boom"] * 6), encoding="utf-8")
    os.utime(gw_log, (now, now))

    rules = [
        la.LogAlertRule(id="r-inv", name="Investigate", service="gateway", query="ERROR", threshold=5,
                        cooldown_s=300, action="investigate"),
        la.LogAlertRule(id="r-st", name="Status only", service="gateway", query="ERROR", threshold=5,
                        cooldown_s=300, action="status_only"),
        la.LogAlertRule(id="r-off", name="Disabled", service="gateway", query="ERROR", threshold=1,
                        enabled=False),
    ]
    state: dict[str, float] = {}
    statuses, fired = la.evaluate_rules(rules, logs_dir=tmp_path, state=state, now=now)
    by_id = {s["id"]: s for s in statuses}
    assert by_id["r-inv"]["status"] == "firing" and by_id["r-inv"]["matches"] == 6
    assert by_id["r-st"]["status"] == "firing"
    assert by_id["r-off"]["status"] == "disabled"
    # status_only и disabled не шлют событие в EventBus
    assert [f["rule_id"] for f in fired] == ["r-inv"]

    # Внутри cooldown повторное событие не уходит
    _, fired_again = la.evaluate_rules(rules, logs_dir=tmp_path, state=state, now=now + 60)
    assert fired_again == []

    # После cooldown при свежих записях событие снова уходит
    os.utime(gw_log, (now + 301, now + 301))
    _, fired_after = la.evaluate_rules(rules, logs_dir=tmp_path, state=state, now=now + 301)
    assert [f["rule_id"] for f in fired_after] == ["r-inv"]


def test_sam_tool_and_rest_api_roundtrip(tmp_path, monkeypatch):
    rules_file = tmp_path / "alerts.json"
    monkeypatch.setenv(la.RULES_FILE_ENV, str(rules_file))
    store = la.LogAlertStore(rules_file)

    # Инструмент SAM создаёт правило от своего имени (проверяем и legacy pattern -> KQL)
    res = json.loads(log_alert_impl(
        {"action": "upsert", "id": "sam-watch", "name": "SAM watch", "service": "*", "pattern": "TIMEOUT", "threshold": 3},
        store=store,
    ))
    assert res["ok"] is True and res["rule"]["created_by"] == "sam"
    assert res["rule"]["query"] == 'raw:~"TIMEOUT"'

    client = TestClient(gw_main.app)
    r_list = client.get("/sam/stand/alerts")
    assert r_list.status_code == 200
    data = r_list.json()
    assert data["ok"] is True and data["summary"]["by_sam"] == 1

    r_add = client.post("/sam/stand/alerts", json={"id": "ui-rule", "name": "UI rule", "query": "level:ERROR", "threshold": 10})
    assert r_add.status_code == 200 and r_add.json()["rule"]["created_by"] == "user"
    assert r_add.json()["rule"]["query"] == "level:ERROR"

    r_bad = client.post("/sam/stand/alerts", json={"name": "Bad", "query": 'raw:~"[broken"'})
    assert r_bad.status_code == 400

    r_tog = client.patch("/sam/stand/alerts/ui-rule", json={"enabled": False})
    assert r_tog.status_code == 200 and r_tog.json()["rule"]["enabled"] is False

    r_del = client.delete("/sam/stand/alerts/ui-rule")
    assert r_del.status_code == 200 and r_del.json()["deleted"] == "ui-rule"


def test_log_alert_workflow_file_loads_cleanly():
    wf = Path(__file__).resolve().parents[1] / "workflows" / "log-alert.yml"
    text = wf.read_text(encoding="utf-8")
    assert "name: log-alert" in text
    assert "name: log_alert_fired" in text
    assert "<silent></silent>" in text


def test_legacy_store_merges_new_default_rules_and_remembers_deleted(tmp_path):
    legacy = tmp_path / "log_alerts.json"
    legacy.write_text(json.dumps({
        "rules": [r.to_dict() for r in la.DEFAULT_RULES if r.id in {"log-storm", "error-spike"}],
    }, ensure_ascii=False), encoding="utf-8")
    store = la.LogAlertStore(legacy)
    ids = {r.id for r in store.list_rules()}
    assert ids == {"log-storm", "error-spike", "http-5xx", "mcp-tool-fail", "supervisor-halt"}

    assert store.delete_rule("http-5xx") is True
    assert "http-5xx" not in {r.id for r in la.LogAlertStore(legacy).list_rules()}


def test_legacy_pattern_json_upgrades_system_defaults_and_wraps_custom(tmp_path: Path) -> None:
    alerts_file = tmp_path / "log_alerts.json"
    alerts_file.write_text(json.dumps({
        "rules": [
            {
                "id": "supervisor-halt",
                "name": "Сбой Супервизора",
                "service": "supervisor",
                "pattern": r"helpless|\[ERROR\]",
                "window_s": 600,
                "threshold": 3,
                "severity": "critical",
                "action": "alert_user",
                "cooldown_s": 600,
                "enabled": True,
                "created_by": "system",
            },
            {
                "id": "custom-legacy",
                "name": "Custom",
                "service": "gateway",
                "pattern": r'status:\s*5\d\d',
                "window_s": 300,
                "threshold": 2,
                "severity": "warn",
                "action": "investigate",
                "cooldown_s": 300,
                "enabled": True,
                "created_by": "user",
            },
        ],
    }, ensure_ascii=False), encoding="utf-8")
    loaded = {r.id: r for r in la.LogAlertStore(alerts_file).list_rules()}
    # Системное правило обновилось до безопасного KQL без ложного helpless, сохранив threshold=3
    assert loaded["supervisor-halt"].threshold == 3
    assert 'helpless=(?:да|yes|true)' in loaded["supervisor-halt"].query
    # Пользовательское legacy regex правило обернулось в KQL raw:~"..." и сохраняет точный RE2-паттерн
    from common import log_dsl

    assert loaded["custom-legacy"].query == r'raw:~"status:\\s*5\\d\\d"'
    assert log_dsl.compile_kql(loaded["custom-legacy"].query)[1] == [r"status:\s*5\d\d"]


def test_stand_alerts_endpoint_does_not_steal_eval_cooldowns(tmp_path, monkeypatch):
    monkeypatch.setenv(la.RULES_FILE_ENV, str(tmp_path / "alerts.json"))
    monkeypatch.setattr(la.log_tail, "LOGS_DIR", tmp_path)
    gw_log = tmp_path / "gateway.log"
    gw_log.write_text("\n".join(["ERROR: boom"] * 6), encoding="utf-8")
    gw_main._log_alert_cooldowns.clear()
    try:
        client = TestClient(gw_main.app)
        res = client.get("/sam/stand/alerts")
        assert res.status_code == 200
        assert gw_main._log_alert_cooldowns == {}
        _, fired = la.evaluate_rules(la.LogAlertStore().list_rules(), logs_dir=tmp_path, state=gw_main._log_alert_cooldowns)
        assert any(ev["rule_id"] == "error-spike" for ev in fired)
    finally:
        gw_main._log_alert_cooldowns.clear()


@pytest.mark.parametrize(
    "service, sample_line, expected_rule",
    [
        ("supervisor", "2026-12-18 06:40:00 [ERROR] [supervisor] mcp -> helpless", "supervisor-halt"),
        ("supervisor", "2026-12-18 06:40:00 [INFO] [supervisor] gateway -> helpless=да", "supervisor-halt"),
        ("gateway", '{"ts": "2026-12-18 06:40:00", "level": "ERROR", "service": "gateway", "message": "HTTP 502", "status": 502}', "http-5xx"),
    ],
    ids=["supervisor-canonical-text", "supervisor-helpless-yes", "gateway-json-5xx"],
)
def test_default_rules_match_unified_text_and_json_logs(tmp_path: Path, service: str, sample_line: str, expected_rule: str) -> None:
    from datetime import datetime

    sup_default = next(r for r in la.DEFAULT_RULES if r.id == "supervisor-halt")
    assert sup_default.service == "supervisor"

    now_ts = datetime(2026, 12, 18, 6, 41, 0).timestamp()
    log_file = tmp_path / f"{service}.log"
    log_file.write_text("\n".join([sample_line] * 3), encoding="utf-8")
    os.utime(log_file, (now_ts, now_ts))

    _, fired = la.evaluate_rules(la.DEFAULT_RULES, logs_dir=tmp_path, state={}, now=now_ts)
    assert any(ev["rule_id"] == expected_rule for ev in fired)


def test_supervisor_halt_does_not_false_fire_on_healthy_tick_helpless_no(tmp_path: Path) -> None:
    from datetime import datetime

    now_ts = datetime(2026, 12, 18, 6, 41, 0).timestamp()
    log_file = tmp_path / "supervisor.log"
    log_file.write_text(
        "2026-12-18 06:40:00 [INFO] [supervisor] tick ok helpless=нет, выключено=12\n",
        encoding="utf-8",
    )
    os.utime(log_file, (now_ts, now_ts))

    statuses, fired = la.evaluate_rules(la.DEFAULT_RULES, logs_dir=tmp_path, state={}, now=now_ts)
    sup_status = next(s for s in statuses if s["id"] == "supervisor-halt")
    assert sup_status["matches"] == 0
    assert sup_status["status"] == "ok"
    assert not any(ev["rule_id"] == "supervisor-halt" for ev in fired)


@pytest.mark.parametrize(
    "bad_kql",
    [
        r'raw:~"foo(?=bar)"',
        r'raw:~"(?<=foo)bar"',
        r'raw:~"(err)\1"',
        r'raw:~"[unclosed"',
    ],
)
def test_upsert_rule_rejects_non_re2_kql_patterns(tmp_path: Path, bad_kql: str) -> None:
    store = la.LogAlertStore(tmp_path / "alerts.json")
    with pytest.raises(ValueError):
        store.upsert_rule({"name": "Bad RE2", "query": bad_kql, "threshold": 5})


@pytest.mark.parametrize(
    "line, cutoff_hhmmss, expected_weight",
    [
        (
            "2026-12-18 06:42:00 [ERROR] [gateway] fail [повтор · 06:41:00-06:42:00 · ×10 · 10.0/m]",
            "06:35:00",
            10,
        ),
        (
            "2026-12-18 06:42:00 [ERROR] [mcp] cycle [блок 3 стр. · 06:41:00-06:42:00 · ×4]",
            "06:35:00",
            4,
        ),
        (
            '{"ts": "2026-12-18 06:40:10", "level": "ERROR", "service": "gateway", "message": "boom", "repeat_count": 20, "repeat_first_ts": "06:39:50", "repeat_last_ts": "06:40:10"}',
            "06:40:00",
            10,
        ),
        (
            "2026-12-18 06:30:00 [ERROR] [gateway] old [повтор · 06:29:00-06:30:00 · ×15]",
            "06:35:00",
            0,
        ),
    ],
    ids=["text-badge-inside-window", "legacy-cycle-badge", "json-50pct-straddle", "outside-window"],
)
def test_line_window_weight_and_duckdb_interval_alerts(
    tmp_path: Path, line: str, cutoff_hhmmss: str, expected_weight: int
) -> None:
    from datetime import datetime

    cutoff = datetime.strptime(f"2026-12-18 {cutoff_hhmmss}", "%Y-%m-%d %H:%M:%S").timestamp()
    now_ts = datetime(2026, 12, 18, 6, 43, 0).timestamp()
    assert la.line_window_weight(line, cutoff, now_ts, pattern_matched=True) == expected_weight

    rule = la.LogAlertRule(
        id="cnt-check",
        name="Interval count",
        service="gateway",
        query="level:ERROR",
        window_s=int(now_ts - cutoff),
        threshold=1,
        severity="warn",
        action="status_only",
        cooldown_s=60,
    )
    (tmp_path / "gateway.log").write_text(line + "\n", encoding="utf-8")
    os.utime(tmp_path / "gateway.log", (now_ts, now_ts))
    statuses, _ = la.evaluate_rules([rule], logs_dir=tmp_path, state={}, now=now_ts)
    assert statuses[0]["matches"] == expected_weight


def test_e2e_dedup_jsonl_feeds_duckdb_error_spike(tmp_path: Path) -> None:
    from common.logging import LogConfig, SamLogger, TailRollupFileHandler, configure_logging
    import common.log_query as lq

    log_file = tmp_path / "gateway.log"
    cfg = LogConfig(
        service="gateway",
        level="INFO",
        fmt="text",
        file_fmt="json",
        log_file=log_file,
        stream=False,
        logger_name="test.e2e.alert",
        dedup=True,
        dedup_flush_s=10.0,
        dedup_idle_s=5.0,
        dedup_sync_s=0.0,
    )
    logger = configure_logging(cfg)
    sam_log = SamLogger(logger, service="gateway")

    for _ in range(12):
        sam_log.error("db connection refused")

    for h in list(logger.handlers):
        assert isinstance(h, TailRollupFileHandler)
        h.flush()
        h.close()
        logger.removeHandler(h)

    on_disk = [ln for ln in log_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(on_disk) == 1
    assert json.loads(on_disk[0])["repeat_count"] == 12

    q_res = lq.query_logs(tmp_path, services=["gateway"], levels=["ERROR"])
    assert q_res["matched_rows"] == 1
    assert q_res["total_events"] == 12

    statuses, fired = la.evaluate_rules(la.DEFAULT_RULES, logs_dir=tmp_path, state={})
    err_status = next(s for s in statuses if s["id"] == "error-spike")
    assert err_status["matches"] == 12
    assert err_status["status"] == "firing"
    assert any(ev["rule_id"] == "error-spike" and ev["matches"] == 12 for ev in fired)
