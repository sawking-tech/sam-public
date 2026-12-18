"""Детерминированные проверки диска и защитного периметра для внешнего Супервизора.

Никаких вызовов LLM и импортов из `gateway/`, `cortex/` или органов:
только stdlib и `common.privilege_key`.
"""
from __future__ import annotations

import json
import shutil
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Iterable

from common import privilege_key

MIN_FREE_DISK_MB = 500

CRITICAL_SECURITY_PATHS = frozenset({
    "supervisor/ownership.py",
    "supervisor/escalation.py",
    "supervisor/anomalies.py",
    "supervisor/status.py",
    "supervisor/runner.py",
    "supervisor/keeper.py",
    "supervisor/__main__.py",
    "cortex/core/repo_tools.py",
    "cortex/core/tool_policy.py",
    "cortex/core/guard_patterns.py",
    "cortex/acp/agent.py",
    "gateway/tool_policy.json",
    "gateway/tool_policy.py",
    "gateway/guard.py",
    "gateway/command_auth.py",
    "common/access.py",
    "common/privilege_key.py",
    "common/secret_mask.py",
})


class Severity(str, Enum):
    """Уровень серьёзности аномалии периметра или ресурса."""

    WARN = "warn"
    CRITICAL = "critical"


@dataclass(frozen=True)
class Anomaly:
    """Обнаруженная аномалия диска или защитного периметра."""

    code: str
    severity: Severity
    detail: str


def check_disk_space(path: Path, min_free_mb: int = MIN_FREE_DISK_MB) -> Anomaly | None:
    """Проверить свободное место на диске (защита от ENOSPC при записи событий и логов)."""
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
    """Проверить защитный контур: политику инструментов, конфиг флагов, ключ, шину и git-правки."""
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
        except (OSError, ValueError) as exc:
            anomalies.append(Anomaly(
                code="tool_policy_corrupt",
                severity=Severity.CRITICAL,
                detail=f"gateway/tool_policy.json повреждён: {type(exc).__name__}",
            ))

    features_path = repo_root / "config" / "features.json"
    if features_path.is_file():
        try:
            json.loads(features_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            anomalies.append(Anomaly(
                code="features_config_corrupt",
                severity=Severity.WARN,
                detail=f"config/features.json повреждён: {type(exc).__name__}",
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
