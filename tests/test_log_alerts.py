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
        {"id": "mcp-err", "name": "Ошибки MCP", "service": "mcp", "pattern": "ERROR", "threshold": 5},
        default_creator="sam",
    )
    assert created.created_by == "sam"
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
        la.LogAlertRule(id="r-inv", name="Investigate", service="gateway", pattern="ERROR", threshold=5,
                        cooldown_s=300, action="investigate"),
        la.LogAlertRule(id="r-st", name="Status only", service="gateway", pattern="ERROR", threshold=5,
                        cooldown_s=300, action="status_only"),
        la.LogAlertRule(id="r-off", name="Disabled", service="gateway", pattern="ERROR", threshold=1,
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

    # Инструмент SAM создаёт правило от своего имени
    res = json.loads(log_alert_impl(
        {"action": "upsert", "id": "sam-watch", "name": "SAM watch", "service": "*", "pattern": "TIMEOUT", "threshold": 3},
        store=store,
    ))
    assert res["ok"] is True and res["rule"]["created_by"] == "sam"

    client = TestClient(gw_main.app)
    r_list = client.get("/sam/stand/alerts")
    assert r_list.status_code == 200
    data = r_list.json()
    assert data["ok"] is True and data["summary"]["by_sam"] == 1

    r_add = client.post("/sam/stand/alerts", json={"id": "ui-rule", "name": "UI rule", "threshold": 10})
    assert r_add.status_code == 200 and r_add.json()["rule"]["created_by"] == "user"

    r_bad = client.post("/sam/stand/alerts", json={"name": "Bad", "pattern": "[broken"})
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
