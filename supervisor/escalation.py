"""Политика ретраев, эскалации в `helpless` и записи событий внешнего Супервизора."""
from __future__ import annotations

import json
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from common.env import env_float

EVENTS_FILE = "supervisor-events.jsonl"
EVENTS_ROTATE_BYTES = 5 * 1024 * 1024


class Action(str, Enum):
    """Решение Супервизора на очередном тике проверки сервиса."""

    NOOP = "noop"
    RETRY = "retry"
    MARK_HELPLESS = "mark_helpless"
    PING_CORTEX = "ping_cortex"


@dataclass(frozen=True)
class EscalationPolicy:
    """Пороги детерминированных ретраев, автоснятия `helpless` и пингов Cortex."""

    max_retries: int = 3
    backoff_base_s: float = 10.0
    backoff_max_s: float = 120.0
    green_streak_to_clear: int = 2
    first_retry_delay_s: float = 0.0
    ping_interval_s: float = env_float("SAM_SUPERVISOR_PING_INTERVAL_S", 300.0)


@dataclass
class ServiceFailureState:
    """Оперативное состояние сбоев конкретного сервиса в памяти Супервизора."""

    fail_count: int = 0
    last_retry_ts: float = 0.0
    escalated: bool = False
    last_error: str = ""
    retry_attempts: int | None = None
    down_since_ts: float = 0.0


def backoff_s(fail_count: int, policy: EscalationPolicy) -> float:
    """Экспоненциальная задержка перед очередным ретраем (fail_count >= 1)."""
    if fail_count <= 0:
        return 0.0
    delay = policy.backoff_base_s * (2 ** (fail_count - 1))
    return float(min(delay, policy.backoff_max_s))


def decide_action(state: ServiceFailureState, policy: EscalationPolicy, *, now: float) -> Action:
    """Решить, что делать со сбойным сервисом: ждать, ретраить или поднять руки."""
    if state.escalated:
        return Action.NOOP

    # Простой режим совместимости (без явного retry_attempts)
    if state.retry_attempts is None:
        if state.fail_count <= 0:
            return Action.NOOP
        if state.fail_count <= policy.max_retries:
            required_gap = backoff_s(state.fail_count, policy)
            if state.last_retry_ts <= 0.0 or (now - state.last_retry_ts) >= required_gap:
                return Action.RETRY
            return Action.NOOP
        return Action.MARK_HELPLESS

    # Точный режим по реальным попыткам рестарта
    attempts = int(state.retry_attempts)
    if state.fail_count <= 0 and attempts == 0:
        return Action.NOOP
    if attempts <= 0:
        if policy.max_retries <= 0:
            return Action.MARK_HELPLESS
        if state.down_since_ts > 0.0 and (now - state.down_since_ts) < policy.first_retry_delay_s:
            return Action.NOOP
        return Action.RETRY
    if attempts < policy.max_retries:
        required_gap = backoff_s(attempts, policy)
        if state.last_retry_ts <= 0.0 or (now - state.last_retry_ts) >= required_gap:
            return Action.RETRY
        return Action.NOOP
    required_gap = backoff_s(attempts, policy)
    if state.last_retry_ts <= 0.0 or (now - state.last_retry_ts) >= required_gap:
        return Action.MARK_HELPLESS
    return Action.NOOP


def emit_bus_event(bus_dir: Path, event: dict[str, Any], *, rotate_bytes: int = EVENTS_ROTATE_BYTES) -> Path:
    """Дописать JSON-событие в шину Супервизора с ротацией в `.1` при переполнении."""
    bus_path = Path(bus_dir)
    bus_path.mkdir(parents=True, exist_ok=True)
    target = bus_path / EVENTS_FILE
    if target.is_file():
        try:
            if target.stat().st_size >= rotate_bytes:
                rotated = bus_path / f"{EVENTS_FILE}.1"
                rotated.unlink(missing_ok=True)
                target.replace(rotated)
        except OSError:
            pass
    line = json.dumps(event, ensure_ascii=False) + "\n"
    with target.open("a", encoding="utf-8") as fh:
        fh.write(line)
    return target


def read_recent_events(bus_dir: Path, limit: int = 20) -> list[dict[str, Any]]:
    """Прочитать последние `limit` событий из `supervisor-events.jsonl`."""
    target = Path(bus_dir) / EVENTS_FILE
    if not target.is_file() or limit <= 0:
        return []
    try:
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    events: list[dict[str, Any]] = []
    for raw in lines[-limit:]:
        raw = raw.strip()
        if not raw:
            continue
        try:
            parsed = json.loads(raw)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            events.append(parsed)
    return events
