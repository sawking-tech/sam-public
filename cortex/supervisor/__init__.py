"""Автономный надзор и проактивный контроль целостности Cortex (#27 P2, #34, ADR-030).

Ноль импортов из `gateway/` и органов (`voice/`, `radar/`, `mcp/`): работает только поверх `common/`.
"""
from .anomalies import Anomaly, Severity, check_security_perimeter, check_supervisor_health
from .escalation import Action, BreakGlassLease, EscalationPolicy, RecoveryState, decide_recovery

__all__ = [
    "Action",
    "Anomaly",
    "BreakGlassLease",
    "EscalationPolicy",
    "RecoveryState",
    "Severity",
    "check_security_perimeter",
    "check_supervisor_health",
    "decide_recovery",
]
