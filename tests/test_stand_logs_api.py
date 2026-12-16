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
