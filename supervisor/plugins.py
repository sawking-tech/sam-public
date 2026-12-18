"""Единая плагинная модель проверок и рестартов для внешнего Супервизора.

Любой модуль стенда, контейнер БД/приложения или новая внешняя служба (MCP, БД,
микросервис) описываются одним контрактом `CheckPlugin` (проба + команда рестарта +
условия фичефлагов `requires` + зависимости `depends_on`). Новые службы подключаются
через JSON-файл в `config/supervisor.d/` или через `PluginRegistry`, без правок ядра.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlsplit

from common.features import DependencyKeys, FeatureCatalog, FeatureKeys, default_catalog
from common.json_io import load_json_config

PLUGINS_DIR_ENV = "SAM_SUPERVISOR_PLUGINS_DIR"
DEFAULT_PLUGINS_SUBDIR = Path("config") / "supervisor.d"
DEFAULT_APPS_SUBDIR = Path("data") / "apps"
LOCAL_DOCKER_HOSTS = frozenset({"localhost", "127.0.0.1", "0.0.0.0"})
VALID_PROBE_TYPES = frozenset({
    "http",
    "pulse",
    "process",
    "docker",
    "tcp",
    "command",
    "gateway_component",
    "composite",
})
VALID_RESTART_TYPES = frozenset({"command", "docker_compose", "docker_container", "http_post", "none"})
TIER_PRIORITY = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}
SAFE_PLUGIN_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9:._-]{0,63}$")
BUILTIN_SERVICE_NAMES = frozenset({
    "gateway",
    "cortex",
    "mcp",
    "embedder",
    "voice",
    "bridge",
    "tts",
    "radar",
    "docker:sam-mongo",
    "docker:sam-qdrant",
})
_ENV_TEMPLATE_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


@dataclass(frozen=True)
class ProbeSpec:
    """Описание способа проверки живости службы."""

    type: str
    config: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RestartSpec:
    """Описание способа детерминированного подъёма службы."""

    type: str = "none"
    config: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class CheckPlugin:
    """Единый контракт плагина наблюдения и восстановления."""

    name: str
    kind: str
    tier: str
    priority: int
    role: str
    probe: ProbeSpec
    restart: RestartSpec = field(default_factory=RestartSpec)
    requires: tuple[str, ...] = ()
    depends_on: tuple[str, ...] = ()
    enabled: bool = True
    source: str = "builtin"


@dataclass(frozen=True)
class WatchPlan:
    """Активный набор плагинов с учётом фичефлагов, контейнеров и выключений."""

    active: tuple[CheckPlugin, ...]
    disabled: dict[str, str]
    docker_needed: bool
    errors: tuple[str, ...] = ()


def expand_env_template(value: Any, environ: Mapping[str, str]) -> Any:
    """Подставить `${VAR}` и `${VAR:-default}` в строках/словарях/списках."""
    if isinstance(value, str):
        def _sub(match: re.Match[str]) -> str:
            var = match.group(1)
            default = match.group(2) if match.group(2) is not None else ""
            raw = environ.get(var)
            return raw if raw is not None and raw != "" else default
        return _ENV_TEMPLATE_RE.sub(_sub, value)
    if isinstance(value, dict):
        return {k: expand_env_template(v, environ) for k, v in value.items()}
    if isinstance(value, list):
        return [expand_env_template(v, environ) for v in value]
    if isinstance(value, tuple):
        return tuple(expand_env_template(v, environ) for v in value)
    return value


def _normalize_tier(raw_tier: Any, raw_priority: Any = None) -> tuple[str, int]:
    if raw_tier is not None:
        tier = str(raw_tier).strip().upper()
        if tier in TIER_PRIORITY:
            prio = int(raw_priority) if raw_priority is not None else TIER_PRIORITY[tier]
            return tier, prio
    if raw_priority is not None:
        prio = max(0, min(3, int(raw_priority)))
        return f"P{prio}", prio
    return "P3", 3


def plugin_from_dict(data: Mapping[str, Any], *, source: str = "plugin") -> CheckPlugin:
    """Построить и провалидировать `CheckPlugin` из словаря (например, из `config/supervisor.d/*.json`)."""
    if not isinstance(data, Mapping):
        raise ValueError("описание плагина должно быть JSON-объектом")
    name = str(data.get("name") or "").strip()
    if not name:
        raise ValueError("в описании плагина отсутствует непустое поле 'name'")

    raw_probe = data.get("probe")
    if not isinstance(raw_probe, Mapping):
        raise ValueError(f"плагин {name!r}: отсутствует секция 'probe'")
    probe_type = str(raw_probe.get("type") or "").strip().lower()
    if not probe_type:
        raise ValueError(f"плагин {name!r}: в 'probe' не указан 'type'")
    probe_cfg = {k: v for k, v in raw_probe.items() if k != "type"}
    probe = ProbeSpec(type=probe_type, config=probe_cfg)

    raw_restart = data.get("restart")
    if raw_restart is None:
        restart = RestartSpec()
    elif isinstance(raw_restart, Mapping):
        restart_type = str(raw_restart.get("type") or "none").strip().lower()
        restart_cfg = {k: v for k, v in raw_restart.items() if k != "type"}
        restart = RestartSpec(type=restart_type, config=restart_cfg)
    else:
        raise ValueError(f"плагин {name!r}: секция 'restart' должна быть объектом")

    tier, priority = _normalize_tier(data.get("tier"), data.get("priority"))
    requires = tuple(str(x).strip() for x in (data.get("requires") or ()) if str(x).strip())
    depends_on = tuple(str(x).strip() for x in (data.get("depends_on") or ()) if str(x).strip())

    return CheckPlugin(
        name=name,
        kind=str(data.get("kind") or "plugin").strip(),
        tier=tier,
        priority=priority,
        role=str(data.get("role") or name).strip(),
        probe=probe,
        restart=restart,
        requires=requires,
        depends_on=depends_on,
        enabled=bool(data.get("enabled", True)),
        source=source,
    )


def check_requirement(req: str, catalog: FeatureCatalog, environ: Mapping[str, str]) -> tuple[bool, str]:
    """Проверить одно условие активации плагина (`dep:*`, `feature:*`, `env:*`, `env_local_url:*`)."""
    token = (req or "").strip()
    if not token:
        return True, ""

    if token.startswith("dep:"):
        key = token[4:].strip()
        if catalog.is_dependency_enabled(key):
            return True, ""
        st = catalog.dependency_state(key)
        return False, f"{token} выключен ({st.source})"

    if token.startswith("feature:"):
        key = token[8:].strip()
        if catalog.is_enabled(key):
            return True, ""
        st = catalog.feature_state(key)
        if st.blocked_by:
            return False, f"{token} выключен ({', '.join(st.blocked_by)})"
        return False, f"{token} выключен ({st.source})"

    if token.startswith("env_local_url:"):
        var = token[len("env_local_url:"):].strip()
        raw = (environ.get(var) or "").strip()
        if not raw:
            return False, f"{var} не задан"
        host = (urlsplit(raw).hostname or "").strip().lower()
        if host in LOCAL_DOCKER_HOSTS:
            return True, ""
        return False, f"{var}={raw!r} не локальный контейнер"

    if token.startswith("env_set:"):
        var = token[len("env_set:"):].strip()
        if (environ.get(var) or "").strip():
            return True, ""
        return False, f"{var} не задан"

    if token.startswith("env:"):
        expr = token[4:].strip()
        if "=" in expr:
            var, expected = expr.split("=", 1)
            actual = (environ.get(var.strip()) or ("sqlite" if var.strip() == "SAM_STORE" else "")).strip().lower()
            if actual == expected.strip().lower():
                return True, ""
            return False, f"{var.strip()}={actual or 'unset'} (нужно {expected.strip()})"
        if (environ.get(expr) or "").strip():
            return True, ""
        return False, f"{expr} не задан"

    return False, f"неизвестное условие {token!r}"


def _windows_start_cmd(script_path: Path, switch: str) -> str:
    return f'powershell -NoProfile -ExecutionPolicy Bypass -File "{script_path}" {switch}'


def builtin_plugins(repo_root: Path, environ: Mapping[str, str]) -> list[CheckPlugin]:
    """Встроенные службы SAM, описанные единым контрактом `CheckPlugin`."""
    start_sam = repo_root / "start_sam.ps1"
    start_radar = repo_root / "start_radar.ps1"
    compose_file = "docker/docker-compose.dev.yml"
    has_cortex_cmd = bool((environ.get("SAM_RESTART_CMD_CORTEX") or "").strip())

    tts_on = default_catalog().is_dependency_enabled(DependencyKeys.TTS)
    voice_deps: tuple[str, ...] = ("tts",) if tts_on else ()

    return [
        CheckPlugin(
            name="docker:sam-mongo",
            kind="compose_container",
            tier="P0",
            priority=0,
            role="контейнер MongoDB для режима SAM_STORE=mongo",
            requires=("dep:docker", f"dep:{DependencyKeys.MONGO}", "env:SAM_STORE=mongo"),
            probe=ProbeSpec("docker", {"container": "sam-mongo"}),
            restart=RestartSpec("docker_compose", {"profile": "mongo", "file": compose_file, "container": "sam-mongo"}),
            source="builtin",
        ),
        CheckPlugin(
            name="docker:sam-qdrant",
            kind="compose_container",
            tier="P0",
            priority=0,
            role="контейнер Qdrant для локального QDRANT_URL",
            requires=("dep:docker", f"dep:{DependencyKeys.QDRANT}", "env_local_url:QDRANT_URL"),
            probe=ProbeSpec("docker", {"container": "sam-qdrant"}),
            restart=RestartSpec("docker_compose", {"profile": "qdrant", "file": compose_file, "container": "sam-qdrant"}),
            source="builtin",
        ),
        CheckPlugin(
            name="gateway",
            kind="process",
            tier="P1",
            priority=1,
            role="HTTP/WS шлюз :8000, /health, /monitor, канал до человека",
            probe=ProbeSpec(
                "composite",
                {
                    "probes": [
                        {"type": "http", "url": "${SAM_SERVER:-http://localhost:8000}/health"},
                        {"type": "process", "match": "uvicorn gateway.main:app"},
                    ]
                },
            ),
            restart=RestartSpec(
                "command",
                {
                    "env_override": "SAM_RESTART_CMD_GATEWAY",
                    "windows_cmd": _windows_start_cmd(start_sam, "-Gateway"),
                },
            ),
            source="builtin",
        ),
        CheckPlugin(
            name="cortex",
            kind="cortex",
            tier="P1",
            priority=1,
            role="агентское ядро Cortex за ACP",
            depends_on=() if has_cortex_cmd else ("gateway",),
            probe=ProbeSpec("gateway_component", {"component": "cortex", "pulse_file": "cortex.health"}),
            restart=RestartSpec(
                "http_post",
                {
                    "env_override": "SAM_RESTART_CMD_CORTEX",
                    "url": "${SAM_SERVER:-http://localhost:8000}/sam/stand/restart",
                    "body": {"name": "cortex", "force": False},
                },
            ),
            source="builtin",
        ),
        CheckPlugin(
            name="embedder",
            kind="process",
            tier="P2",
            priority=2,
            role="локальный эмбеддер :10204 для поиска по памяти",
            requires=(f"dep:{DependencyKeys.EMBEDDER}",),
            probe=ProbeSpec("http", {"url": "${SAM_EMBEDDER_URL:-http://127.0.0.1:10204}/health"}),
            restart=RestartSpec(
                "command",
                {
                    "env_override": "SAM_RESTART_CMD_EMBEDDER",
                    "windows_cmd": _windows_start_cmd(start_sam, "-Embedder"),
                },
            ),
            source="builtin",
        ),
        CheckPlugin(
            name="mcp",
            kind="process",
            tier="P2",
            priority=2,
            role="агрегатор инструментов ПК :3000",
            requires=(f"dep:{DependencyKeys.MCP}",),
            probe=ProbeSpec("http", {"url": "http://127.0.0.1:${MCP_PORT:-3000}/health"}),
            restart=RestartSpec(
                "command",
                {
                    "env_override": "SAM_RESTART_CMD_MCP",
                    "windows_cmd": _windows_start_cmd(start_sam, "-Mcp"),
                },
            ),
            source="builtin",
        ),
        CheckPlugin(
            name="tts",
            kind="process",
            tier="P3",
            priority=3,
            role="синтез речи Silero :10202",
            requires=(f"dep:{DependencyKeys.VOICE}", f"dep:{DependencyKeys.TTS}"),
            probe=ProbeSpec("process", {"match": "voice.layer.tts_silero_server"}),
            restart=RestartSpec(
                "command",
                {
                    "env_override": "SAM_RESTART_CMD_TTS",
                    "windows_cmd": _windows_start_cmd(start_sam, "-Tts"),
                },
            ),
            source="builtin",
        ),
        CheckPlugin(
            name="voice",
            kind="process",
            tier="P3",
            priority=3,
            role="слух и озвучка voice.layer.voice",
            requires=(f"dep:{DependencyKeys.VOICE}",),
            depends_on=voice_deps,
            probe=ProbeSpec(
                "composite",
                {
                    "probes": [
                        {"type": "pulse", "file": "voice.health"},
                        {"type": "process", "match": "voice.layer.voice"},
                    ]
                },
            ),
            restart=RestartSpec(
                "command",
                {
                    "env_override": "SAM_RESTART_CMD_VOICE",
                    "windows_cmd": _windows_start_cmd(start_sam, "-Voice"),
                },
            ),
            source="builtin",
        ),
        CheckPlugin(
            name="bridge",
            kind="process",
            tier="P3",
            priority=3,
            role="мост голоса к шлюзу voice.layer.bridge",
            requires=(f"dep:{DependencyKeys.VOICE}",),
            depends_on=("voice", "gateway"),
            probe=ProbeSpec(
                "composite",
                {
                    "probes": [
                        {"type": "pulse", "file": "bridge.health"},
                        {"type": "process", "match": "voice.layer.bridge"},
                    ]
                },
            ),
            restart=RestartSpec(
                "command",
                {
                    "env_override": "SAM_RESTART_CMD_BRIDGE",
                    "windows_cmd": _windows_start_cmd(start_sam, "-Bridge"),
                },
            ),
            source="builtin",
        ),
        CheckPlugin(
            name="radar",
            kind="process",
            tier="P3",
            priority=3,
            role="радар присутствия :8010",
            requires=(f"feature:{FeatureKeys.RADAR}",),
            probe=ProbeSpec("http", {"url": "${SAM_RADAR_URL:-http://127.0.0.1:8010}/health"}),
            restart=RestartSpec(
                "command",
                {
                    "env_override": "SAM_RESTART_CMD_RADAR",
                    "windows_cmd": f'powershell -NoProfile -ExecutionPolicy Bypass -File "{start_radar}"',
                },
            ),
            source="builtin",
        ),
    ]


def discover_app_plugins(apps_dir: Path) -> list[CheckPlugin]:
    """Собрать `CheckPlugin` для Docker-контейнеров живых приложений из `data/apps/*/app.json`."""
    if not apps_dir.is_dir():
        return []
    found: list[CheckPlugin] = []
    for entry in sorted(apps_dir.iterdir()):
        if not entry.is_dir():
            continue
        manifest = entry / "app.json"
        if not manifest.is_file():
            continue
        try:
            doc = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(doc, dict):
            continue
        app_id = str(doc.get("id") or entry.name).strip()
        runtime = str(doc.get("runtime") or "docker").strip().lower()
        wanted = str(doc.get("wanted") or "running").strip().lower()
        if not app_id or runtime != "docker" or wanted != "running":
            continue

        app_name = f"docker:sam-app-{app_id}"
        edge_name = f"docker:sam-app-{app_id}-edge"
        app_container = f"sam-app-{app_id}"
        edge_container = f"sam-app-{app_id}-edge"
        reqs = (f"dep:{DependencyKeys.DOCKER}", f"feature:{FeatureKeys.APPS}")
        found.append(
            CheckPlugin(
                name=app_name,
                kind="app_container",
                tier="P3",
                priority=3,
                role=f"контейнер приложения {doc.get('name') or app_id}",
                requires=reqs,
                probe=ProbeSpec("docker", {"container": app_container}),
                restart=RestartSpec(
                    "docker_container",
                    {"container": app_container, "app_id": app_id, "apps_dir": str(apps_dir)},
                ),
                source="apps",
            )
        )
        found.append(
            CheckPlugin(
                name=edge_name,
                kind="app_container",
                tier="P3",
                priority=3,
                role=f"edge-прокси приложения {doc.get('name') or app_id}",
                requires=reqs,
                depends_on=(app_name,),
                probe=ProbeSpec("docker", {"container": edge_container}),
                restart=RestartSpec(
                    "docker_container",
                    {"container": edge_container, "app_id": app_id, "apps_dir": str(apps_dir)},
                ),
                source="apps",
            )
        )
    return found


def load_plugins_dir(plugins_dir: Path) -> tuple[list[CheckPlugin], list[str]]:
    """Загрузить drop-in плагины из `config/supervisor.d/*.json` (файлы с `_` пропускаются)."""
    if not plugins_dir.is_dir():
        return [], []
    plugins: list[CheckPlugin] = []
    errors: list[str] = []
    for path in sorted(plugins_dir.glob("*.json")):
        if path.name.startswith("_"):
            continue
        try:
            doc = load_json_config(path)
        except Exception as exc:
            errors.append(f"{path.name}: ошибка чтения JSON ({exc})")
            continue
        items = doc.get("plugins") if isinstance(doc, Mapping) and "plugins" in doc else [doc]
        if not isinstance(items, list):
            errors.append(f"{path.name}: поле 'plugins' должно быть списком")
            continue
        for idx, item in enumerate(items):
            try:
                plugins.append(plugin_from_dict(item, source=f"file:{path.name}"))
            except ValueError as exc:
                errors.append(f"{path.name}[{idx}]: {exc}")
    return plugins, errors


def _uses_docker(probe: ProbeSpec) -> bool:
    if probe.type == "docker":
        return True
    if probe.type == "composite":
        for child in probe.config.get("probes") or ():
            if isinstance(child, Mapping) and str(child.get("type") or "").lower() == "docker":
                return True
    return False


class PluginRegistry:
    """Программный реестр плагинов с приоритетом: extra > files > apps > builtin."""

    def __init__(self) -> None:
        self._extra: dict[str, CheckPlugin] = {}

    def register(self, plugin: CheckPlugin) -> None:
        """Зарегистрировать или переопределить плагин в памяти."""
        self._extra[plugin.name] = plugin

    def unregister(self, name: str) -> bool:
        if name in BUILTIN_SERVICE_NAMES:
            raise ValueError(f"базовую службу {name!r} нельзя снять из Супервизора")
        return self._extra.pop(name, None) is not None

    def resolve(
        self,
        repo_root: Path,
        *,
        environ: Mapping[str, str] | None = None,
        catalog: FeatureCatalog | None = None,
        off: set[str] | None = None,
        plugins_dir: Path | None = None,
        apps_dir: Path | None = None,
        extra_plugins: tuple[CheckPlugin, ...] = (),
    ) -> WatchPlan:
        env = os.environ if environ is None else environ
        cat = catalog or FeatureCatalog(path=repo_root / "config" / "features.json", environ=env)
        off_set = (
            set(off)
            if off is not None
            else {n.strip() for n in (env.get("SAM_STAND_WATCH_OFF") or "").split(",") if n.strip()}
        )

        raw_apps = apps_dir if apps_dir is not None else (
            Path(env["SAM_APPS_DIR"]) if (env.get("SAM_APPS_DIR") or "").strip() else repo_root / DEFAULT_APPS_SUBDIR
        )
        raw_plugins = plugins_dir if plugins_dir is not None else (
            Path(env[PLUGINS_DIR_ENV]) if (env.get(PLUGINS_DIR_ENV) or "").strip() else repo_root / DEFAULT_PLUGINS_SUBDIR
        )

        merged: dict[str, CheckPlugin] = {}
        for pl in builtin_plugins(repo_root, env):
            merged[pl.name] = pl
        for pl in discover_app_plugins(raw_apps):
            merged[pl.name] = pl
        file_plugins, errors = load_plugins_dir(raw_plugins)
        for pl in file_plugins:
            if pl.name in BUILTIN_SERVICE_NAMES:
                errors.append(f"базовую службу {pl.name!r} нельзя переопределить или снять плагином")
                continue
            merged[pl.name] = pl
        for pl in self._extra.values():
            merged[pl.name] = pl
        for pl in extra_plugins:
            merged[pl.name] = pl

        # Фикс зависимости voice -> tts при наличии кастомного builtin/catalog
        if "voice" in merged and merged["voice"].source == "builtin":
            voice_pl = merged["voice"]
            deps = ("tts",) if cat.is_dependency_enabled(DependencyKeys.TTS) else ()
            if voice_pl.depends_on != deps:
                merged["voice"] = CheckPlugin(
                    name=voice_pl.name,
                    kind=voice_pl.kind,
                    tier=voice_pl.tier,
                    priority=voice_pl.priority,
                    role=voice_pl.role,
                    probe=voice_pl.probe,
                    restart=voice_pl.restart,
                    requires=voice_pl.requires,
                    depends_on=deps,
                    enabled=voice_pl.enabled,
                    source=voice_pl.source,
                )

        active: list[CheckPlugin] = []
        disabled: dict[str, str] = {}

        for name, pl in merged.items():
            if not pl.enabled:
                disabled[name] = "отключён в описании плагина"
                continue
            if name in off_set:
                disabled[name] = "отключён через SAM_STAND_WATCH_OFF"
                continue
            reason = ""
            for req in pl.requires:
                ok, fail_reason = check_requirement(req, cat, env)
                if not ok:
                    reason = fail_reason
                    break
            if reason:
                disabled[name] = reason
                continue
            active.append(pl)

        active.sort(key=lambda p: (p.priority, p.name))
        docker_needed = any(_uses_docker(p.probe) for p in active)
        return WatchPlan(
            active=tuple(active),
            disabled=disabled,
            docker_needed=docker_needed,
            errors=tuple(errors),
        )


def resolve_watch_plan(
    repo_root: Path,
    *,
    environ: Mapping[str, str] | None = None,
    catalog: FeatureCatalog | None = None,
    off: set[str] | None = None,
    plugins_dir: Path | None = None,
    apps_dir: Path | None = None,
    extra_plugins: tuple[CheckPlugin, ...] = (),
) -> WatchPlan:
    """Собрать актуальный `WatchPlan` из встроенных, app- и drop-in плагинов."""
    return PluginRegistry().resolve(
        repo_root,
        environ=environ,
        catalog=catalog,
        off=off,
        plugins_dir=plugins_dir,
        apps_dir=apps_dir,
        extra_plugins=extra_plugins,
    )


def _validate_plugin_name(name: str) -> str:
    clean = (name or "").strip()
    if not clean or not SAFE_PLUGIN_NAME_RE.match(clean) or ".." in clean:
        raise ValueError(f"некорректное имя плагина {name!r}: допустимы [a-z0-9:._-]")
    if clean in BUILTIN_SERVICE_NAMES:
        raise ValueError(f"базовую службу {clean!r} нельзя переопределить или снять через плагин")
    return clean


def plugin_filename(name: str) -> str:
    """Безопасное имя JSON-файла в `config/supervisor.d/` для плагина (без двоеточий на Windows)."""
    clean = _validate_plugin_name(name)
    return f"{clean.replace(':', '__')}.json"


def register_plugin_file(data: Mapping[str, Any], plugins_dir: Path) -> tuple[CheckPlugin, Path]:
    """Сохранить пользовательский/SAM drop-in плагин в `config/supervisor.d/*.json` с валидацией."""
    plugin = plugin_from_dict(data, source="plugin")
    clean_name = _validate_plugin_name(plugin.name)
    if plugin.probe.type not in VALID_PROBE_TYPES:
        raise ValueError(f"неизвестный тип пробы {plugin.probe.type!r}")
    if plugin.restart.type not in VALID_RESTART_TYPES:
        raise ValueError(f"неизвестный тип рестарта {plugin.restart.type!r}")

    payload: dict[str, Any] = {
        "name": clean_name,
        "kind": plugin.kind or "plugin",
        "tier": plugin.tier,
        "role": plugin.role or clean_name,
        "enabled": bool(plugin.enabled),
        "requires": list(plugin.requires),
        "depends_on": list(plugin.depends_on),
        "probe": {"type": plugin.probe.type, **{k: v for k, v in plugin.probe.config.items() if v != ""}},
    }
    if plugin.restart.type != "none" or plugin.restart.config:
        payload["restart"] = {"type": plugin.restart.type, **{k: v for k, v in plugin.restart.config.items() if v != ""}}

    target_dir = Path(plugins_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / plugin_filename(clean_name)
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, target)
    return plugin_from_dict(payload, source=f"file:{target.name}"), target


def unregister_plugin_file(name: str, plugins_dir: Path) -> bool:
    """Удалить drop-in плагин из `config/supervisor.d/`. Базовые службы защищены."""
    clean = (name or "").strip()
    if clean in BUILTIN_SERVICE_NAMES:
        raise ValueError(f"базовую службу {clean!r} нельзя снять из Супервизора")
    target_dir = Path(plugins_dir)
    if not target_dir.is_dir():
        return False
    direct = target_dir / plugin_filename(clean)
    if direct.is_file():
        direct.unlink()
        return True
    for path in sorted(target_dir.glob("*.json")):
        if path.name.startswith("_"):
            continue
        try:
            doc = load_json_config(path)
        except Exception:
            continue
        if isinstance(doc, Mapping) and str(doc.get("name") or "").strip() == clean:
            path.unlink()
            return True
    return False


def list_plugin_files(plugins_dir: Path) -> list[dict[str, Any]]:
    """Список зарегистрированных drop-in плагинов в `config/supervisor.d/`."""
    target_dir = Path(plugins_dir)
    if not target_dir.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for path in sorted(target_dir.glob("*.json")):
        if path.name.startswith("_"):
            continue
        try:
            doc = load_json_config(path)
            plugin = plugin_from_dict(doc, source=f"file:{path.name}")
        except Exception as exc:
            out.append({"file": path.name, "error": str(exc), "builtin": False})
            continue
        out.append(
            {
                "file": path.name,
                "name": plugin.name,
                "kind": plugin.kind,
                "tier": plugin.tier,
                "role": plugin.role,
                "enabled": plugin.enabled,
                "probe_type": plugin.probe.type,
                "restart_type": plugin.restart.type,
                "requires": list(plugin.requires),
                "depends_on": list(plugin.depends_on),
                "builtin": False,
            }
        )
    return out
