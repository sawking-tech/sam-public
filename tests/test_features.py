"""Тесты реестра фича-флагов и выключателей зависимостей (gateway/features.py, gateway/features_api.py, ADR-024)."""
from __future__ import annotations

import asyncio
import json
from datetime import date
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from gateway import features_api
from gateway.features import (
    DEFAULT_FEATURES_PATH,
    KEY_PATTERN,
    DependencyKeys,
    FeatureCatalog,
    FeatureKeys,
    behind_feature,
    override_features,
    override_map,
)
from gateway.json_io import load_json_config


def _write_cfg(path: Path, data: dict) -> Path:
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return path


def test_guard_every_python_constant_exists_in_features_json():
    """Guard-тест: каждая константа FeatureKeys и DependencyKeys объявлена в config/features.json."""
    raw = load_json_config(DEFAULT_FEATURES_PATH)
    feature_keys = set((raw.get("features") or {}).keys())
    dep_keys = set((raw.get("dependencies") or {}).keys())

    for attr, value in vars(FeatureKeys).items():
        if not attr.startswith("_") and isinstance(value, str):
            assert value in feature_keys, f"FeatureKeys.{attr}={value!r} отсутствует в config/features.json"
    for attr, value in vars(DependencyKeys).items():
        if not attr.startswith("_") and isinstance(value, str):
            assert value in dep_keys, f"DependencyKeys.{attr}={value!r} отсутствует в config/features.json"


def test_guard_all_declared_keys_follow_lower_kebab_dot_format():
    """Guard-тест: все ключи в config/features.json в нижнем kebab-case с точками."""
    raw = load_json_config(DEFAULT_FEATURES_PATH)
    for section in ("dependencies", "features"):
        for key in (raw.get(section) or {}):
            assert KEY_PATTERN.match(key), f"Ключ {section}.{key!r} не соответствует lower kebab-case"


@pytest.mark.parametrize("env, expected_enabled, expected_source", [
    ({}, False, "File"),
    ({"SAM_STAND": "staging"}, True, "File"),
    ({"SAM_STAND": "STAGING"}, True, "File"),
    ({"SAM_FEATURE__RADAR__ENABLED": "1"}, True, "EnvironmentVariable"),
    ({"SAM_RADAR": "1"}, True, "EnvironmentVariable"),
    ({"SAM_RADAR": "1", "SAM_FEATURE__RADAR__ENABLED": "0"}, False, "EnvironmentVariable"),
])
def test_feature_layers_and_case_insensitive_lookup(tmp_path, env, expected_enabled, expected_source):
    cfg = _write_cfg(tmp_path / "features.json", {
        "dependencies": {},
        "features": {
            "radar": {
                "enabled": False,
                "environments": {"Staging": True},
                "legacyEnv": "SAM_RADAR",
            },
        },
    })
    catalog = FeatureCatalog(path=cfg, environ=env)
    state = catalog.feature_state("RADAR")
    assert state.key == "radar"
    assert state.enabled is expected_enabled
    assert state.source == expected_source


def test_pinned_flag_beats_environment_variable(tmp_path):
    cfg = _write_cfg(tmp_path / "features.json", {
        "dependencies": {},
        "features": {
            "sandbox": {"enabled": False, "pinned": True},
        },
    })
    catalog = FeatureCatalog(path=cfg, environ={"SAM_FEATURE__SANDBOX__ENABLED": "1"})
    state = catalog.feature_state("sandbox")
    assert state.enabled is False
    assert state.source == "Pinned"
    assert state.pinned is True


def test_dependency_off_cascades_to_requiring_features_and_logs_running_without(tmp_path):
    cfg = _write_cfg(tmp_path / "features.json", {
        "dependencies": {
            "docker": {"enabled": True},
            "mcp": {"enabled": True},
        },
        "features": {
            "sandbox": {"enabled": True, "requires": ["dep:docker"]},
            "apps": {"enabled": True, "requires": ["dep:docker"]},
            "workflows": {"enabled": True, "requires": []},
        },
    })
    catalog = FeatureCatalog(path=cfg, environ={"SAM_DEP__DOCKER__ENABLED": "0"})
    assert catalog.is_dependency_enabled("docker") is False
    assert catalog.is_dependency_enabled("mcp") is True

    sandbox = catalog.feature_state("sandbox")
    assert sandbox.enabled is False
    assert sandbox.source == "DependencyOff"
    assert sandbox.blocked_by == ("dep:docker",)
    assert catalog.is_enabled("apps") is False
    assert catalog.is_enabled("workflows") is True
    assert catalog.running_without_line() == "[WRN] Running without: docker=false"


@pytest.mark.parametrize("expires_at, expected_expired", [
    ("2026-12-15", True),
    ("2026-12-16", False),
    ("2027-01-01", False),
    (None, False),
])
def test_feature_expiry_detection(tmp_path, expires_at, expected_expired):
    cfg = _write_cfg(tmp_path / "features.json", {
        "dependencies": {},
        "features": {"temp-flag": {"enabled": True, "expiresAt": expires_at}},
    })
    catalog = FeatureCatalog(path=cfg, environ={}, today=lambda: date(2026, 12, 16))
    assert catalog.feature_state("temp-flag").expired is expected_expired


@pytest.mark.asyncio
async def test_contextvar_overrides_are_isolated_across_async_tasks(tmp_path):
    cfg = _write_cfg(tmp_path / "features.json", {
        "dependencies": {},
        "features": {"radar": {"enabled": False}},
    })
    catalog = FeatureCatalog(path=cfg, environ={})

    async def worker(val: bool) -> tuple[bool, str]:
        with override_features(radar=val):
            await asyncio.sleep(0.01)
            st = catalog.feature_state("radar")
            return st.enabled, st.source

    res_true, res_false = await asyncio.gather(worker(True), worker(False))
    assert res_true == (True, "Override")
    assert res_false == (False, "Override")
    assert catalog.feature_state("radar").enabled is False


def test_behind_feature_decorator_attaches_metadata():
    @behind_feature("voice.fast-boundary", remove_with=True)
    def sample():
        return 42

    assert sample() == 42
    assert getattr(sample, "__feature_key__") == "voice.fast-boundary"
    assert getattr(sample, "__remove_with_feature__") is True


def test_features_api_returns_readonly_snapshot(tmp_path):
    cfg = _write_cfg(tmp_path / "features.json", {
        "dependencies": {"docker": {"enabled": False}},
        "features": {
            "sandbox": {"enabled": True, "requires": ["dep:docker"], "expiresAt": "2020-01-01"},
        },
    })
    catalog = FeatureCatalog(path=cfg, environ={}, today=lambda: date(2026, 12, 16))
    app = FastAPI()
    app.include_router(features_api.make_router(lambda: catalog))
    client = TestClient(app)

    resp = client.get("/sam/features")
    assert resp.status_code == 200
    body = resp.json()
    assert body["runningWithout"] == ["docker"]
    assert body["expired"] == ["sandbox"]
    assert body["features"][0]["source"] == "DependencyOff"
    assert body["features"][0]["enabled"] is False

    with override_map({"dep:docker": True}):
        resp2 = client.get("/sam/features")
        assert resp2.json()["features"][0]["enabled"] is True
