"""Параметризованные тесты единых фичефлагов модулей (канонические SAM_DEP__*__ENABLED): stand_checks, /health disabled, restart и CLI (#64)."""
from __future__ import annotations

import pytest

from gateway import features, health, restart, stand_checks as sc


@pytest.mark.parametrize(
    "env,expected_off",
    [
        ({"SAM_DEP__VOICE__ENABLED": "false"}, {"voice", "bridge", "tts"}),
        ({"SAM_DEP__TTS__ENABLED": "false"}, {"tts"}),
        ({"SAM_DEP__MCP__ENABLED": "false"}, {"mcp"}),
        ({"SAM_DEP__EMBEDDER__ENABLED": "false"}, {"embedder"}),
        ({"SAM_DEP__VOICE__ENABLED": "false", "SAM_DEP__MCP__ENABLED": "false"}, {"voice", "bridge", "tts", "mcp"}),
    ],
)
def test_stand_checks_switched_off_respects_feature_flags(env: dict[str, str], expected_off: set[str]):
    cat = features.FeatureCatalog(environ=env)
    off = sc.switched_off(catalog=cat)
    assert expected_off.issubset(off)


def test_disabled_components_reports_disabled_for_off_deps_and_features():
    cat = features.FeatureCatalog(
        environ={
            "SAM_DEP__VOICE__ENABLED": "false",
            "SAM_DEP__TTS__ENABLED": "false",
            "SAM_DEP__DOCKER__ENABLED": "false",
        }
    )
    disabled = features.disabled_components(cat)
    assert disabled["voice"] == health.DISABLED
    assert disabled["tts"] == health.DISABLED
    assert disabled["docker"] == health.DISABLED
    assert disabled["sandbox"] == health.DISABLED  # каскадно выключилась через dep:docker
    assert disabled["apps"] == health.DISABLED     # каскадно выключилась через dep:docker
    assert "radar" not in disabled                 # контракт SAM-198: выключенный радар невидим в /health
    assert "mcp" not in disabled


def test_features_cli_check_exit_codes(monkeypatch):
    monkeypatch.setenv("SAM_DEP__VOICE__ENABLED", "false")
    monkeypatch.setenv("SAM_DEP__MCP__ENABLED", "true")
    assert features._cli_main(["check", "dep", "voice"]) == 1
    assert features._cli_main(["check", "dep", "mcp"]) == 0
    assert features._cli_main(["check", "feature", "radar"]) == 1
    assert features._cli_main(["bad"]) == 2


@pytest.mark.parametrize("module_name", ["common.features", "gateway.features"])
def test_features_cli_subprocess_respects_disabled_flag(module_name):
    import os
    import subprocess
    import sys

    env = {**os.environ, "SAM_DEP__VOICE__ENABLED": "false", "SAM_DEP__TTS__ENABLED": "false"}
    res_voice = subprocess.run([sys.executable, "-m", module_name, "check", "dep", "voice"], env=env)
    res_tts = subprocess.run([sys.executable, "-m", module_name, "check", "dep", "tts"], env=env)
    assert res_voice.returncode == 1
    assert res_tts.returncode == 1


def test_restart_refuses_disabled_components():
    env = {
        "SAM_DEP__VOICE__ENABLED": "false",
        "SAM_DEP__TTS__ENABLED": "false",
        "SAM_DEP__MCP__ENABLED": "true",
    }
    allowed = restart.names(env)
    assert "voice" not in allowed and "bridge" not in allowed and "tts" not in allowed and "cosy" not in allowed
    assert "mcp" in allowed and "gateway" in allowed
    p = restart.plan("voice", env, windows=True)
    assert p.kind == restart.REFUSED
