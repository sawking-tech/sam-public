"""Реестр фича-флагов и выключателей зависимостей SAM (ADR-024).

Единственный источник конфигурации — `config/features.json` (ключи метаданных `_comment*`/`_note*`
отбрасываются через `gateway/json_io.py`).

Слои вычисления:
  1. `File` (`enabled` и `environments[SAM_STAND]` без учёта регистра)
  2. `EnvironmentVariable` (`SAM_FEATURE__<KEY>__ENABLED` / `SAM_DEP__<KEY>__ENABLED` и `legacyEnv`)
  3. `Pinned` (`pinned: true` в файле перекрывает переменные окружения)
  4. `Override` (`override_features(...)` в `ContextVar` — для изоляции параллельных тестов)
  5. `DependencyOff` (каскадное выключение, если в `requires` есть выключенная зависимость)
"""
from __future__ import annotations

import os
import re
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, TypeVar

from .json_io import load_json_config

DEFAULT_FEATURES_PATH = Path(__file__).resolve().parents[1] / "config" / "features.json"
STAND_ENV = "SAM_STAND"
FEATURE_ENV_PREFIX = "SAM_FEATURE__"
DEP_ENV_PREFIX = "SAM_DEP__"
DEP_REF_PREFIX = "dep:"
TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
FALSE_VALUES = frozenset({"0", "false", "no", "off"})
KEY_PATTERN = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*(?:\.[a-z0-9]+(?:-[a-z0-9]+)*)*$")

_F = TypeVar("_F", bound=Callable[..., Any])
_overrides_var: ContextVar[dict[str, bool] | None] = ContextVar("sam_feature_overrides", default=None)


class FeatureKeys:
    """Канонические ключи фич, используемые в коде Python (UI-only флаги констант не требуют)."""

    RADAR = "radar"
    SANDBOX = "sandbox"
    APPS = "apps"
    WORKFLOWS = "workflows"
    DREAM = "dream"
    MEMORY_AUTOWRITE = "memory.autowrite"
    RAG_LEXICAL = "rag.lexical"
    VOICE_FAST_BOUNDARY = "voice.fast-boundary"


class DependencyKeys:
    """Канонические ключи инфраструктурных зависимостей стенда."""

    MONGO = "mongo"
    QDRANT = "qdrant"
    DOCKER = "docker"
    VOICE = "voice"
    TTS = "tts"
    MCP = "mcp"
    EMBEDDER = "embedder"


@dataclass(frozen=True)
class FlagState:
    """Вычисленное состояние фича-флага или зависимости."""

    key: str
    kind: str  # "feature" | "dependency"
    enabled: bool
    source: str  # File | EnvironmentVariable | Pinned | Override | DependencyOff | Default
    effect: str = "enables"
    description: str = ""
    owner: str = ""
    ticket: str = ""
    expires_at: str | None = None
    expired: bool = False
    pinned: bool = False
    requires: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()
    blocked_by: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "kind": self.kind,
            "enabled": self.enabled,
            "source": self.source,
            "effect": self.effect,
            "description": self.description,
            "owner": self.owner,
            "ticket": self.ticket,
            "expiresAt": self.expires_at,
            "expired": self.expired,
            "pinned": self.pinned,
            "requires": list(self.requires),
            "tags": list(self.tags),
            "blockedBy": list(self.blocked_by),
        }


def behind_feature(key: str, *, remove_with: bool = True) -> Callable[[_F], _F]:
    """Помечает функцию или класс как существующие ради флага `key` (для поиска при снятии флага)."""
    def decorator(obj: _F) -> _F:
        setattr(obj, "__feature_key__", key)
        setattr(obj, "__remove_with_feature__", remove_with)
        return obj
    return decorator


@contextmanager
def override_features(**flags: bool) -> Iterator[None]:
    """Временно переопределяет флаги/зависимости в текущем ContextVar (безопасно для async и pytest -n auto).

    Для зависимостей передаётся ключ вида `dep_docker=False` или через словарь `override_map`.
    """
    normalized = {k.lower(): bool(v) for k, v in flags.items()}
    with override_map(normalized):
        yield


@contextmanager
def override_map(overrides: Mapping[str, bool]) -> Iterator[None]:
    """Контекстный менеджер переопределения любых ключей (включая `voice.fast-boundary` и `dep:docker`)."""
    current = dict(_overrides_var.get() or {})
    for k, v in overrides.items():
        current[k.lower()] = bool(v)
    token = _overrides_var.set(current)
    try:
        yield
    finally:
        _overrides_var.reset(token)


def _env_name(prefix: str, key: str) -> str:
    return f"{prefix}{key.upper().replace('.', '_').replace('-', '_')}__ENABLED"


def _parse_bool(raw: str | None) -> bool | None:
    if raw is None:
        return None
    val = raw.strip().lower()
    if val in TRUE_VALUES:
        return True
    if val in FALSE_VALUES:
        return False
    return None


def _is_expired(expires_at: str | None, today: date) -> bool:
    if not expires_at:
        return False
    try:
        return date.fromisoformat(expires_at) < today
    except ValueError:
        return False


class FeatureCatalog:
    """Каталог фича-флагов и зависимостей с перечитыванием файла по `mtime`."""

    def __init__(self, path: Path = DEFAULT_FEATURES_PATH,
                 environ: Mapping[str, str] | None = None,
                 today: Callable[[], date] = date.today):
        self._path = Path(path)
        self._environ = environ
        self._today = today
        self._mtime: float | None = None
        self._raw: dict[str, Any] = {"dependencies": {}, "features": {}}
        self._dep_index: dict[str, str] = {}
        self._feat_index: dict[str, str] = {}

    def _env(self) -> Mapping[str, str]:
        return os.environ if self._environ is None else self._environ

    def _reload_if_changed(self) -> None:
        if not self._path.is_file():
            self._raw = {"dependencies": {}, "features": {}}
            self._dep_index, self._feat_index = {}, {}
            self._mtime = None
            return
        mtime = self._path.stat().st_mtime
        if self._mtime == mtime:
            return
        loaded = load_json_config(self._path)
        deps = loaded.get("dependencies") or {}
        feats = loaded.get("features") or {}
        self._raw = {"dependencies": deps, "features": feats}
        self._dep_index = {k.lower(): k for k in deps}
        self._feat_index = {k.lower(): k for k in feats}
        self._mtime = mtime

    def dependency_state(self, key: str) -> FlagState:
        self._reload_if_changed()
        canonical = self._dep_index.get(key.lower(), key)
        entry = self._raw["dependencies"].get(canonical)
        overrides = _overrides_var.get() or {}
        dep_override_key = f"{DEP_REF_PREFIX}{canonical.lower()}"
        if dep_override_key in overrides:
            return FlagState(
                key=canonical, kind="dependency", enabled=overrides[dep_override_key], source="Override",
                description=str((entry or {}).get("description", "")),
                owner=str((entry or {}).get("owner", "")),
            )
        if entry is None:
            return FlagState(key=canonical, kind="dependency", enabled=True, source="Default")

        env = self._env()
        val, source = bool(entry.get("enabled", True)), "File"
        env_val = _parse_bool(env.get(_env_name(DEP_ENV_PREFIX, canonical)))
        if env_val is None and entry.get("legacyEnv"):
            env_val = _parse_bool(env.get(str(entry["legacyEnv"])))
        if env_val is not None:
            val, source = env_val, "EnvironmentVariable"

        return FlagState(
            key=canonical, kind="dependency", enabled=val, source=source,
            description=str(entry.get("description", "")),
            owner=str(entry.get("owner", "")),
        )

    def feature_state(self, key: str) -> FlagState:
        self._reload_if_changed()
        canonical = self._feat_index.get(key.lower(), key)
        entry = self._raw["features"].get(canonical)
        overrides = _overrides_var.get() or {}
        if canonical.lower() in overrides:
            return FlagState(
                key=canonical, kind="feature", enabled=overrides[canonical.lower()], source="Override",
                effect=str((entry or {}).get("effect", "enables")),
                description=str((entry or {}).get("description", "")),
                owner=str((entry or {}).get("owner", "")),
                ticket=str((entry or {}).get("ticket", "")),
                expires_at=(entry or {}).get("expiresAt"),
                expired=_is_expired((entry or {}).get("expiresAt"), self._today()),
                pinned=bool((entry or {}).get("pinned", False)),
                requires=tuple((entry or {}).get("requires") or ()),
                tags=tuple((entry or {}).get("tags") or ()),
            )
        if entry is None:
            return FlagState(key=canonical, kind="feature", enabled=False, source="Default")

        env = self._env()
        stand = env.get(STAND_ENV, "").strip().lower()
        envs_map = {str(k).lower(): bool(v) for k, v in (entry.get("environments") or {}).items()}
        file_val = envs_map[stand] if stand and stand in envs_map else bool(entry.get("enabled", False))
        pinned = bool(entry.get("pinned", False))

        if pinned:
            val, source = file_val, "Pinned"
        else:
            val, source = file_val, "File"
            env_val = _parse_bool(env.get(_env_name(FEATURE_ENV_PREFIX, canonical)))
            if env_val is None and entry.get("legacyEnv"):
                env_val = _parse_bool(env.get(str(entry["legacyEnv"])))
            if env_val is not None:
                val, source = env_val, "EnvironmentVariable"

        requires = tuple(str(r) for r in (entry.get("requires") or ()))
        blocked_by: list[str] = []
        if val:
            for req in requires:
                if req.startswith(DEP_REF_PREFIX):
                    dep_name = req[len(DEP_REF_PREFIX):]
                    if not self.dependency_state(dep_name).enabled:
                        blocked_by.append(req)
        if blocked_by:
            val, source = False, "DependencyOff"

        expires_at = entry.get("expiresAt")
        return FlagState(
            key=canonical, kind="feature", enabled=val, source=source,
            effect=str(entry.get("effect", "enables")),
            description=str(entry.get("description", "")),
            owner=str(entry.get("owner", "")),
            ticket=str(entry.get("ticket", "")),
            expires_at=expires_at,
            expired=_is_expired(expires_at, self._today()),
            pinned=pinned,
            requires=requires,
            tags=tuple(str(t) for t in (entry.get("tags") or ())),
            blocked_by=tuple(blocked_by),
        )

    def is_enabled(self, key: str) -> bool:
        return self.feature_state(key).enabled

    def is_dependency_enabled(self, key: str) -> bool:
        return self.dependency_state(key).enabled

    def all_dependencies(self) -> list[FlagState]:
        self._reload_if_changed()
        return [self.dependency_state(k) for k in self._raw["dependencies"]]

    def all_features(self) -> list[FlagState]:
        self._reload_if_changed()
        return [self.feature_state(k) for k in self._raw["features"]]

    def expired_features(self) -> list[FlagState]:
        return [s for s in self.all_features() if s.expired]

    def running_without_line(self) -> str | None:
        """Одна строка лога на старте, если какие-то зависимости выключены (как в DNSK)."""
        off = [f"{d.key}=false" for d in self.all_dependencies() if not d.enabled]
        return f"[WRN] Running without: {', '.join(off)}" if off else None

    def snapshot(self) -> dict[str, Any]:
        deps = self.all_dependencies()
        feats = self.all_features()
        return {
            "dependencies": [d.to_dict() for d in deps],
            "features": [f.to_dict() for f in feats],
            "expired": [f.key for f in feats if f.expired],
            "runningWithout": [d.key for d in deps if not d.enabled],
        }


_default_catalog = FeatureCatalog()


def default_catalog() -> FeatureCatalog:
    return _default_catalog


def is_enabled(key: str) -> bool:
    return _default_catalog.is_enabled(key)


def is_dependency_enabled(key: str) -> bool:
    return _default_catalog.is_dependency_enabled(key)


def disabled_reason(key: str, catalog: FeatureCatalog | None = None) -> str | None:
    """Возвращает однострочную причину отказа, если фича выключена, иначе None."""
    state = (catalog or _default_catalog).feature_state(key)
    if state.enabled:
        return None
    if state.blocked_by:
        return f"фича {state.key} выключена ({state.source}: {', '.join(state.blocked_by)})"
    return f"фича {state.key} выключена ({state.source})"


def disabled_components(catalog: FeatureCatalog | None = None) -> dict[str, str]:
    """Словарь `{имя: 'disabled'}` для выключенных зависимостей и каскадно отключённых модулей (для /health, #64).

    Радар (`SAM-198`) и `workflows` сюда не добавляются: выключенный радар невидим по контракту `test_radar_switch`.
    """
    cat = catalog or _default_catalog
    out: dict[str, str] = {}
    for dep in cat.all_dependencies():
        if not dep.enabled:
            out[dep.key] = "disabled"
    for feat_key in (FeatureKeys.SANDBOX, FeatureKeys.APPS):
        st = cat.feature_state(feat_key)
        if not st.enabled:
            out[feat_key] = "disabled"
    return out


def _cli_main(argv: list[str] | None = None) -> int:
    """Проверка флага для скриптов старта: `python -m gateway.features check dep|feature <key>` (exit 0/1)."""
    import sys
    from dotenv import load_dotenv
    repo = Path(__file__).resolve().parent.parent

    load_dotenv(repo / ".env")
    args = sys.argv[1:] if argv is None else argv
    if len(args) == 3 and args[0] == "check":
        kind, key = args[1].lower(), args[2]
        cat = FeatureCatalog()
        if kind in ("dep", "dependency"):
            return 0 if cat.is_dependency_enabled(key) else 1
        if kind in ("feat", "feature"):
            return 0 if cat.is_enabled(key) else 1
    return 2


if __name__ == "__main__":
    import sys
    sys.exit(_cli_main())
