"""Инструмент SAM для регистрации и снятия плагинов внешнего Супервизора (`config/supervisor.d/`).

Позволяет самой SAM подключать под наблюдение новые БД, MCP-серверы и микросервисы
с гибкой нормализацией контракта пробы, не позволяя при этом снимать или переопределять
базовые службы стенда (`BUILTIN_SERVICE_NAMES`).
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from supervisor.plugins import (
    BUILTIN_SERVICE_NAMES,
    DEFAULT_PLUGINS_SUBDIR,
    PLUGINS_DIR_ENV,
    list_plugin_files,
    register_plugin_file,
    unregister_plugin_file,
)

_DEFAULT_REPO_ROOT = Path(__file__).resolve().parent.parent.parent


def resolve_plugins_dir(repo_root: Path | None = None, plugins_dir: Path | None = None) -> Path:
    if plugins_dir is not None:
        return Path(plugins_dir)
    env_dir = (os.getenv(PLUGINS_DIR_ENV) or "").strip()
    if env_dir:
        return Path(env_dir)
    root = Path(repo_root) if repo_root is not None else _DEFAULT_REPO_ROOT
    return root / DEFAULT_PLUGINS_SUBDIR


def supervisor_plugin_impl(
    params: dict[str, Any],
    *,
    plugins_dir: Path | None = None,
    repo_root: Path | None = None,
) -> str:
    """Выполнить действие над плагинами Супервизора: `list` | `register` | `unregister`."""
    target_dir = resolve_plugins_dir(repo_root=repo_root, plugins_dir=plugins_dir)
    action = str(params.get("action") or "list").strip().lower()

    if action == "list":
        plugins = list_plugin_files(target_dir)
        return json.dumps(
            {
                "ok": True,
                "plugins": plugins,
                "protected_builtins": sorted(BUILTIN_SERVICE_NAMES),
            },
            ensure_ascii=False,
        )

    if action == "register":
        raw_plugin = params.get("plugin")
        if isinstance(raw_plugin, str):
            try:
                raw_plugin = json.loads(raw_plugin)
            except ValueError as exc:
                return json.dumps({"ok": False, "error": f"невалидный JSON в plugin: {exc}"}, ensure_ascii=False)
        if not isinstance(raw_plugin, dict):
            raw_plugin = {k: v for k, v in params.items() if k not in ("action", "plugin")}
        try:
            plugin, path = register_plugin_file(raw_plugin, target_dir)
        except ValueError as exc:
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)
        return json.dumps(
            {
                "ok": True,
                "name": plugin.name,
                "file": path.name,
                "tier": plugin.tier,
                "probe_type": plugin.probe.type,
                "restart_type": plugin.restart.type,
            },
            ensure_ascii=False,
        )

    if action == "unregister":
        name = str(params.get("name") or "").strip()
        if not name:
            return json.dumps({"ok": False, "error": "нужно имя плагина 'name'"}, ensure_ascii=False)
        try:
            removed = unregister_plugin_file(name, target_dir)
        except ValueError as exc:
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)
        if not removed:
            return json.dumps({"ok": False, "error": f"плагин {name!r} не найден"}, ensure_ascii=False)
        return json.dumps({"ok": True, "removed": name}, ensure_ascii=False)

    return json.dumps(
        {"ok": False, "error": f"неизвестное action: {action!r} (list, register, unregister)"},
        ensure_ascii=False,
    )
