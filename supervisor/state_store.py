"""Персистентное хранилище оперативного состояния Супервизора (`supervisor-state.json`).

Сохраняет по каждому наблюдаемому плагину статус, время последней проверки/подъёма,
число попыток рестарта и время последней попытки. При рестарте самого Супервизора
счётчики и таймеры backoff продолжаются с сохранённой точки, а не с нуля.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

STATE_FILE = "supervisor-state.json"


@dataclass
class ServiceRecord:
    """Персистентная карточка наблюдаемого модуля, контейнера или плагина."""

    name: str
    kind: str = "process"
    source: str = "builtin"
    probe_kind: str = ""
    status: str = "unknown"
    detail: str = ""
    pulse_age_s: float | None = None
    last_check_ts: float = 0.0
    last_up_ts: float | None = None
    down_since_ts: float | None = None
    consecutive_failures: int = 0
    retry_attempts: int = 0
    last_retry_ts: float = 0.0
    last_retry_exit: int | None = None
    last_retry_note: str = ""
    total_restarts: int = 0
    total_incidents: int = 0
    green_streak: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind,
            "source": self.source,
            "probe_kind": self.probe_kind,
            "status": self.status,
            "detail": self.detail,
            "pulse_age_s": self.pulse_age_s,
            "last_check_ts": self.last_check_ts,
            "last_up_ts": self.last_up_ts,
            "down_since_ts": self.down_since_ts,
            "consecutive_failures": self.consecutive_failures,
            "retry_attempts": self.retry_attempts,
            "last_retry_ts": self.last_retry_ts,
            "last_retry_exit": self.last_retry_exit,
            "last_retry_note": self.last_retry_note,
            "total_restarts": self.total_restarts,
            "total_incidents": self.total_incidents,
            "green_streak": self.green_streak,
        }

    @classmethod
    def from_dict(cls, name: str, data: dict[str, Any]) -> ServiceRecord:
        def _opt_float(val: Any) -> float | None:
            if val is None:
                return None
            try:
                return float(val)
            except (TypeError, ValueError):
                return None

        def _opt_int(val: Any) -> int | None:
            if val is None:
                return None
            try:
                return int(val)
            except (TypeError, ValueError):
                return None

        def _num(val: Any, default: int = 0) -> int:
            try:
                return int(val)
            except (TypeError, ValueError):
                return default

        def _flt(val: Any, default: float = 0.0) -> float:
            try:
                return float(val)
            except (TypeError, ValueError):
                return default

        return cls(
            name=str(data.get("name") or name),
            kind=str(data.get("kind") or "process"),
            source=str(data.get("source") or "builtin"),
            probe_kind=str(data.get("probe_kind") or ""),
            status=str(data.get("status") or "unknown"),
            detail=str(data.get("detail") or ""),
            pulse_age_s=_opt_float(data.get("pulse_age_s")),
            last_check_ts=_flt(data.get("last_check_ts"), 0.0),
            last_up_ts=_opt_float(data.get("last_up_ts")),
            down_since_ts=_opt_float(data.get("down_since_ts")),
            consecutive_failures=_num(data.get("consecutive_failures"), 0),
            retry_attempts=_num(data.get("retry_attempts"), 0),
            last_retry_ts=_flt(data.get("last_retry_ts"), 0.0),
            last_retry_exit=_opt_int(data.get("last_retry_exit")),
            last_retry_note=str(data.get("last_retry_note") or ""),
            total_restarts=_num(data.get("total_restarts"), 0),
            total_incidents=_num(data.get("total_incidents"), 0),
            green_streak=_num(data.get("green_streak"), 0),
        )


@dataclass
class SupervisorState:
    """Полный снимок состояния Супервизора на диске."""

    schema_version: int = 2
    updated_ts: float = 0.0
    supervisor_pid: int = 0
    services: dict[str, ServiceRecord] = field(default_factory=dict)
    disabled: dict[str, str] = field(default_factory=dict)
    last_anomalies: list[str] = field(default_factory=list)


def state_path(bus_dir: Path) -> Path:
    return Path(bus_dir) / STATE_FILE


def load_state(bus_dir: Path) -> SupervisorState:
    """Загрузить сохранённое состояние Супервизора; при отсутствии или битом JSON - чистое состояние."""
    path = state_path(bus_dir)
    if not path.is_file():
        return SupervisorState()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return SupervisorState()
    if not isinstance(raw, dict):
        return SupervisorState()

    services: dict[str, ServiceRecord] = {}
    raw_services = raw.get("services")
    if isinstance(raw_services, dict):
        for name, item in raw_services.items():
            if isinstance(name, str) and isinstance(item, dict):
                services[name] = ServiceRecord.from_dict(name, item)

    raw_disabled = raw.get("disabled")
    disabled = {
        str(k): str(v) for k, v in raw_disabled.items()
    } if isinstance(raw_disabled, dict) else {}

    raw_anomalies = raw.get("last_anomalies")
    anomalies = [str(x) for x in raw_anomalies] if isinstance(raw_anomalies, list) else []

    try:
        updated_ts = float(raw.get("updated_ts") or 0.0)
    except (TypeError, ValueError):
        updated_ts = 0.0
    try:
        pid = int(raw.get("supervisor_pid") or 0)
    except (TypeError, ValueError):
        pid = 0

    return SupervisorState(
        schema_version=int(raw.get("schema_version") or 2),
        updated_ts=updated_ts,
        supervisor_pid=pid,
        services=services,
        disabled=disabled,
        last_anomalies=anomalies,
    )


def save_state(bus_dir: Path, state: SupervisorState) -> Path:
    """Атомарно сохранить состояние Супервизора на диск (`.tmp` + `os.replace`)."""
    path = state_path(bus_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "schema_version": state.schema_version,
        "updated_ts": state.updated_ts,
        "supervisor_pid": state.supervisor_pid,
        "services": {name: rec.to_dict() for name, rec in sorted(state.services.items())},
        "disabled": dict(sorted(state.disabled.items())),
        "last_anomalies": list(state.last_anomalies),
    }
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    return path
