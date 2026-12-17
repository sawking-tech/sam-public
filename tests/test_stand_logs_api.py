"""Тесты HTTP-ручек борды: GET /sam/stand/logs, /sam/stand/logs/{name}, /sam/stand/recovery (ADR-030)."""
from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from common import log_tail
from cortex.supervisor import runner as sup_runner
from gateway.main import app


def test_stand_logs_and_recovery_endpoints(tmp_path: Path, monkeypatch) -> None:
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    (logs_dir / "gateway.log").write_text('ok line\n{"api_key": "secret_xyz_12345"}\n', encoding="utf-8")
    (logs_dir / "stand_watch.log").write_text("[стенд] запущен\n", encoding="utf-8")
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
    orig_snap = sup_runner.read_recovery_snapshot
    monkeypatch.setattr(
        sup_runner,
        "read_recovery_snapshot",
        lambda bus_dir=bus_dir, *, audit_tail=20: orig_snap(bus_dir=bus_dir, audit_tail=audit_tail),
    )
    import cortex.supervisor as sup_pkg
    monkeypatch.setattr(
        sup_pkg,
        "read_recovery_snapshot",
        lambda bus_dir=bus_dir, *, audit_tail=20: orig_snap(bus_dir=bus_dir, audit_tail=audit_tail),
    )

    client = TestClient(app)

    r_list = client.get("/sam/stand/logs")
    assert r_list.status_code == 200
    assert r_list.headers.get("cache-control") == "no-store"
    assert r_list.json()["logs"] == ["gateway", "stand_watch"]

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
    assert rec["schema_version"] == 1
    assert rec["state"] == "green"
    assert "recovery_order" in rec
    assert "ownership" in rec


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
