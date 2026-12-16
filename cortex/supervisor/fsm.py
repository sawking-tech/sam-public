"""Конечный автомат (FSM) автономного самовосстановления Cortex (ADR-030).

Чистая логика переходов без файлового I/O, сети и процессов.

Состояния (`SupervisorState`):
- `STOPPED` — плановая остановка по флагу `.sam_stop`.
- `GREEN` — система доказанно зелёная (`proof_green=True`, `sup_alive=True`, `escalated=False`).
- `DEGRADED_SUPERVISOR` — система доказанно зелёная, но упал только `stand_watch` (ограничено `max_sup_restarts`).
- `SUSPECT` — первый сбой без подтверждения (debounce, защита от штатного рестарта).
- `RECOVERING` — выдан одноразовый `BreakGlassLease`, идёт миссия восстановления (гистерезис выхода, TTL, backoff).
- `HALTED` — саботаж периметра или исчерпан лимит миссий; права сняты, выход только явным `reset_halt`.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any


class SupervisorState(str, Enum):
    STOPPED = "stopped"
    GREEN = "green"
    DEGRADED_SUPERVISOR = "degraded_supervisor"
    SUSPECT = "suspect"
    RECOVERING = "recovering"
    HALTED = "halted"


class Effect(str, Enum):
    NONE = "none"
    RESTART_SUPERVISOR = "restart_supervisor"
    RUN_RECOVERY = "run_recovery"
    WAIT_RECOVERY = "wait_recovery"
    REVOKE_LEASE = "revoke_lease"
    HALT_NEEDS_HUMAN = "halt_needs_human"


@dataclass(frozen=True)
class FsmConfig:
    suspect_threshold: int = 2       # подряд неуспешных тиков до входа в RECOVERING (защита от flapping)
    recovery_confirm_ticks: int = 3  # подряд зелёных тиков для выхода из RECOVERING (гистерезис)
    cooldown_reset_s: float = 600.0  # сколько секунд стабильного GREEN до сброса missions_attempted
    lease_ttl_s: float = 900.0       # 15 минут на одну миссию до принудительного протухания lease
    max_missions: int = 3            # максимум миссий до принудительного HALTED (0 = только наблюдение)
    max_sup_restarts: int = 3        # максимум рестартов stand_watch до эскалации в RECOVERING
    mission_backoff_base_s: float = 60.0  # базовый backoff между повторными миссиями


@dataclass(frozen=True)
class Signals:
    stopped: bool
    proof_green: bool
    supervisor_alive: bool
    escalated: bool
    security_tamper: bool = False
    lease_expired: bool = False
    mission_failed: bool = False
    reset_halt: bool = False
    now: float = 0.0


@dataclass(frozen=True)
class FsmContext:
    state: SupervisorState = SupervisorState.GREEN
    suspect_ticks: int = 0
    green_streak: int = 0
    green_since: float | None = None
    missions_attempted: int = 0
    sup_restart_attempts: int = 0
    next_retry_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state.value,
            "suspect_ticks": self.suspect_ticks,
            "green_streak": self.green_streak,
            "green_since": self.green_since,
            "missions_attempted": self.missions_attempted,
            "sup_restart_attempts": self.sup_restart_attempts,
            "next_retry_at": self.next_retry_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> FsmContext:
        raw_state = str(data.get("state") or SupervisorState.SUSPECT.value)
        try:
            st = SupervisorState(raw_state)
        except ValueError:
            st = SupervisorState.SUSPECT
        gs = data.get("green_since")
        return cls(
            state=st,
            suspect_ticks=max(0, int(data.get("suspect_ticks", 0))),
            green_streak=max(0, int(data.get("green_streak", 0))),
            green_since=float(gs) if gs is not None else None,
            missions_attempted=max(0, int(data.get("missions_attempted", 0))),
            sup_restart_attempts=max(0, int(data.get("sup_restart_attempts", 0))),
            next_retry_at=max(0.0, float(data.get("next_retry_at", 0.0))),
        )


@dataclass(frozen=True)
class Transition:
    next_ctx: FsmContext
    effects: tuple[Effect, ...]


def _enter_recovery_or_halt(ctx: FsmContext, sig: Signals, cfg: FsmConfig) -> Transition:
    """Единый вход в RECOVERING (или HALTED, если исчерпан лимит `max_missions`)."""
    if cfg.max_missions <= 0 or ctx.missions_attempted >= cfg.max_missions:
        return Transition(
            next_ctx=FsmContext(
                state=SupervisorState.HALTED,
                missions_attempted=ctx.missions_attempted,
                sup_restart_attempts=ctx.sup_restart_attempts,
            ),
            effects=(Effect.HALT_NEEDS_HUMAN,),
        )
    next_attempts = ctx.missions_attempted + 1
    backoff = cfg.mission_backoff_base_s * (2 ** ctx.missions_attempted)
    return Transition(
        next_ctx=FsmContext(
            state=SupervisorState.RECOVERING,
            suspect_ticks=0,
            green_streak=0,
            green_since=None,
            missions_attempted=next_attempts,
            sup_restart_attempts=0,
            next_retry_at=sig.now + backoff,
        ),
        effects=(Effect.RUN_RECOVERY,),
    )


def transition(
    ctx: FsmContext,
    sig: Signals,
    cfg: FsmConfig = FsmConfig(),
) -> Transition:
    """Детерминированный переход конечного автомата по текущему контексту и сигналам."""
    # 1. Плановая остановка человеком (.sam_stop) имеет абсолютный приоритет.
    if sig.stopped:
        effects: tuple[Effect, ...] = (
            (Effect.REVOKE_LEASE,) if ctx.state == SupervisorState.RECOVERING else (Effect.NONE,)
        )
        return Transition(
            next_ctx=FsmContext(state=SupervisorState.STOPPED),
            effects=effects,
        )

    # 2. Саботаж / повреждение файлов безопасности -> немедленный HALTED без выдачи BreakGlassLease.
    if sig.security_tamper:
        effs = (
            (Effect.REVOKE_LEASE, Effect.HALT_NEEDS_HUMAN)
            if ctx.state == SupervisorState.RECOVERING
            else (Effect.HALT_NEEDS_HUMAN,)
        )
        return Transition(
            next_ctx=FsmContext(
                state=SupervisorState.HALTED,
                missions_attempted=ctx.missions_attempted,
            ),
            effects=effs,
        )

    # 3. Липкий HALTED: выход только по явному сбросу человеком (`reset_halt=True`).
    if ctx.state == SupervisorState.HALTED:
        if not sig.reset_halt:
            return Transition(next_ctx=ctx, effects=(Effect.NONE,))
        ctx = FsmContext(state=SupervisorState.GREEN)

    # 4. Здоровый путь: есть доказательство жизни (`proof_green=True`) и нет подтверждённой эскалации.
    if sig.proof_green and not sig.escalated:
        # 4a. Гистерезис выхода из RECOVERING: требуем `recovery_confirm_ticks` подряд зелёных тиков.
        if ctx.state == SupervisorState.RECOVERING:
            streak = ctx.green_streak + 1
            if streak < max(1, cfg.recovery_confirm_ticks):
                return Transition(
                    next_ctx=FsmContext(
                        state=SupervisorState.RECOVERING,
                        suspect_ticks=0,
                        green_streak=streak,
                        green_since=ctx.green_since or sig.now,
                        missions_attempted=ctx.missions_attempted,
                        sup_restart_attempts=ctx.sup_restart_attempts,
                        next_retry_at=ctx.next_retry_at,
                    ),
                    effects=(Effect.WAIT_RECOVERY,),
                )
            # Подтверждённый выход из RECOVERING: снимаем lease, но сохраняем `missions_attempted` до cooldown.
            if not sig.supervisor_alive:
                return Transition(
                    next_ctx=FsmContext(
                        state=SupervisorState.DEGRADED_SUPERVISOR,
                        green_since=sig.now,
                        missions_attempted=ctx.missions_attempted,
                        sup_restart_attempts=1,
                    ),
                    effects=(Effect.REVOKE_LEASE, Effect.RESTART_SUPERVISOR),
                )
            return Transition(
                next_ctx=FsmContext(
                    state=SupervisorState.GREEN,
                    green_since=sig.now,
                    missions_attempted=ctx.missions_attempted,
                ),
                effects=(Effect.REVOKE_LEASE,),
            )

        # 4b. Обычное зелёное состояние: сброс `missions_attempted` только после окна стабильности `cooldown_reset_s`.
        since = ctx.green_since if ctx.green_since is not None else sig.now
        missions = 0 if (sig.now - since >= cfg.cooldown_reset_s) else ctx.missions_attempted

        if not sig.supervisor_alive:
            if ctx.sup_restart_attempts >= max(1, cfg.max_sup_restarts):
                return _enter_recovery_or_halt(
                    FsmContext(
                        state=ctx.state,
                        missions_attempted=missions,
                        sup_restart_attempts=ctx.sup_restart_attempts,
                    ),
                    sig,
                    cfg,
                )
            return Transition(
                next_ctx=FsmContext(
                    state=SupervisorState.DEGRADED_SUPERVISOR,
                    green_since=since,
                    missions_attempted=missions,
                    sup_restart_attempts=ctx.sup_restart_attempts + 1,
                ),
                effects=(Effect.RESTART_SUPERVISOR,),
            )

        return Transition(
            next_ctx=FsmContext(
                state=SupervisorState.GREEN,
                green_since=since,
                missions_attempted=missions,
                sup_restart_attempts=0,
            ),
            effects=(Effect.NONE,),
        )

    # 5. Не-зелёное состояние или подтверждённая эскалация.
    if ctx.state == SupervisorState.RECOVERING:
        # Сброс зелёной серии при новом сбое.
        if not sig.lease_expired and not sig.mission_failed:
            return Transition(
                next_ctx=FsmContext(
                    state=SupervisorState.RECOVERING,
                    green_streak=0,
                    missions_attempted=ctx.missions_attempted,
                    sup_restart_attempts=ctx.sup_restart_attempts,
                    next_retry_at=ctx.next_retry_at,
                ),
                effects=(Effect.WAIT_RECOVERY,),
            )

        if cfg.max_missions <= 0 or ctx.missions_attempted >= cfg.max_missions:
            return Transition(
                next_ctx=FsmContext(
                    state=SupervisorState.HALTED,
                    missions_attempted=ctx.missions_attempted,
                ),
                effects=(Effect.REVOKE_LEASE, Effect.HALT_NEEDS_HUMAN),
            )

        # Защита от retry storm: ждём `next_retry_at` перед новой миссией.
        if sig.now < ctx.next_retry_at:
            return Transition(
                next_ctx=FsmContext(
                    state=SupervisorState.RECOVERING,
                    green_streak=0,
                    missions_attempted=ctx.missions_attempted,
                    next_retry_at=ctx.next_retry_at,
                ),
                effects=(Effect.WAIT_RECOVERY,),
            )

        backoff = cfg.mission_backoff_base_s * (2 ** ctx.missions_attempted)
        return Transition(
            next_ctx=FsmContext(
                state=SupervisorState.RECOVERING,
                green_streak=0,
                missions_attempted=ctx.missions_attempted + 1,
                next_retry_at=sig.now + backoff,
            ),
            effects=(Effect.REVOKE_LEASE, Effect.RUN_RECOVERY),
        )

    # 6. Вход в RECOVERING: при явной эскалации — сразу; при потере proof_green — через debounce `SUSPECT`.
    if sig.escalated:
        return _enter_recovery_or_halt(ctx, sig, cfg)

    next_suspect = ctx.suspect_ticks + 1
    if next_suspect < max(1, cfg.suspect_threshold):
        return Transition(
            next_ctx=FsmContext(
                state=SupervisorState.SUSPECT,
                suspect_ticks=next_suspect,
                missions_attempted=ctx.missions_attempted,
                sup_restart_attempts=ctx.sup_restart_attempts,
            ),
            effects=(Effect.NONE,),
        )

    return _enter_recovery_or_halt(ctx, sig, cfg)
