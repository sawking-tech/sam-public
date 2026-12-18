"""Тесты HTTP-ручек борды: GET /sam/stand/logs, /sam/stand/logs/{name}, /sam/stand/recovery (ADR-030)."""
from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from common import log_tail
from gateway.main import app
import supervisor as sup_pkg
from supervisor import status as sup_status


def test_stand_logs_and_recovery_endpoints(tmp_path: Path, monkeypatch) -> None:
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    (logs_dir / "gateway.log").write_text('ok line\n{"api_key": "secret_xyz_12345"}\n', encoding="utf-8")
    (logs_dir / "supervisor.log").write_text("[стенд] запущен\n", encoding="utf-8")
    bus_dir = tmp_path / "bus"
    bus_dir.mkdir()

    monkeypatch.setattr(log_tail, "LOGS_DIR", logs_dir)
    monkeypatch.setattr(log_tail, "list_logs", lambda d=logs_dir: sorted(p.stem for p in logs_dir.glob("*.log")))
    orig_read = log_tail.read_log_tail
    monkeypatch.setattr(
        log_tail,
        "read_log_tail",
        lambda name, *, logs_dir=logs_dir, lines=80, max_bytes=32768, mask_secrets=True: orig_read(
            name, logs_dir=logs_dir, lines=lines, max_bytes=max_bytes, mask_secrets=mask_secrets
        ),
    )
    orig_snap = sup_status.read_supervisor_snapshot
    monkeypatch.setattr(
        sup_status,
        "read_supervisor_snapshot",
        lambda bus_dir=bus_dir, repo_root=tmp_path, *, audit_tail=20: orig_snap(
            bus_dir=bus_dir, repo_root=repo_root, audit_tail=audit_tail, dirty_paths=[]
        ),
    )
    monkeypatch.setattr(
        sup_pkg,
        "read_supervisor_snapshot",
        lambda bus_dir=bus_dir, repo_root=tmp_path, *, audit_tail=20: orig_snap(
            bus_dir=bus_dir, repo_root=repo_root, audit_tail=audit_tail, dirty_paths=[]
        ),
    )
    (tmp_path / "gateway").mkdir(exist_ok=True)
    (tmp_path / "gateway" / "tool_policy.json").write_text('{"rules": []}', encoding="utf-8")

    client = TestClient(app)

    r_list = client.get("/sam/stand/logs")
    assert r_list.status_code == 200
    assert r_list.headers.get("cache-control") == "no-store"
    assert r_list.json()["logs"] == ["gateway", "supervisor"]

    r_tail = client.get("/sam/stand/logs/gateway?lines=10")
    assert r_tail.status_code == 200
    assert r_tail.headers.get("cache-control") == "no-store"
    body = r_tail.json()
    assert body["name"] == "gateway"
    assert "secret_xyz_12345" not in body["content"]
    assert "[секрет]" in body["content"]

    assert client.get("/sam/stand/logs/nonexistent").status_code == 404
    assert client.get("/sam/stand/logs/..bad").status_code == 400

    r_rec = client.get("/sam/stand/recovery")
    assert r_rec.status_code == 200
    assert r_rec.headers.get("cache-control") == "no-store"
    rec = r_rec.json()
    assert rec["schema_version"] == 2
    assert rec["state"] == "green"
    assert "helpless" in rec
    assert "events" in rec
    assert "recovery_order" in rec
    assert "ownership" in rec
    assert "services" in rec
    assert "watch_plan" in rec


def test_stand_supervisor_plugins_and_recovery_ping_api(tmp_path: Path, monkeypatch) -> None:
    from gateway.main import event_bus

    plugins_dir = tmp_path / "supervisor.d"
    monkeypatch.setenv("SAM_SUPERVISOR_PLUGINS_DIR", str(plugins_dir))

    seen_events = []
    monkeypatch.setattr(event_bus, "emit", lambda name, payload=None: seen_events.append((name, payload or {})))

    client = TestClient(app)

    r_ping_bad = client.post("/sam/stand/recovery/ping", json={"component": " "})
    assert r_ping_bad.status_code == 400

    r_ping = client.post(
        "/sam/stand/recovery/ping",
        json={"component": "mcp", "reason": "port closed", "fail_count": 4, "ping_count": 2},
    )
    assert r_ping.status_code == 200
    assert seen_events and seen_events[0][0] == "service_helpless_ping"
    assert seen_events[0][1]["component"] == "mcp"

    # Нельзя переопределить или снять базовую службу
    r_deny_post = client.post(
        "/sam/stand/supervisor/plugins",
        json={"name": "gateway", "probe": {"type": "tcp", "port": 8000}},
    )
    assert r_deny_post.status_code == 400
    assert client.delete("/sam/stand/supervisor/plugins/cortex").status_code == 400

    r_post = client.post(
        "/sam/stand/supervisor/plugins",
        json={
            "name": "svc:custom-db",
            "tier": "P2",
            "probe": {"type": "tcp", "host": "127.0.0.1", "port": 5432},
            "restart": {"type": "docker_container", "container": "sam-pg"},
        },
    )
    assert r_post.status_code == 200
    assert r_post.json()["name"] == "svc:custom-db"

    r_get = client.get("/sam/stand/supervisor/plugins")
    assert r_get.status_code == 200
    body = r_get.json()
    assert [p["name"] for p in body["plugins"]] == ["svc:custom-db"]
    assert "docker:sam-mongo" in body["protected_builtins"]

    assert client.delete("/sam/stand/supervisor/plugins/svc:custom-db").status_code == 200
    assert client.delete("/sam/stand/supervisor/plugins/svc:custom-db").status_code == 404


import logging
import pytest


@pytest.mark.parametrize(
    "path, status, expected",
    [
        ("/health", 200, False),
        ("/sam/stand/tokens?window=24h", 200, False),
        ("/sam/stand/logs/gateway?lines=180", 200, False),
        ("/sam/stand/watch", 200, False),
        ("/health", 500, True),
        ("/sam/stand/watch", 500, True),
        ("/sam/stand/tokens", 503, True),
        ("/chat", 200, True),
        ("/sam/stand/tokens-extra", 200, True),
    ],
    ids=[
        "health-200-drop",
        "tokens-query-200-drop",
        "logs-tail-200-drop",
        "watch-200-drop",
        "health-500-keep",
        "watch-500-keep",
        "tokens-503-keep",
        "chat-200-keep",
        "tokens-extra-200-keep",
    ],
)
def test_polling_access_filter_handles_uvicorn_access_args(path: str, status: int, expected: bool) -> None:
    """Фильтр access-лога отсекает только 200 OK на поллинг-путях в реальном формате uvicorn.access."""
    from gateway.main import _PollingAccessFilter

    flt = _PollingAccessFilter()
    rec = logging.LogRecord(
        name="uvicorn.access",
        level=logging.INFO,
        pathname="",
        lineno=0,
        msg='%s - "%s %s HTTP/%s" %d',
        args=("127.0.0.1:5555", "GET", path, "1.1", status),
        exc_info=None,
    )
    assert flt.filter(rec) is expected


@pytest.mark.parametrize(
    "raw_args, expected_args",
    [
        (("127.0.0.1:64341", "GET", "/logs", "1.1", 200), ("127.0.0.1", "GET", "/logs", "1.1", 200)),
        (("127.0.0.1:51149", "/ws/monitor"), ("127.0.0.1", "/ws/monitor")),
        (("[::1]:54321", "GET", "/logs", "1.1", 200), ("[::1]", "GET", "/logs", "1.1", 200)),
        (("10.78.166.99", "GET", "/logs", "1.1", 200), ("10.78.166.99", "GET", "/logs", "1.1", 200)),
        ({"client": "127.0.0.1:1234"}, {"client": "127.0.0.1:1234"}),
    ],
    ids=["ipv4-port", "websocket-uvicorn-error", "ipv6-port", "bare-ip", "non-tuple-args"],
)
def test_strip_access_port_filter(raw_args, expected_args) -> None:
    """Фильтр access-лога убирает эфемерный порт клиента (ip:port -> ip) перед дедупликацией."""
    from gateway.main import _StripAccessPortFilter

    flt = _StripAccessPortFilter()
    rec = logging.LogRecord(
        name="uvicorn.access",
        level=logging.INFO,
        pathname="",
        lineno=0,
        msg='%s - "%s %s HTTP/%s" %d',
        args=(),
        exc_info=None,
    )
    rec.args = raw_args
    assert flt.filter(rec) is True
    assert rec.args == expected_args


def test_startup_warmup_runs_sync_skills_even_when_qdrant_locked(capsys) -> None:
    """Блокировка Qdrant в ensure_collection() не должна срывать embed и sync_skills() на старте шлюза."""
    from types import SimpleNamespace
    from gateway.main import _run_startup_warmup

    calls = []

    def ensure_collection():
        raise RuntimeError("Storage folder data/qdrant is already accessed by another instance")

    def embed(text: str):
        calls.append(("embed", text))
        return [0.1]

    def sync_fn():
        calls.append(("sync",))
        return "ok=2"

    _run_startup_warmup(SimpleNamespace(ensure_collection=ensure_collection, embed=embed), sync_fn)
    out = capsys.readouterr().out
    assert ("embed", "warmup") in calls
    assert ("sync",) in calls
    assert "коллекция не готова" in out and "[Skills] сверка с памятью: ok=2" in out


def test_logs_ui_removes_extra_buttons_and_renames_rules_to_alerts() -> None:
    """Страница /logs держит разделы в нужном порядке только в боковой панели, по умолчанию Токены и кэш, без 'Правила'."""
    import re

    html = (Path(__file__).resolve().parents[1] / "gateway" / "static" / "logs.html").read_text(encoding="utf-8")
    assert 'id="btn-sections"' not in html
    assert 'id="btn-refresh"' not in html
    assert 'id="log-dedup"' not in html
    assert "Правил" not in html and "правил" not in html
    assert "@media (max-width: 640px)" in html
    nav_tabs = re.findall(r'data-tab="([^"]+)">([^<]+)</button>', html)
    assert nav_tabs == [
        ("tokens", "Токены и кэш"),
        ("recovery", "Супервизор"),
        ("alerts", "Алерты"),
        ("services", "Логи"),
    ]
    assert "let state = { tab: 'tokens'" in html
    assert "const VALID_TABS = ['tokens', 'recovery', 'alerts', 'services']" in html
    for marker in (
        "data-edit-id",
        "data-copy-query",
        "data-open-log-query",
        'id="btn-log-to-alert"',
        "kql-hl-layer",
        "kql-ac",
        ".log-row",
    ):
        assert marker in html


def test_stand_logs_kql_endpoint_filters_and_scrubs(tmp_path: Path, monkeypatch) -> None:
    """GET /sam/stand/logs/{name}?q=... фильтрует JSONL и legacy-логи на DuckDB, сохраняет repeat_* и маскирует секреты."""
    import json
    from common import log_tail

    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    lines = [
        json.dumps({"ts": "2026-12-18 07:00:01", "level": "INFO", "service": "gateway", "message": "ok request"}),
        json.dumps({
            "ts": "2026-12-18 07:00:05",
            "level": "ERROR",
            "service": "gateway",
            "message": "boom token=secret_abc_999",
            "status": 502,
            "repeat_count": 3,
            "repeat_first_ts": "07:00:02",
            "repeat_last_ts": "07:00:05",
            "repeat_rate_s": 1.0,
        }),
        "2026-12-18 07:00:06 [WRN] slow upstream",
    ]
    (logs_dir / "gateway.log").write_text("\n".join(lines) + "\n", encoding="utf-8")
    monkeypatch.setattr(log_tail, "LOGS_DIR", logs_dir)

    client = TestClient(app)

    r_err = client.get("/sam/stand/logs/gateway", params={"q": "level:ERROR AND status>=500", "lines": 50})
    assert r_err.status_code == 200
    body = r_err.json()
    assert body["matched_rows"] == 1
    assert body["total_events"] == 3
    assert body["query"] == "level:ERROR AND status>=500"
    assert "secret_abc_999" not in body["content"]
    assert "[секрет]" in body["content"]
    parsed_lines = [json.loads(ln) for ln in body["content"].splitlines() if ln.strip()]
    assert len(parsed_lines) == 1
    assert parsed_lines[0]["repeat_count"] == 3
    assert parsed_lines[0]["repeat_first_ts"] == "07:00:02"
    assert parsed_lines[0]["repeat_last_ts"] == "07:00:05"
    assert parsed_lines[0]["repeat_rate_s"] == 1.0
    assert parsed_lines[0]["status"] == 502

    r_wrn = client.get("/sam/stand/logs/gateway", params={"q": "level:WARNING"})
    assert r_wrn.status_code == 200
    assert r_wrn.json()["matched_rows"] == 1
    assert "slow upstream" in r_wrn.json()["content"]

    r_bad = client.get("/sam/stand/logs/gateway", params={"q": 'level:"unclosed'})
    assert r_bad.status_code == 400

    assert client.get("/sam/stand/logs/missing", params={"q": "level:ERROR"}).status_code == 404


def test_stand_alerts_patch_supports_full_edit_and_validation(tmp_path: Path, monkeypatch) -> None:
    """PATCH /sam/stand/alerts/{id} поддерживает частичное редактирование, валидацию KQL и toggle enabled."""
    from common import log_alerts

    alerts_file = tmp_path / "log_alerts.json"
    monkeypatch.setenv(log_alerts.RULES_FILE_ENV, str(alerts_file))
    client = TestClient(app)

    created = client.post(
        "/sam/stand/alerts",
        json={
            "id": "custom-edit",
            "name": "Initial Alert",
            "service": "gateway",
            "query": "level:ERROR",
            "window_s": 300,
            "threshold": 10,
            "severity": "warn",
            "action": "investigate",
        },
    )
    assert created.status_code == 200

    patched = client.patch(
        "/sam/stand/alerts/custom-edit",
        json={
            "name": "Updated Alert",
            "service": "mcp",
            "query": "level:CRITICAL AND status>=500",
            "window_s": 600,
            "threshold": 3,
            "severity": "critical",
            "action": "alert_user",
        },
    )
    assert patched.status_code == 200
    ru = patched.json()["rule"]
    assert ru["id"] == "custom-edit"
    assert ru["created_by"] == "user"
    assert ru["name"] == "Updated Alert"
    assert ru["service"] == "mcp"
    assert ru["query"] == "level:CRITICAL AND status>=500"
    assert ru["window_s"] == 600
    assert ru["threshold"] == 3
    assert ru["severity"] == "critical"
    assert ru["action"] == "alert_user"

    toggled = client.patch("/sam/stand/alerts/custom-edit", json={"enabled": False})
    assert toggled.status_code == 200
    assert toggled.json()["rule"]["enabled"] is False
    assert toggled.json()["rule"]["name"] == "Updated Alert"

    bad = client.patch("/sam/stand/alerts/custom-edit", json={"query": 'level:"broken'})
    assert bad.status_code == 400
    assert client.patch("/sam/stand/alerts/no-such-rule", json={"enabled": True}).status_code == 404


def test_logs_ui_pure_js_parsers_kql_highlight_and_autocomplete() -> None:
    """JS-функции parseLogEntry, tokenizeKql, highlightKqlHtml и getKqlCompletionContext корректно работают в Node."""
    import json
    import shutil
    import subprocess

    node_bin = shutil.which("node")
    assert node_bin, "Node.js нужен для unit-проверки JS-логики /logs"
    html = (Path(__file__).resolve().parents[1] / "gateway" / "static" / "logs.html").read_text(encoding="utf-8")
    begin_marker = "// --- KQL_AND_LOG_PURE_BEGIN ---"
    end_marker = "// --- KQL_AND_LOG_PURE_END ---"
    assert begin_marker in html and end_marker in html
    pure_js = html.split(begin_marker, 1)[1].split(end_marker, 1)[0]

    harness = pure_js + """
const assert = require('assert');

// 1. parseLogEntry across 7 formats
const pJson = parseLogEntry(JSON.stringify({
  ts: '2026-12-18 07:10:01', level: 'WARNING', service: 'gateway',
  message: 'slow call', status: 503, repeat_count: 4, repeat_first_ts: '07:09:50', repeat_last_ts: '07:10:01'
}), 'gateway');
assert.strictEqual(pJson.ts, '07:10:01');
assert.strictEqual(pJson.level, 'WARN');
assert.strictEqual(pJson.service, 'gateway');
assert.ok(pJson.kv.includes('status=503'));
assert.ok(pJson.badge.includes('×4'));

const pRich = parseLogEntry('2026-12-18 07:04:33 [12/18/26 07:04:33] INFO     tool call done', 'mcp');
assert.strictEqual(pRich.ts, '07:04:33');
assert.strictEqual(pRich.level, 'INFO');
assert.strictEqual(pRich.service, 'mcp');
assert.ok(pRich.message.includes('tool call done'));

const pClient = parseLogEntry('[ClientAgent] POST http://localhost/x failed: timeout', 'client');
assert.strictEqual(pClient.level, 'ERROR');
assert.strictEqual(pClient.service, 'client');

const pWrn = parseLogEntry('2026-12-18 07:01:02 [WRN] queue near full', 'gateway.err');
assert.strictEqual(pWrn.level, 'WARN');
assert.strictEqual(pWrn.service, 'gateway.err');

const pUvi = parseLogEntry('INFO:     Application startup complete.', 'gateway');
assert.strictEqual(pUvi.level, 'INFO');
assert.strictEqual(pUvi.service, 'gateway');

const pSup = parseLogEntry('2026-12-18 07:02:00 [INFO] [supervisor] cycle ok helpless=нет', 'supervisor');
assert.strictEqual(pSup.level, 'INFO');
assert.strictEqual(pSup.service, 'supervisor');

const pNoTs = parseLogEntry('Stopped: Gateway process (PID 9508)', 'restart-gateway');
assert.strictEqual(pNoTs.ts, '');
assert.strictEqual(pNoTs.level, 'INFO');
assert.strictEqual(pNoTs.service, 'restart-gateway');

// 2. tokenizeKql & highlightKqlHtml
const qSample = 'level:ERROR AND status>=500 AND message=~"timeout <script>"';
const toks = tokenizeKql(qSample);
assert.strictEqual(toks.map((t) => t.text).join(''), qSample);
const hl = highlightKqlHtml(qSample);
assert.ok(hl.includes('class="kql-field"'));
assert.ok(hl.includes('class="kql-op"'));
assert.ok(hl.includes('class="kql-kw"'));
assert.ok(hl.includes('class="kql-num"'));
assert.ok(hl.includes('class="kql-str"'));
assert.ok(!hl.includes('<script>'));
assert.ok(hl.includes('&lt;script&gt;'));

const errHl = highlightKqlHtml('level:"unclosed)');
assert.ok(errHl.includes('class="kql-err"'));

// 3. getKqlCompletionContext
const cEmpty = getKqlCompletionContext('', 0, ['gateway', 'mcp']);
assert.ok(cEmpty.items.some((x) => x.insert === 'level:'));

const cFieldExact = getKqlCompletionContext('level', 5, ['gateway']);
assert.ok(cFieldExact.items.some((x) => x.kind === 'op' && x.insert === ':'));

const cLvl = getKqlCompletionContext('level:ER', 8, ['gateway']);
assert.strictEqual(cLvl.items[0].insert, 'ERROR');
assert.strictEqual(cLvl.replaceStart, 6);

const cSvc = getKqlCompletionContext('service:mc', 10, ['gateway', 'mcp']);
assert.ok(cSvc.items.some((x) => x.insert === 'mcp'));

const cComb = getKqlCompletionContext('level:ERROR ', 12, ['gateway']);
assert.ok(cComb.items.some((x) => x.kind === 'kw' && x.label === 'AND'));

console.log(JSON.stringify({ ok: true }));
"""
    proc = subprocess.run([node_bin, "-e", harness], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"Node JS check failed: {proc.stderr}\n{proc.stdout}"
    assert json.loads(proc.stdout.strip())["ok"] is True
