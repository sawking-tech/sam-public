"""Исчерпывающий перебор конечного автомата (FSM) автономного самовосстановления Cortex (ADR-030)."""
from __future__ import annotations

import itertools

import pytest

from cortex.supervisor.fsm import (
    Effect,
    FsmConfig,
    FsmContext,
    Signals,
    SupervisorState,
    transition,
)

ALL_STATES = tuple(SupervisorState)
ALL_BOOL_COMBOS = list(itertools.product([False, True], repeat=8))


def _ctx_for_state(state: SupervisorState, *, missions: int = 1, sup_restarts: int = 0) -> FsmContext:
    if state == SupervisorState.RECOVERING:
        return FsmContext(state=state, missions_attempted=missions, next_retry_at=0.0)
    if state == SupervisorState.SUSPECT:
        return FsmContext(state=state, suspect_ticks=1, missions_attempted=0)
    if state == SupervisorState.DEGRADED_SUPERVISOR:
        return FsmContext(state=state, sup_restart_attempts=sup_restarts)
    if state == SupervisorState.HALTED:
        return FsmContext(state=state, missions_attempted=3)
    return FsmContext(state=state)


@pytest.mark.parametrize("state", ALL_STATES)
def test_fsm_exhaustive_invariants_across_all_256_signal_combinations(state: SupervisorState) -> None:
    """На каждой из 6 * 256 = 1536 комбинаций выполняются все инварианты безопасности и консистентности."""
    cfg = FsmConfig(suspect_threshold=2, recovery_confirm_ticks=3, max_missions=3, max_sup_restarts=3)
    ctx = _ctx_for_state(state)

    for (
        stopped,
        proof_green,
        sup_alive,
        escalated,
        tamper,
        lease_expired,
        mission_failed,
        reset_halt,
    ) in ALL_BOOL_COMBOS:
        sig = Signals(
            stopped=stopped,
            proof_green=proof_green,
            supervisor_alive=sup_alive,
            escalated=escalated,
            security_tamper=tamper,
            lease_expired=lease_expired,
            mission_failed=mission_failed,
            reset_halt=reset_halt,
            now=1000.0,
        )
        tr = transition(ctx, sig, cfg)

        # 1. Тотальность: всегда непустые эффекты и валидное состояние.
        assert isinstance(tr.next_ctx.state, SupervisorState)
        assert len(tr.effects) >= 1

        # 2. Плановая остановка (.sam_stop) имеет абсолютный приоритет.
        if stopped:
            assert tr.next_ctx.state == SupervisorState.STOPPED
            assert Effect.RUN_RECOVERY not in tr.effects
            assert Effect.RESTART_SUPERVISOR not in tr.effects
            if state == SupervisorState.RECOVERING:
                assert Effect.REVOKE_LEASE in tr.effects
            continue

        # 3. Саботаж периметра всегда уводит в HALTED без выдачи BreakGlassLease.
        if tamper:
            assert tr.next_ctx.state == SupervisorState.HALTED
            assert Effect.RUN_RECOVERY not in tr.effects
            assert Effect.HALT_NEEDS_HUMAN in tr.effects
            if state == SupervisorState.RECOVERING:
                assert Effect.REVOKE_LEASE in tr.effects
            continue

        # 4. Липкий HALTED: без явного reset_halt автомат не выходит и ничего не запускает.
        if state == SupervisorState.HALTED and not reset_halt:
            assert tr.next_ctx.state == SupervisorState.HALTED
            assert tr.effects == (Effect.NONE,)
            continue

        # 5. Инвариант снятия прав: любой выход из RECOVERING обязан содержать REVOKE_LEASE.
        if state == SupervisorState.RECOVERING and tr.next_ctx.state != SupervisorState.RECOVERING:
            assert Effect.REVOKE_LEASE in tr.effects

        # 6. Инвариант fail-closed: без proof_green или при escalated никогда не выходим в GREEN/DEGRADED_SUPERVISOR.
        if not proof_green or escalated:
            assert tr.next_ctx.state not in (SupervisorState.GREEN, SupervisorState.DEGRADED_SUPERVISOR)


def test_fsm_debounce_suspect_and_hysteresis_exit() -> None:
    cfg = FsmConfig(suspect_threshold=2, recovery_confirm_ticks=3, cooldown_reset_s=600.0, max_missions=3)
    ctx = FsmContext(state=SupervisorState.GREEN)

    # 1-й красный тик -> SUSPECT (без BreakGlassLease, защита от штатного рестарта).
    tr1 = transition(ctx, Signals(False, False, True, False, now=10.0), cfg)
    assert tr1.next_ctx.state == SupervisorState.SUSPECT
    assert tr1.effects == (Effect.NONE,)

    # 2-й красный тик -> RECOVERING + RUN_RECOVERY.
    tr2 = transition(tr1.next_ctx, Signals(False, False, True, False, now=25.0), cfg)
    assert tr2.next_ctx.state == SupervisorState.RECOVERING
    assert tr2.effects == (Effect.RUN_RECOVERY,)
    assert tr2.next_ctx.missions_attempted == 1

    # Гистерезис на выходе: 1-й и 2-й зелёные тики ещё держат RECOVERING.
    tr3 = transition(tr2.next_ctx, Signals(False, True, True, False, now=40.0), cfg)
    assert tr3.next_ctx.state == SupervisorState.RECOVERING
    assert tr3.next_ctx.green_streak == 1
    assert tr3.effects == (Effect.WAIT_RECOVERY,)

    tr4 = transition(tr3.next_ctx, Signals(False, True, True, False, now=55.0), cfg)
    assert tr4.next_ctx.state == SupervisorState.RECOVERING
    assert tr4.next_ctx.green_streak == 2

    # 3-й подряд зелёный тик -> GREEN + REVOKE_LEASE, но missions_attempted ещё не сброшен до cooldown_reset_s.
    tr5 = transition(tr4.next_ctx, Signals(False, True, True, False, now=70.0), cfg)
    assert tr5.next_ctx.state == SupervisorState.GREEN
    assert tr5.effects == (Effect.REVOKE_LEASE,)
    assert tr5.next_ctx.missions_attempted == 1

    # После 600 с стабильного GREEN счётчик миссий обнуляется.
    tr6 = transition(tr5.next_ctx, Signals(False, True, True, False, now=671.0), cfg)
    assert tr6.next_ctx.state == SupervisorState.GREEN
    assert tr6.next_ctx.missions_attempted == 0


def test_fsm_mission_backoff_and_max_missions_halt_and_reset() -> None:
    cfg = FsmConfig(suspect_threshold=1, max_missions=2, mission_backoff_base_s=60.0)
    ctx = FsmContext(state=SupervisorState.GREEN)

    # Миссия 1
    tr1 = transition(ctx, Signals(False, False, True, True, now=100.0), cfg)
    assert tr1.next_ctx.state == SupervisorState.RECOVERING
    assert tr1.next_ctx.missions_attempted == 1
    assert tr1.next_ctx.next_retry_at == 160.0

    # Провал раньше backoff -> WAIT_RECOVERY (защита от retry storm).
    tr_wait = transition(tr1.next_ctx, Signals(False, False, True, True, mission_failed=True, now=120.0), cfg)
    assert tr_wait.next_ctx.state == SupervisorState.RECOVERING
    assert tr_wait.effects == (Effect.WAIT_RECOVERY,)

    # После backoff -> повторная миссия 2 (REVOKE_LEASE + RUN_RECOVERY).
    tr2 = transition(tr_wait.next_ctx, Signals(False, False, True, True, mission_failed=True, now=165.0), cfg)
    assert tr2.next_ctx.state == SupervisorState.RECOVERING
    assert tr2.next_ctx.missions_attempted == 2
    assert tr2.effects == (Effect.REVOKE_LEASE, Effect.RUN_RECOVERY)

    # Провал 2-й миссии -> лимит исчерпан -> HALTED + REVOKE_LEASE + HALT_NEEDS_HUMAN.
    tr3 = transition(tr2.next_ctx, Signals(False, False, True, True, mission_failed=True, now=500.0), cfg)
    assert tr3.next_ctx.state == SupervisorState.HALTED
    assert tr3.effects == (Effect.REVOKE_LEASE, Effect.HALT_NEEDS_HUMAN)

    # Случайный зелёный /health не выводит из HALTED без reset_halt.
    tr_sticky = transition(tr3.next_ctx, Signals(False, True, True, False, now=520.0), cfg)
    assert tr_sticky.next_ctx.state == SupervisorState.HALTED
    assert tr_sticky.effects == (Effect.NONE,)

    # Явный reset_halt выводит в GREEN.
    tr_reset = transition(tr_sticky.next_ctx, Signals(False, True, True, False, reset_halt=True, now=540.0), cfg)
    assert tr_reset.next_ctx.state == SupervisorState.GREEN
    assert tr_reset.next_ctx.missions_attempted == 0


def test_fsm_max_missions_zero_and_supervisor_restart_cap() -> None:
    # max_missions=0 (режим только наблюдения) -> сразу HALTED, без BreakGlassLease.
    tr0 = transition(
        FsmContext(state=SupervisorState.GREEN),
        Signals(False, False, True, True, now=10.0),
        FsmConfig(max_missions=0),
    )
    assert tr0.next_ctx.state == SupervisorState.HALTED
    assert tr0.effects == (Effect.HALT_NEEDS_HUMAN,)

    # Лимит рестартов stand_watch: после 2 попыток эскалируем в RECOVERING.
    cfg = FsmConfig(max_sup_restarts=2, max_missions=3)
    ctx = FsmContext(state=SupervisorState.GREEN)
    t1 = transition(ctx, Signals(False, True, False, False, now=10.0), cfg)
    assert t1.next_ctx.state == SupervisorState.DEGRADED_SUPERVISOR
    assert t1.effects == (Effect.RESTART_SUPERVISOR,)
    t2 = transition(t1.next_ctx, Signals(False, True, False, False, now=25.0), cfg)
    assert t2.next_ctx.state == SupervisorState.DEGRADED_SUPERVISOR
    t3 = transition(t2.next_ctx, Signals(False, True, False, False, now=40.0), cfg)
    assert t3.next_ctx.state == SupervisorState.RECOVERING
    assert t3.effects == (Effect.RUN_RECOVERY,)
