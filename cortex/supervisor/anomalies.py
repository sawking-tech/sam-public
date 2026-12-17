"""Проактивные проверки целостности и взаимный надзор Cortex -> Supervisor (ADR-030, #34).

Cortex не ждёт пассивной эскалации: проверяет живость `stand_watch.health`, свободное место на диске
и контрольные инварианты контура безопасности (валидность `tool_policy.json` и `config/features.json`,
целостность `privilege.key`, неожиданные изменения критических файлов защиты в git).
"""
from __future__ import annotations

import json
import shutil
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Iterable

from common import bus_health, privilege_key

SUPERVISOR_HEALTH_FILE = "stand_watch.health"
MIN_FREE_DISK_MB = 200

CRITICAL_SECURITY_PATHS = frozenset({
    "gateway/tool_policy.json",
    "gateway/tool_policy.py",
    "gateway/guard.py",
    "gateway/prompts/guard.py",
    "gateway/acp/client.py",
    "common/access.py",
    "common/privilege_key.py",
    "common/secret_mask.py",
    "cortex/core/repo_tools.py",
    "cortex/core/tool_policy.py",
    "cortex/core/guard_patterns.py",
    "cortex/core/readonly_command.py",
    "cortex/core/guard_scope.py",
    "cortex/acp/__main__.py",
    "cortex/acp/agent.py",
    "cortex/acp/config.py",
    "cortex/acp/rights.py",
    "cortex/acp/channels.py",
    "cortex/supervisor/fsm.py",
    "cortex/supervisor/runner.py",
    "cortex/supervisor/anomalies.py",
    "cortex/supervisor/escalation.py",
    "cortex/supervisor/recovery_agent.py",
    "cortex/SYSTEM_MAP.md",
    "scripts/stand_watch.py",
})

# Коды аномалий, указывающие на вероятный саботаж/подмену защиты:
# при них `BreakGlassLease` НЕ выдаётся — FSM сразу уходит в `HALTED` с алертом человеку.
SECURITY_TAMPER_CODES = frozenset({
    "security_files_modified",
    "tool_policy_missing",
    "tool_policy_empty",
    "tool_policy_corrupt",
    "privilege_key_empty",
})


class Severity(str, Enum):
    WARN = "warn"
    CRITICAL = "critical"


@dataclass(frozen=True)
class Anomaly:
    code: str
    severity: Severity
    detail: str


def is_security_tamper(anomalies: Iterable[Anomaly]) -> bool:
    """True, если среди аномалий есть признаки саботажа или повреждения файлов безопасности."""
    return any(a.code in SECURITY_TAMPER_CODES for a in anomalies)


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


def check_disk_space(path: Path, min_free_mb: int = MIN_FREE_DISK_MB) -> Anomaly | None:
    """Проверить свободное место на диске (защита от ENOSPC при записи аудита и логов)."""
    target = path if path.exists() else path.parent
    try:
        usage = shutil.disk_usage(target)
    except OSError:
        return None
    free_mb = usage.free // (1024 * 1024)
    if free_mb < min_free_mb:
        return Anomaly(
            code="disk_low",
            severity=Severity.CRITICAL,
            detail=f"мало места на диске ({free_mb} МБ < {min_free_mb} МБ)",
        )
    return None


def check_security_perimeter(
    repo_root: Path,
    *,
    dirty_paths: Iterable[str] = (),
    bus_writable: bool = True,
    privilege_key_file: Path | None = None,
) -> list[Anomaly]:
    """Проактивная проверка защитного контура: политика инструментов, флаги, ключ, шина, git-правки."""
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

    key_file = privilege_key_file if privilege_key_file is not None else privilege_key.key_file()
    if key_file.is_file():
        try:
            if not key_file.read_text(encoding="utf-8").strip():
                anomalies.append(Anomaly(
                    code="privilege_key_empty",
                    severity=Severity.CRITICAL,
                    detail="файл ключа привилегий privilege.key пуст",
                ))
        except OSError:
            pass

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
