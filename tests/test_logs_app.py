"""Тесты встроенного приложения «Логи / Траектория» (/logs и /sam/stand/tokens, #67)."""
from __future__ import annotations

from datetime import datetime, timezone

import mongomock
from fastapi.testclient import TestClient

from gateway import apps, builtin_apps, main as gw_main


def test_logs_builtin_app_registered_and_permanent():
    assert apps.LOGS_SLUG in apps.RESERVED_SLUGS
    assert apps.LOGS_SLUG in builtin_apps.PERMANENT
    shipped = {b.slug: b for b in builtin_apps.defaults()}
    assert apps.LOGS_SLUG in shipped
    assert shipped[apps.LOGS_SLUG].url.endswith("/logs")
    assert shipped[apps.LOGS_SLUG].removable is False


def test_logs_page_and_stand_tokens_endpoint(monkeypatch):
    db = mongomock.MongoClient().db
    db["_token_usage"].insert_many([
        {
            "timestamp": datetime(2026, 12, 17, 4, 0, 0, tzinfo=timezone.utc),
            "session_id": "default",
            "role": "main",
            "source": "zai",
            "model": "glm-5.3",
            "input_tokens": 10000,
            "cached_input_tokens": 9000,
            "output_tokens": 120,
            "latency_ms": 1400,
        },
        {
            "timestamp": datetime(2026, 12, 17, 4, 1, 0, tzinfo=timezone.utc),
            "session_id": "default",
            "role": "main",
            "source": "zai",
            "model": "glm-5.3",
            "input_tokens": 10000,
            "cached_input_tokens": 8000,
            "output_tokens": 80,
            "latency_ms": 1000,
        },
    ])
    monkeypatch.setattr(gw_main, "_db", db)
    client = TestClient(gw_main.app)

    r_page = client.get("/logs")
    assert r_page.status_code == 200
    assert ">Монитор<" in r_page.text
    assert "mon-side-nav" in r_page.text

    r_tok = client.get("/sam/stand/tokens?limit=10")
    assert r_tok.status_code == 200
    assert r_tok.headers.get("cache-control") == "no-store"
    data = r_tok.json()
    assert data["ok"] is True
    assert data["summary"]["calls"] == 2
    assert data["summary"]["cache_pct"] == 85.0
    assert data["summary"]["avg_latency_ms"] == 1200
    assert data["summary"]["p50_latency_ms"] == 1200
    assert len(data["by_group"]) == 1
    assert data["by_group"][0]["model"] == "glm-5.3"
    assert data["pagination"]["total_rows"] == 2
    assert len(data["rows"]) == 2
