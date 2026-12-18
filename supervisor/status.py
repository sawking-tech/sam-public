"""Снимок состояния внешнего Супервизора для API стенда (`GET /sam/stand/recovery`) и UI."""
from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path
from typing import Any

from supervisor.anomalies import check_disk_space, check_security_perimeter
from supervisor.escalation import read_recent_events
from supervisor.logger import SUPERVISOR_LOG_NAME
from supervisor.ownership import read_ownership
from supervisor.plugins import resolve_watch_plan
from supervisor.state_store import load_state
from supervisor.topology import RECOVERY_ORDER

DEFAULT_REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_BUS_DIR = Path(os.getenv("SAM_VOICE_BUS_DIR") or (DEFAULT_REPO_ROOT / "data" / "voice" / "bus"))
_GIT_STATUS_TIMEOUT_S = 5.0


def read_git_dirty_paths(repo_root: Path = DEFAULT_REPO_ROOT) -> list[str]:
    """Вернуть список изменённых и неотслеживаемых путей в git (read-only)."""
    try:
        proc = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=_GIT_STATUS_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0:
        return []
    paths: list[str] = []
    for line in proc.stdout.splitlines():
        if len(line) < 4:
            continue
        raw_path = line[3:].strip()
        if " -> " in raw_path:
            raw_path = raw_path.split(" -> ", 1)[1].strip()
        raw_path = raw_path.strip('"').replace("\\", "/")
        if raw_path:
            paths.append(raw_path)
    return paths


def read_supervisor_snapshot(
    *,
    bus_dir: Path | None = None,
    repo_root: Path | None = None,
    audit_tail: int = 20,
    dirty_paths: list[str] | None = None,
) -> dict[str, Any]:
    """Собрать снимок состояния Супервизора: `green` / `degraded`, `helpless`, события и аномалии."""
    root = Path(repo_root) if repo_root is not None else DEFAULT_REPO_ROOT
    bus = Path(bus_dir) if bus_dir is not None else DEFAULT_BUS_DIR

    ownership = read_ownership(bus)
    events = read_recent_events(bus, limit=max(1, int(audit_tail)))
    persisted = load_state(bus)
    watch_plan = resolve_watch_plan(root)

    git_dirty = dirty_paths if dirty_paths is not None else read_git_dirty_paths(root)
    bus_writable = True
    try:
        bus.mkdir(parents=True, exist_ok=True)
    except OSError:
        bus_writable = False

    anomalies = check_security_perimeter(root, dirty_paths=git_dirty, bus_writable=bus_writable)
    disk_anomaly = check_disk_space(bus if bus.exists() else root)
    if disk_anomaly is not None:
        anomalies.append(disk_anomaly)

    has_severe = any(a.severity.value in ("critical", "high") for a in anomalies)
    state = "degraded" if (ownership or has_severe) else "green"

    return {
        "schema_version": 2,
        "state": state,
        "helpless": ownership,
        "ownership": ownership,
        "events": events,
        "anomalies": [
            {"code": a.code, "severity": a.severity.value, "detail": a.detail}
            for a in anomalies
        ],
        "services": {name: rec.to_dict() for name, rec in persisted.services.items()},
        "watch_plan": {
            "active": [pl.name for pl in watch_plan.active],
            "disabled": dict(watch_plan.disabled),
            "docker_needed": watch_plan.docker_needed,
            "plugin_errors": list(watch_plan.errors),
        },
        "log_file": SUPERVISOR_LOG_NAME,
        "supervisor_pid": persisted.supervisor_pid,
        "state_updated_ts": persisted.updated_ts,
        "recovery_order": [
            {
                "name": spec.name,
                "priority": spec.priority,
                "tier": spec.tier,
                "role": spec.role,
                "depends_on": list(spec.depends_on),
                "critical": spec.critical,
                "optional": spec.optional,
            }
            for spec in RECOVERY_ORDER
        ],
        "updated_ts": time.time(),
    }
