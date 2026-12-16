"""Передача владения по каждому сервису между надзором и Cortex (ADR-030).

Протокол без гонок (single-owner per component, `BUS_DIR/control-ownership.json`):
- Штатно каждым компонентом владеет надзор (`supervisor`).
- Исчерпав `N` рестартов по компоненту `X`, надзор переводит `X` в беспомощный режим (`helpless`)
  и передаёт эскалацию в `cortex`. Все дальнейшие команды надзора по `X` идут в блэкхол.
- Надзор НЕ выходит из `helpless` сам — обратно его явно взводит только `cortex` (`release_to_supervisor`).
- Если надзор «буянит» или умер, `cortex` принудительно ставит `cortex_override` на компонент
  или на весь стенд (`override_all=True`), отправляя команды надзора в блэкхол.
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Iterable

from common import bus_health
from common.bus_health import BUS_DIR

OWNERSHIP_FILE = "control-ownership.json"
MODE_HELPLESS = "helpless"
MODE_CORTEX_OVERRIDE = "cortex_override"


def read_ownership(bus_dir: Path = BUS_DIR) -> dict[str, Any]:
    """Прочитать карту владения `BUS_DIR/control-ownership.json`."""
    doc = bus_health.read(bus_dir / OWNERSHIP_FILE)
    if not isinstance(doc, dict):
        return {"override_all": False, "components": {}}
    comps = doc.get("components")
    return {
        "override_all": bool(doc.get("override_all", False)),
        "override_reason": str(doc.get("override_reason") or ""),
        "updated_at": doc.get("updated_at"),
        "components": dict(comps) if isinstance(comps, dict) else {},
    }


def _write_ownership(doc: dict[str, Any], bus_dir: Path = BUS_DIR) -> bool:
    try:
        bus_dir.mkdir(parents=True, exist_ok=True)
        bus_health.write(bus_dir / OWNERSHIP_FILE, doc)
        return True
    except OSError:
        return False


def hand_off_to_cortex(
    component: str,
    reason: str,
    *,
    bus_dir: Path = BUS_DIR,
    now: float | None = None,
) -> bool:
    """Надзор исчерпал попытки по `component` -> переводит его в `helpless` (блэкхол для надзора)."""
    ts = time.time() if now is None else now
    doc = read_ownership(bus_dir)
    doc["components"][component] = {"mode": MODE_HELPLESS, "reason": reason, "at": ts}
    doc["updated_at"] = ts
    return _write_ownership(doc, bus_dir)


def claim_by_cortex(
    components: Iterable[str] = (),
    reason: str = "",
    *,
    override_all: bool = False,
    bus_dir: Path = BUS_DIR,
    now: float | None = None,
) -> bool:
    """Cortex принудительно забирает владение компонентами (или всем стендом, если надзор буянит)."""
    ts = time.time() if now is None else now
    doc = read_ownership(bus_dir)
    if override_all:
        doc["override_all"] = True
        doc["override_reason"] = reason
    for comp in components:
        if comp:
            doc["components"][comp] = {"mode": MODE_CORTEX_OVERRIDE, "reason": reason, "at": ts}
    doc["updated_at"] = ts
    return _write_ownership(doc, bus_dir)


def release_to_supervisor(
    components: Iterable[str] = (),
    *,
    release_all: bool = False,
    bus_dir: Path = BUS_DIR,
    now: float | None = None,
) -> bool:
    """Cortex явно взводит надзор обратно после подтверждённого восстановления."""
    ts = time.time() if now is None else now
    doc = read_ownership(bus_dir)
    if release_all:
        doc["override_all"] = False
        doc["override_reason"] = ""
        doc["components"] = {}
    else:
        for comp in components:
            doc["components"].pop(comp, None)
    doc["updated_at"] = ts
    return _write_ownership(doc, bus_dir)


def is_blackholed_for_supervisor(component: str, *, bus_dir: Path = BUS_DIR) -> bool:
    """True, если команды надзора по `component` обязаны уходить в блэкхол (компонент у Cortex)."""
    doc = read_ownership(bus_dir)
    if doc.get("override_all"):
        return True
    entry = doc.get("components", {}).get(component)
    if not isinstance(entry, dict):
        return False
    return entry.get("mode") in (MODE_HELPLESS, MODE_CORTEX_OVERRIDE)
