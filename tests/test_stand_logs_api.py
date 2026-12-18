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
        ("/health", 500, True),
        ("/sam/stand/tokens", 503, True),
        ("/chat", 200, True),
        ("/sam/stand/tokens-extra", 200, True),
    ],
    ids=[
        "health-200-drop",
        "tokens-query-200-drop",
        "logs-tail-200-drop",
        "health-500-keep",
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
