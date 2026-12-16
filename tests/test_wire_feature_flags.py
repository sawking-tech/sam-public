"""Тесты подключения config/features.json ко всем модулям SAM и list_capabilities (ADR-024)."""
from __future__ import annotations

import pytest

from gateway import dream, memory_extract, radar_switch, rag, sandbox, workflows
from gateway.features import FeatureKeys, override_map
from gateway.tools import apps as apps_tool
from gateway.tools.capabilities import list_capabilities_impl


@pytest.mark.parametrize("key, check_fn", [
    (FeatureKeys.RADAR, radar_switch.enabled),
    (FeatureKeys.WORKFLOWS, workflows.is_enabled),
    (FeatureKeys.DREAM, dream.is_enabled),
    (FeatureKeys.MEMORY_AUTOWRITE, memory_extract.is_enabled),
    (FeatureKeys.RAG_LEXICAL, rag.lexical_enabled),
])
@pytest.mark.parametrize("value", [True, False])
def test_module_switches_read_from_feature_catalog(key, check_fn, value):
    with override_map({key: value}):
        assert check_fn() is value


def test_sandbox_refuses_when_docker_dependency_is_off(tmp_path):
    called = []
    with override_map({"dep:docker": False}):
        out = sandbox.run({"command": "python -c 'print(1)'"}, root=tmp_path, runner=lambda *a, **kw: called.append(a))
    assert not called
    assert "sandbox" in out.text and "dep:docker" in out.text


def test_apps_tools_refuse_when_docker_dependency_is_off(tmp_path):
    called = []
    with override_map({"dep:docker": False}):
        res_make = apps_tool.app_make_impl(
            {"name": "demo", "command": "python -m http.server 8000", "files": {"index.html": "<p>hi</p>"}},
            tmp_path, emit=lambda _: None, run=lambda *a, **kw: called.append(a),
        )
        res_upd = apps_tool.app_update_impl(
            {"app": "demo", "files": {"index.html": "<p>hi2</p>"}},
            tmp_path, emit=lambda _: None, run=lambda *a, **kw: called.append(a),
        )
    assert not called
    assert "apps" in res_make and "dep:docker" in res_make
    assert "apps" in res_upd and "dep:docker" in res_upd


def test_list_capabilities_reports_disabled_features_and_hides_paused():
    with override_map({"dep:docker": False, FeatureKeys.RADAR: False}):
        text = list_capabilities_impl({}, main_tools={}, worker_tools=[])
    assert "ВЫКЛЮЧЕННЫЕ ФИЧИ И ЗАВИСИМОСТИ" in text
    assert "dep:docker" in text
    assert "sandbox (из-за dep:docker)" in text
    assert "apps (из-за dep:docker)" in text
    assert "radar" not in text
