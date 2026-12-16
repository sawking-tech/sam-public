"""Трёхуровневая лестница самовосстановления (ADR-030, #34).

- Уровень 1 (`RESTART`): детерминированный перезапуск службы надзором (до `max_restarts` попыток).
- Уровень 2 (`ESCALATE_CORTEX`): после исчерпания попыток надзор эскалирует инцидент в `cortex`
  через единую существующую шину (`common.bus_health.BUS_DIR / supervisor-events.jsonl`).
- Уровень 3 (`BREAK_GLASS`): при отказе самой шины, потере надзора + шлюза или критической
  аномалии безопасности выдаётся одноразовый `BreakGlassLease` ровно на одну задачу восстановления;
  как только штатный канал связи с человеком возвращается, права автоматически снимаются.

Чистая логика отделена от файлового I/O, проверяется без процессов и сети.
"""
from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any

from common.bus_health import BUS_DIR

EVENTS_FILE = "supervisor-events.jsonl"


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
    active: bool = True
    revoked_at: float | None = None
    audit_required: bool = True

    def revoke(self, now: float) -> None:
        if self.active:
            self.active = False
            self.revoked_at = now


@dataclass
class RecoveryState:
    failures: dict[str, int] = field(default_factory=dict)
    last_attempt: dict[str, float] = field(default_factory=dict)
    escalated: set[str] = field(default_factory=set)
    lease: BreakGlassLease | None = None


def backoff_s(attempts: int, policy: EscalationPolicy) -> float:
    if attempts <= 0:
        return 0.0
    return min(policy.base_backoff_s * (2 ** (attempts - 1)), policy.max_backoff_s)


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
    - Отказ единой шины или критическая аномалия при мёртвом канале -> немедленный `BREAK_GLASS`.
    - Падение службы -> `RESTART` (до `max_restarts` с backoff) -> `ESCALATE_CORTEX`.
    """
    if channel_to_human_alive and bus_healthy and critical_anomaly is None:
        if state.lease is not None and state.lease.active:
            state.lease.revoke(now)

    if not bus_healthy or (critical_anomaly is not None and not channel_to_human_alive):
        reason = "отказ единой шины стенда" if not bus_healthy else f"критическая аномалия: {critical_anomaly}"
        if state.lease is None or not state.lease.active:
            state.lease = BreakGlassLease(mission_id=uuid.uuid4().hex[:12], reason=reason, granted_at=now)
        return Action.BREAK_GLASS

    if is_up:
        state.failures.pop(component, None)
        state.last_attempt.pop(component, None)
        state.escalated.discard(component)
        return Action.NONE

    attempts = state.failures.get(component, 0)
    if attempts >= policy.max_restarts:
        if not channel_to_human_alive:
            if state.lease is None or not state.lease.active:
                state.lease = BreakGlassLease(
                    mission_id=uuid.uuid4().hex[:12],
                    reason=f"{component} не поднялся после {attempts} попыток, канал связи потерян",
                    granted_at=now,
                )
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
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(event, ensure_ascii=False) + "\n")
        return True
    except OSError:
        return False
