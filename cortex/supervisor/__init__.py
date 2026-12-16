"""Автономный надзор и проактивный контроль целостности Cortex (#27 P2, #34, ADR-030).

Ноль импортов из `gateway/` и органов (`voice/`, `radar/`, `mcp/`): работает только поверх `common/`.
"""
from .anomalies import (
    Anomaly,
    Severity,
    check_disk_space,
    check_security_perimeter,
    check_supervisor_health,
    is_security_tamper,
)
from .escalation import (
    Action,
    BreakGlassLease,
    EscalationPolicy,
    RecoveryState,
    clear_recovery_lease,
    decide_recovery,
    is_recovery_lease_active,
    write_recovery_lease,
)
from .fsm import Effect, FsmConfig, FsmContext, Signals, SupervisorState, Transition, transition
from .ownership import (
    MODE_CORTEX_OVERRIDE,
    MODE_HELPLESS,
    claim_by_cortex,
    hand_off_to_cortex,
    is_blackholed_for_supervisor,
    read_ownership,
    release_to_supervisor,
)
from .runner import (
    ProofOfLife,
    RecoveryMission,
    SupervisorRunner,
    TickResult,
    evaluate_proof_of_life,
    read_recovery_snapshot,
    verify_audit_chain,
)
from .topology import RECOVERY_ORDER, ModuleSpec, get_module_spec, is_critical_component, plan_recovery_order

__all__ = [
    "Action",
    "Anomaly",
    "BreakGlassLease",
    "Effect",
    "EscalationPolicy",
    "FsmConfig",
    "FsmContext",
    "MODE_CORTEX_OVERRIDE",
    "MODE_HELPLESS",
    "ModuleSpec",
    "ProofOfLife",
    "RECOVERY_ORDER",
    "RecoveryMission",
    "RecoveryState",
    "Severity",
    "Signals",
    "SupervisorRunner",
    "SupervisorState",
    "TickResult",
    "Transition",
    "check_disk_space",
    "check_security_perimeter",
    "check_supervisor_health",
    "claim_by_cortex",
    "clear_recovery_lease",
    "decide_recovery",
    "evaluate_proof_of_life",
    "get_module_spec",
    "hand_off_to_cortex",
    "is_blackholed_for_supervisor",
    "is_critical_component",
    "is_recovery_lease_active",
    "is_security_tamper",
    "plan_recovery_order",
    "read_ownership",
    "read_recovery_snapshot",
    "release_to_supervisor",
    "transition",
    "verify_audit_chain",
    "write_recovery_lease",
]
