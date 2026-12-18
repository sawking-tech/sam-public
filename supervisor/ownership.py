"""По-сервисное владение (helpless) для внешнего Супервизора с автоснятием.

Когда детерминированный Супервизор исчерпал попытки поднять конкретный сервис, он
переводит этот сервис в состояние `helpless` (перестаёт его трогать и рестартить)
и кидает событие в шину для фоновой починки силами Cortex. Как только healthcheck
этого сервиса возвращается зелёным `GREEN_STREAK_AUTO_CLEAR` раз подряд,
Супервизор снимает `helpless` автоматически.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any, Mapping

OWNERSHIP_FILE = "supervisor-ownership.json"
MODE_HELPLESS = "helpless"
GREEN_STREAK_AUTO_CLEAR = 2


def _ownership_path(bus_dir: Path) -> Path:
    return Path(bus_dir) / OWNERSHIP_FILE


def _write_ownership(bus_dir: Path, doc: dict[str, dict[str, Any]]) -> Path:
    path = _ownership_path(bus_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    return path


def read_ownership(bus_dir: Path) -> dict[str, dict[str, Any]]:
    """Прочитать карту сервисов в состоянии `helpless` (`{component: {...}}`)."""
    path = _ownership_path(bus_dir)
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for comp, entry in raw.items():
        if isinstance(comp, str) and isinstance(entry, dict) and entry.get("mode") == MODE_HELPLESS:
            out[comp] = dict(entry)
    return out


def is_helpless(bus_dir: Path, component: str) -> bool:
    """True, если Супервизор поднял руки по данному сервису и больше его не рестартит."""
    if not component:
        return False
    return component in read_ownership(bus_dir)


def mark_helpless(
    bus_dir: Path,
    component: str,
    *,
    reason: str,
    fail_count: int = 0,
    log_tail: str = "",
    now: float | None = None,
) -> dict[str, Any]:
    """Зафиксировать сервис в `helpless` атомарной записью и вернуть его запись."""
    ts = float(now if now is not None else time.time())
    doc = read_ownership(bus_dir)
    entry: dict[str, Any] = {
        "mode": MODE_HELPLESS,
        "reason": (reason or "").strip() or f"{component} не поднялся после серии рестартов",
        "fail_count": int(fail_count),
        "log_tail": log_tail or "",
        "marked_ts": ts,
        "last_ping_ts": ts,
        "ping_count": 1,
        "green_streak": 0,
    }
    doc[component] = entry
    _write_ownership(bus_dir, doc)
    return entry


def record_health(
    bus_dir: Path,
    component: str,
    *,
    healthy: bool,
    green_streak_to_clear: int = GREEN_STREAK_AUTO_CLEAR,
    now: float | None = None,
) -> dict[str, Any] | None:
    """Обновить счётчик зелёных проверок для сервиса в `helpless`.

    Если сервис не в `helpless`, возвращает `None`.
    Если `healthy=False`, сбрасывает `green_streak` в 0.
    Если `healthy=True` и серия достигла порога, удаляет запись и возвращает итог автоснятия.
    """
    doc = read_ownership(bus_dir)
    if component not in doc:
        return None
    ts = float(now if now is not None else time.time())
    entry = dict(doc[component])
    if not healthy:
        if entry.get("green_streak", 0) != 0:
            entry["green_streak"] = 0
            doc[component] = entry
            _write_ownership(bus_dir, doc)
        return {"cleared": False, "component": component, "green_streak": 0, "ts": ts}

    streak = int(entry.get("green_streak", 0)) + 1
    threshold = max(1, int(green_streak_to_clear))
    if streak >= threshold:
        doc.pop(component, None)
        _write_ownership(bus_dir, doc)
        return {"cleared": True, "component": component, "green_streak": streak, "ts": ts}

    entry["green_streak"] = streak
    doc[component] = entry
    _write_ownership(bus_dir, doc)
    return {"cleared": False, "component": component, "green_streak": streak, "ts": ts}


def ping_due(entry: Mapping[str, Any], *, ping_interval_s: float, now: float) -> bool:
    """True, если пора повторно пинговать Cortex по застрявшему в `helpless` сервису."""
    if ping_interval_s <= 0:
        return False
    last_ts = float(entry.get("last_ping_ts") or entry.get("marked_ts") or 0.0)
    return (now - last_ts) >= ping_interval_s


def record_helpless_ping(
    bus_dir: Path,
    component: str,
    *,
    log_tail: str = "",
    now: float | None = None,
) -> dict[str, Any] | None:
    """Обновить счётчик пингов Cortex по сервису в `helpless` и вернуть обновлённую запись."""
    doc = read_ownership(bus_dir)
    if component not in doc:
        return None
    ts = float(now if now is not None else time.time())
    entry = dict(doc[component])
    entry["ping_count"] = int(entry.get("ping_count") or 1) + 1
    entry["last_ping_ts"] = ts
    if log_tail:
        entry["log_tail"] = log_tail
    doc[component] = entry
    _write_ownership(bus_dir, doc)
    return entry


def clear_helpless(bus_dir: Path, component: str) -> bool:
    """Явно убрать `helpless` по сервису (для тестов и утилит)."""
    doc = read_ownership(bus_dir)
    if component not in doc:
        return False
    doc.pop(component, None)
    _write_ownership(bus_dir, doc)
    return True
