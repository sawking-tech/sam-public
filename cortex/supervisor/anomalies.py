"""Проактивные проверки целостности и взаимный надзор Cortex -> Supervisor (ADR-030, #34).

Cortex не ждёт пассивной эскалации: проверяет живость `stand_watch.health` и контрольные
инварианты контура безопасности (валидность `tool_policy.json` и `config/features.json`,
неожиданные изменения критических файлов защиты в git). При подозрении на саботаж или
отключение защит возвращает структурированный список `Anomaly`.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Callable, Iterable

from common import bus_health

SUPERVISOR_HEALTH_FILE = "stand_watch.health"
CRITICAL_SECURITY_PATHS = frozenset({
    "gateway/tool_policy.json",
    "common/access.py",
    "common/privilege_key.py",
    "cortex/core/tool_policy.py",
    "cortex/core/guard_patterns.py",
})


class Severity(str, Enum):
    WARN = "warn"
    CRITICAL = "critical"


@dataclass(frozen=True)
class Anomaly:
    code: str
    severity: Severity
    detail: str


def check_supervisor_health(
    doc: dict | None,
    now: float,
    stale_s: float = bus_health.STALE_S,
) -> Anomaly | None:
    """Взаимный надзор: Cortex проверяет, что `stand_watch.health` свеж и `status == ok`."""
    if doc is None:
        return Anomaly(
            code="supervisor_missing",
            severity=Severity.CRITICAL,
            detail="файл живости надзора stand_watch.health отсутствует",
        )
    st = bus_health.state(doc, now, stale_s=stale_s)
    if st == bus_health.DOWN:
        return Anomaly(
            code="supervisor_unhealthy",
            severity=Severity.CRITICAL,
            detail=f"надзор не отвечает или degraded (status={doc.get('status')!r})",
        )
    return None


def check_security_perimeter(
    repo_root: Path,
    *,
    dirty_paths: Iterable[str] = (),
    bus_writable: bool = True,
) -> list[Anomaly]:
    """Проактивная проверка защитного контура: политика инструментов, флаги, шина, неожиданные правки."""
    anomalies: list[Anomaly] = []

    if not bus_writable:
        anomalies.append(Anomaly(
            code="bus_unavailable",
            severity=Severity.CRITICAL,
            detail="единая шина стенда недоступна на запись",
        ))

    policy_path = repo_root / "gateway" / "tool_policy.json"
    if not policy_path.is_file():
        anomalies.append(Anomaly(
            code="tool_policy_missing",
            severity=Severity.CRITICAL,
            detail="файл политики инструментов gateway/tool_policy.json отсутствует",
        ))
    else:
        try:
            data = json.loads(policy_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or not data:
                anomalies.append(Anomaly(
                    code="tool_policy_empty",
                    severity=Severity.CRITICAL,
                    detail="gateway/tool_policy.json пуст или имеет неверную структуру",
                ))
        except (OSError, ValueError) as e:
            anomalies.append(Anomaly(
                code="tool_policy_corrupt",
                severity=Severity.CRITICAL,
                detail=f"gateway/tool_policy.json повреждён: {type(e).__name__}",
            ))

    features_path = repo_root / "config" / "features.json"
    if features_path.is_file():
        try:
            json.loads(features_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            anomalies.append(Anomaly(
                code="features_config_corrupt",
                severity=Severity.WARN,
                detail=f"config/features.json повреждён: {type(e).__name__}",
            ))

    touched_critical = sorted(
        p.replace("\\", "/") for p in dirty_paths if p.replace("\\", "/") in CRITICAL_SECURITY_PATHS
    )
    if touched_critical:
        anomalies.append(Anomaly(
            code="security_files_modified",
            severity=Severity.CRITICAL,
            detail=f"незакоммиченные изменения в файлах безопасности: {', '.join(touched_critical)}",
        ))

    return anomalies
