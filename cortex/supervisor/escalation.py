"""Трёхуровневая лестница самовосстановления (ADR-030, #34).

- Уровень 1 (`RESTART`): детерминированный перезапуск службы надзором (до `max_restarts` попыток).
- Уровень 2 (`ESCALATE_CORTEX`): после исчерпания попыток надзор эскалирует инцидент в `cortex`
  через единую существующую шину (`common.bus_health.BUS_DIR / supervisor-events.jsonl`).
- Уровень 3 (`BREAK_GLASS`): при отказе самой шины или потере шлюза выдаётся одноразовый
  `BreakGlassLease` ровно на одну задачу восстановления; пока аренда активна (`recovery.lease.json`),
  надзор переходит в режим observe-only и не мешает `cortex`.

Чистая логика отделена от файлового I/O, проверяется без процессов и сети.
"""
from __future__ import annotations

import json
import os
import random
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any

from common import bus_health
from common.bus_health import BUS_DIR

EVENTS_FILE = "supervisor-events.jsonl"
LEASE_FILE = "recovery.lease.json"
EVENTS_ROTATE_BYTES = 5 * 1024 * 1024  # 5 МБ: защита от бесконечного роста JSONL


class Action(str, Enum):
    NONE = "none"
    RESTART = "restart"
    ESCALATE_CORTEX = "escalate_cortex"
    BREAK_GLASS = "break_glass"


@dataclass(frozen=True)
class EscalationPolicy:
    max_restarts: int = 3
    base_backoff_s: float = 30.0
    max_backoff_s: float = 240.0


@dataclass
class BreakGlassLease:
    """Одноразовые расширенные права ровно на одну задачу восстановления (ADR-030)."""

    mission_id: str
    reason: str
    granted_at: float
    incident_id: str = ""
    expires_at: float | None = None
    active: bool = True
    revoked_at: float | None = None
    audit_required: bool = True

    def is_expired(self, now: float) -> bool:
        return self.expires_at is not None and now >= self.expires_at

    def revoke(self, now: float) -> None:
        if self.active:
            self.active = False
            self.revoked_at = now

    def to_dict(self) -> dict[str, Any]:
        return {
            "mission_id": self.mission_id,
            "incident_id": self.incident_id,
            "reason": self.reason,
            "granted_at": self.granted_at,
            "expires_at": self.expires_at,
            "active": self.active,
            "revoked_at": self.revoked_at,
            "audit_required": self.audit_required,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BreakGlassLease:
        return cls(
            mission_id=str(data.get("mission_id") or ""),
            incident_id=str(data.get("incident_id") or ""),
            reason=str(data.get("reason") or ""),
            granted_at=float(data.get("granted_at") or 0.0),
            expires_at=float(data["expires_at"]) if data.get("expires_at") is not None else None,
            active=bool(data.get("active", False)),
            revoked_at=float(data["revoked_at"]) if data.get("revoked_at") is not None else None,
            audit_required=bool(data.get("audit_required", True)),
        )


@dataclass
class RecoveryState:
    failures: dict[str, int] = field(default_factory=dict)
    last_attempt: dict[str, float] = field(default_factory=dict)
    escalated: set[str] = field(default_factory=set)
    break_glass_emitted: set[str] = field(default_factory=set)
    incident_id: str | None = None
    lease: BreakGlassLease | None = None


def backoff_s(attempts: int, policy: EscalationPolicy, *, jitter_ratio: float = 0.0) -> float:
    if attempts <= 0:
        return 0.0
    base = min(policy.base_backoff_s * (2 ** (attempts - 1)), policy.max_backoff_s)
    if jitter_ratio > 0.0:
        delta = base * min(jitter_ratio, 0.5)
        return max(0.0, base + random.uniform(-delta, delta))
    return base


def decide_recovery(
    component: str,
    is_up: bool,
    now: float,
    state: RecoveryState,
    policy: EscalationPolicy = EscalationPolicy(),
    *,
    bus_healthy: bool = True,
    channel_to_human_alive: bool = True,
    critical_anomaly: str | None = None,
) -> Action:
    """Решает следующий шаг по компоненту и обновляет `RecoveryState`.

    - Если штатный канал связи с человеком восстановился — активный `BreakGlassLease` снимается.
    - Отказ единой шины или критическая аномалия при мёртвом канале -> `BREAK_GLASS` (дедуплицировано по инциденту).
    - Падение службы -> `RESTART` (до `max_restarts` с backoff) -> `ESCALATE_CORTEX`.
    """
    if channel_to_human_alive and bus_healthy and critical_anomaly is None:
        if state.lease is not None and state.lease.active:
            state.lease.revoke(now)
        state.break_glass_emitted.clear()

    if not bus_healthy or (critical_anomaly is not None and not channel_to_human_alive):
        reason = "отказ единой шины стенда" if not bus_healthy else f"критическая аномалия: {critical_anomaly}"
        if state.incident_id is None:
            state.incident_id = uuid.uuid4().hex[:12]
        if state.lease is None or not state.lease.active:
            state.lease = BreakGlassLease(
                mission_id=uuid.uuid4().hex[:12],
                incident_id=state.incident_id,
                reason=reason,
                granted_at=now,
            )
        dedup_key = f"global:{reason}"
        if dedup_key in state.break_glass_emitted:
            return Action.NONE
        state.break_glass_emitted.add(dedup_key)
        return Action.BREAK_GLASS

    if is_up:
        state.failures.pop(component, None)
        state.last_attempt.pop(component, None)
        state.escalated.discard(component)
        state.break_glass_emitted.discard(component)
        if not state.failures and not state.escalated and not state.break_glass_emitted:
            state.incident_id = None
        return Action.NONE

    attempts = state.failures.get(component, 0)
    if attempts >= policy.max_restarts:
        if state.incident_id is None:
            state.incident_id = uuid.uuid4().hex[:12]
        if not channel_to_human_alive:
            if state.lease is None or not state.lease.active:
                state.lease = BreakGlassLease(
                    mission_id=uuid.uuid4().hex[:12],
                    incident_id=state.incident_id,
                    reason=f"{component} не поднялся после {attempts} попыток, канал связи потерян",
                    granted_at=now,
                )
            if component in state.break_glass_emitted:
                return Action.NONE
            state.break_glass_emitted.add(component)
            return Action.BREAK_GLASS
        if component not in state.escalated:
            state.escalated.add(component)
            return Action.ESCALATE_CORTEX
        return Action.NONE

    last = state.last_attempt.get(component)
    if last is not None and now - last < backoff_s(attempts, policy):
        return Action.NONE

    state.failures[component] = attempts + 1
    state.last_attempt[component] = now
    return Action.RESTART


def emit_bus_event(event: dict[str, Any], bus_dir: Path = BUS_DIR) -> bool:
    """Дописать событие эскалации/аномалии в единую шину стенда (`BUS_DIR/supervisor-events.jsonl`)."""
    try:
        bus_dir.mkdir(parents=True, exist_ok=True)
        path = bus_dir / EVENTS_FILE
        if path.is_file() and path.stat().st_size > EVENTS_ROTATE_BYTES:
            rotated = path.with_suffix(".jsonl.1")
            try:
                os.replace(path, rotated)
            except OSError:
                pass
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(event, ensure_ascii=False) + "\n")
        return True
    except OSError:
        return False


def write_recovery_lease(lease: BreakGlassLease, bus_dir: Path = BUS_DIR, *, owner_pid: int | None = None) -> bool:
    """Записать активную аренду восстановления (`BUS_DIR/recovery.lease.json`) для координации с надзором."""
    try:
        bus_dir.mkdir(parents=True, exist_ok=True)
        doc = {**lease.to_dict(), "owner_pid": os.getpid() if owner_pid is None else owner_pid}
        bus_health.write(bus_dir / LEASE_FILE, doc)
        return True
    except OSError:
        return False


def clear_recovery_lease(bus_dir: Path = BUS_DIR) -> None:
    """Удалить файл активной аренды (`BUS_DIR/recovery.lease.json`) после отзыва прав."""
    try:
        (bus_dir / LEASE_FILE).unlink(missing_ok=True)
    except OSError:
        pass


def read_recovery_lease(bus_dir: Path = BUS_DIR) -> dict[str, Any] | None:
    """Прочитать `BUS_DIR/recovery.lease.json` (или `None`, если нет или повреждён)."""
    return bus_health.read(bus_dir / LEASE_FILE)


def is_recovery_lease_active(bus_dir: Path = BUS_DIR, now: float | None = None) -> bool:
    """True, пока `cortex` держит свежую активную аренду: надзор обязан отойти в observe-only."""
    doc = read_recovery_lease(bus_dir)
    if not isinstance(doc, dict) or not doc.get("active"):
        return False
    expires_at = doc.get("expires_at")
    if expires_at is not None:
        current = time.time() if now is None else now
        if current >= float(expires_at):
            return False
    return True
