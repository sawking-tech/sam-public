"""Тесты zero-Docker умолчаний: файловый Qdrant, профили compose и фильтрация /health (ADR-029, ADR-024)."""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from gateway import main, rag
from gateway.features import override_map

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("env, expected_mode, expected_suffix", [
    ({}, "path", "qdrant"),
    ({"QDRANT_URL": "   "}, "path", "qdrant"),
    ({"QDRANT_PATH": "/tmp/custom-qdrant"}, "path", "/tmp/custom-qdrant"),
    ({"QDRANT_URL": "http://localhost:6333"}, "url", "http://localhost:6333"),
    ({"QDRANT_URL": "http://qdrant.local:6333", "QDRANT_PATH": "/tmp/ignored"}, "url", "http://qdrant.local:6333"),
])
def test_resolve_qdrant_target_picks_local_path_by_default(env, expected_mode, expected_suffix):
    mode, target = rag.resolve_qdrant_target(env)
    assert mode == expected_mode
    assert target.endswith(expected_suffix)


def test_default_qdrant_factory_starts_local_file_client(tmp_path, monkeypatch):
    qdrant_dir = tmp_path / "qdrant"
    monkeypatch.delenv(rag.QDRANT_URL_ENV, raising=False)
    monkeypatch.setenv(rag.QDRANT_PATH_ENV, str(qdrant_dir))
    client = rag._default_qdrant_factory()
    try:
        assert qdrant_dir.is_dir()
        assert client.get_collections().collections == []
    finally:
        client.close()


@pytest.mark.parametrize("store_env, overrides, expected_keys", [
    ("", {}, {"sqlite", "qdrant", "mcp", "cortex"}),
    ("sqlite", {"dep:qdrant": False}, {"sqlite", "mcp", "cortex"}),
    ("sqlite", {"dep:qdrant": False, "dep:mcp": False}, {"sqlite", "cortex"}),
    ("mongo", {}, {"mongo", "qdrant", "mcp", "cortex"}),
    ("mongo", {"dep:mongo": False, "dep:qdrant": False, "dep:mcp": False}, {"cortex"}),
])
def test_health_probes_skip_disabled_dependencies(monkeypatch, store_env, overrides, expected_keys):
    if store_env:
        monkeypatch.setenv("SAM_STORE", store_env)
    else:
        monkeypatch.delenv("SAM_STORE", raising=False)
    with override_map(overrides):
        probes = main._health_probes()
    assert set(probes.keys()) == expected_keys


def test_docker_compose_marks_mongo_qdrant_and_n8n_as_optional_profiles():
    compose_path = REPO_ROOT / "docker" / "docker-compose.dev.yml"
    data = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
    services = data["services"]
    assert "mongo" in services["mongodb"].get("profiles", [])
    assert "qdrant" in services["qdrant"].get("profiles", [])
    assert "n8n" in services["n8n"].get("profiles", [])
