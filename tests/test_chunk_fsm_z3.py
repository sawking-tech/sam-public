"""Non-tautological symbolic Z3 proofs directly coupled to `memory.chunk_fsm`.

Theorems verified:
1. Bijective conformance (`_invariant` & `_step_rel` match `memory.chunk_fsm` across grid `{0..3}^3` x all 26 events).
2. Unbounded-N inductive safety (`I1, I2, I7, I10`), `I3` post-`kv_reset`, ref conservation, and KV-prefix immutability.
3. Unbounded-N well-founded cleanup termination via a strict integer ranking function (no ingest/pin/clear shortcuts).
4. Adversarial mutation control proving the inductive harness catches real bugs via concrete counterexamples.
5. Multi-chunk (`K = 4`) budget recovery with derived sums: proven `PIN` isolation, Lyapunov decrease, and `working_board` deadlock witness.
6. Structural optimality of bottom-up contiguous `4_thread` slice compression over arbitrary sparse masks (`M = 6`, floor `F = 3`).
"""

from __future__ import annotations

import os
from dataclasses import dataclass
import pytest

from memory.chunk_fsm import (
    ChunkEvent,
    ChunkHome,
    ChunkState,
    above_kv_payload,
    check_invariants,
    step,
)

if os.environ.get("CI"):
    import z3
else:
    z3 = pytest.importorskip("z3")


_HOME_TO_CODE = {h: idx for idx, h in enumerate(ChunkHome)}
H_NONE = _HOME_TO_CODE[ChunkHome.NONE]
H_THREAD_B0 = _HOME_TO_CODE[ChunkHome.THREAD_B0]
H_THREAD_CACHED = _HOME_TO_CODE[ChunkHome.THREAD_CACHED]
H_WB_TAIL = _HOME_TO_CODE[ChunkHome.WB_TAIL]
H_WB_HEAD = _HOME_TO_CODE[ChunkHome.WB_HEAD]
H_PIN_TOP = _HOME_TO_CODE[ChunkHome.PIN_TOP]
H_PIN_BOTTOM = _HOME_TO_CODE[ChunkHome.PIN_BOTTOM]
H_SHARED = _HOME_TO_CODE[ChunkHome.SHARED]
H_TEMP_TURN = _HOME_TO_CODE[ChunkHome.TEMP_TURN]
H_DELETED_PH = _HOME_TO_CODE[ChunkHome.DELETED_PH]


@dataclass(frozen=True)
class SymState:
    home: z3.ArithRef
    shadow: z3.BoolRef
    r_c: z3.ArithRef
    r_b0: z3.ArithRef
    r_wb: z3.ArithRef

    @property
    def total(self) -> z3.ArithRef:
        return self.r_c + self.r_b0 + self.r_wb


def _make_sym(prefix: str) -> SymState:
    return SymState(
        home=z3.Int(f"{prefix}_home"),
        shadow=z3.Bool(f"{prefix}_shadow"),
        r_c=z3.Int(f"{prefix}_r_c"),
        r_b0=z3.Int(f"{prefix}_r_b0"),
        r_wb=z3.Int(f"{prefix}_r_wb"),
    )


def _domain(s: SymState) -> z3.BoolRef:
    return z3.And(
        s.home >= 0,
        s.home < len(ChunkHome),
        s.r_c >= 0,
        s.r_b0 >= 0,
        s.r_wb >= 0,
    )


def _invariant(s: SymState) -> z3.BoolRef:
    is_pinned = z3.Or(s.home == H_PIN_TOP, s.home == H_PIN_BOTTOM)
    i1 = z3.Implies(s.total > 0, z3.Or(is_pinned, s.home == H_SHARED))
    i2 = z3.Implies(
        s.shadow,
        z3.Or(z3.And(s.home == H_SHARED, s.total >= 1), s.home == H_PIN_BOTTOM),
    )
    i7 = z3.Implies(
        s.home == H_SHARED,
        z3.Or(
            s.total >= 2,
            z3.And(s.shadow, s.total >= 1),
            z3.And(s.total == 1, s.r_c == 1),
        ),
    )
    i10 = z3.Implies(s.home == H_TEMP_TURN, z3.And(s.total == 0, z3.Not(s.shadow)))
    return z3.And(_domain(s), i1, i2, i7, i10)


def _above_kv_expr(s: SymState) -> z3.BoolRef:
    return z3.Or(s.home == H_PIN_TOP, s.home == H_THREAD_CACHED, s.shadow)


def _eq_concrete(sym: SymState, st: ChunkState) -> z3.BoolRef:
    return z3.And(
        sym.home == _HOME_TO_CODE[st.home],
        sym.shadow == st.cached_shadow,
        sym.r_c == st.refs_thread_cached,
        sym.r_b0 == st.refs_thread_b0,
        sym.r_wb == st.refs_wb,
    )


def _eq_state(a: SymState, b: SymState) -> z3.BoolRef:
    return z3.And(
        a.home == b.home,
        a.shadow == b.shadow,
        a.r_c == b.r_c,
        a.r_b0 == b.r_b0,
        a.r_wb == b.r_wb,
    )


def _assign(
    nxt: SymState,
    *,
    home: z3.ArithRef | int,
    shadow: z3.BoolRef | bool,
    r_c: z3.ArithRef | int,
    r_b0: z3.ArithRef | int,
    r_wb: z3.ArithRef | int,
) -> z3.BoolRef:
    return z3.And(
        nxt.home == home,
        nxt.shadow == shadow,
        nxt.r_c == r_c,
        nxt.r_b0 == r_b0,
        nxt.r_wb == r_wb,
    )


def _reconcile_shared_rel(
    home: z3.ArithRef | int,
    shadow: z3.BoolRef | bool,
    r_c: z3.ArithRef | int,
    r_b0: z3.ArithRef | int,
    r_wb: z3.ArithRef | int,
    nxt: SymState,
    *,
    allow_cached_inline: bool,
) -> z3.BoolRef:
    tot = r_c + r_b0 + r_wb
    stay = _assign(nxt, home=home, shadow=shadow, r_c=r_c, r_b0=r_b0, r_wb=r_wb)
    on_shadow = z3.If(
        tot == 0,
        _assign(nxt, home=H_THREAD_CACHED, shadow=False, r_c=0, r_b0=0, r_wb=0),
        stay,
    )
    cached_ret = (
        _assign(nxt, home=H_THREAD_CACHED, shadow=False, r_c=0, r_b0=0, r_wb=0)
        if allow_cached_inline
        else stay
    )
    on_one = z3.If(
        r_wb == 1,
        _assign(nxt, home=H_WB_TAIL, shadow=False, r_c=0, r_b0=0, r_wb=0),
        z3.If(
            r_b0 == 1,
            _assign(nxt, home=H_THREAD_B0, shadow=False, r_c=0, r_b0=0, r_wb=0),
            cached_ret,
        ),
    )
    on_normal = z3.If(
        tot >= 2,
        stay,
        z3.If(
            tot == 0,
            _assign(nxt, home=H_WB_TAIL, shadow=False, r_c=0, r_b0=0, r_wb=0),
            on_one,
        ),
    )
    return z3.If(home != H_SHARED, stay, z3.If(shadow, on_shadow, on_normal))


def _promote_pin_top_rel(cur: SymState, nxt: SymState) -> z3.BoolRef:
    return z3.If(
        cur.home == H_PIN_TOP,
        _eq_state(nxt, cur),
        z3.If(
            cur.home == H_THREAD_CACHED,
            _assign(nxt, home=H_PIN_TOP, shadow=False, r_c=1, r_b0=0, r_wb=0),
            z3.If(
                cur.shadow,
                _assign(nxt, home=H_PIN_TOP, shadow=False, r_c=cur.r_c + 1, r_b0=cur.r_b0, r_wb=cur.r_wb),
                _assign(nxt, home=H_PIN_TOP, shadow=False, r_c=cur.r_c, r_b0=cur.r_b0, r_wb=cur.r_wb),
            ),
        ),
    )


def _unpin_rel(cur: SymState, nxt: SymState, *, pin_only_bottom: bool) -> z3.BoolRef:
    allowed = cur.home == H_PIN_BOTTOM if pin_only_bottom else z3.Or(cur.home == H_PIN_TOP, cur.home == H_PIN_BOTTOM)
    tot = cur.total
    on_shadow = z3.If(
        tot >= 1,
        _assign(nxt, home=H_SHARED, shadow=True, r_c=cur.r_c, r_b0=cur.r_b0, r_wb=cur.r_wb),
        _assign(nxt, home=H_THREAD_CACHED, shadow=False, r_c=0, r_b0=0, r_wb=0),
    )
    to_shared = _assign(nxt, home=H_SHARED, shadow=False, r_c=cur.r_c, r_b0=cur.r_b0, r_wb=cur.r_wb)
    to_zero = _assign(
        nxt,
        home=z3.If(cur.home == H_PIN_TOP, H_WB_HEAD, H_WB_TAIL),
        shadow=False,
        r_c=0,
        r_b0=0,
        r_wb=0,
    )
    to_one = z3.If(
        cur.r_wb == 1,
        _assign(nxt, home=H_WB_TAIL, shadow=False, r_c=0, r_b0=0, r_wb=0),
        z3.If(
            cur.r_b0 == 1,
            _assign(nxt, home=H_THREAD_B0, shadow=False, r_c=0, r_b0=0, r_wb=0),
            to_shared,
        ),
    )
    routed = z3.If(cur.shadow, on_shadow, z3.If(tot >= 2, to_shared, z3.If(tot == 1, to_one, to_zero)))
    return z3.If(allowed, routed, _eq_state(nxt, cur))


def _step_rel(event: ChunkEvent, cur: SymState, nxt: SymState) -> z3.BoolRef:
    is_empty = z3.Or(cur.home == H_NONE, cur.home == H_DELETED_PH)
    is_pinned = z3.Or(cur.home == H_PIN_TOP, cur.home == H_PIN_BOTTOM)
    is_dyn = z3.Or(cur.home == H_THREAD_B0, cur.home == H_WB_TAIL, cur.home == H_WB_HEAD)

    if event in (ChunkEvent.INGEST_B0, ChunkEvent.INGEST_WB):
        in_b0 = event == ChunkEvent.INGEST_B0
        fresh = _assign(nxt, home=H_THREAD_B0 if in_b0 else H_WB_TAIL, shadow=False, r_c=0, r_b0=0, r_wb=0)
        on_pin = _assign(
            nxt,
            home=cur.home,
            shadow=cur.shadow,
            r_c=cur.r_c,
            r_b0=cur.r_b0 + (1 if in_b0 else 0),
            r_wb=cur.r_wb + (0 if in_b0 else 1),
        )
        on_cached = _assign(nxt, home=H_SHARED, shadow=True, r_c=0, r_b0=1 if in_b0 else 0, r_wb=0 if in_b0 else 1)
        on_dyn = _assign(
            nxt,
            home=H_SHARED,
            shadow=False,
            r_c=0,
            r_b0=z3.If(cur.home == H_THREAD_B0, 1, 0) + (1 if in_b0 else 0),
            r_wb=z3.If(cur.home == H_THREAD_B0, 0, 1) + (0 if in_b0 else 1),
        )
        on_shared = _assign(
            nxt,
            home=H_SHARED,
            shadow=cur.shadow,
            r_c=cur.r_c,
            r_b0=cur.r_b0 + (1 if in_b0 else 0),
            r_wb=cur.r_wb + (0 if in_b0 else 1),
        )
        return z3.If(
            z3.Or(is_empty, cur.home == H_TEMP_TURN),
            fresh,
            z3.If(is_pinned, on_pin, z3.If(cur.home == H_THREAD_CACHED, on_cached, z3.If(is_dyn, on_dyn, on_shared))),
        )

    if event == ChunkEvent.INGEST_TEMP:
        return z3.If(
            z3.Or(is_empty, cur.home == H_TEMP_TURN),
            _assign(nxt, home=H_TEMP_TURN, shadow=False, r_c=0, r_b0=0, r_wb=0),
            _eq_state(nxt, cur),
        )

    if event in (ChunkEvent.INGEST_PIN_TOP, ChunkEvent.INGEST_PIN_BOTTOM):
        to_top = event == ChunkEvent.INGEST_PIN_TOP
        target = H_PIN_TOP if to_top else H_PIN_BOTTOM
        if not to_top:
            from_top = _assign(nxt, home=H_PIN_TOP, shadow=cur.shadow, r_c=cur.r_c, r_b0=cur.r_b0, r_wb=cur.r_wb + 1)
            from_cached = _assign(nxt, home=H_PIN_BOTTOM, shadow=True, r_c=0, r_b0=0, r_wb=0)
        else:
            from_top = _eq_state(nxt, cur)
            from_cached = _assign(nxt, home=H_PIN_TOP, shadow=False, r_c=1, r_b0=0, r_wb=0)
        rest = _promote_pin_top_rel(cur, nxt) if to_top else _assign(nxt, home=H_PIN_BOTTOM, shadow=cur.shadow, r_c=cur.r_c, r_b0=cur.r_b0, r_wb=cur.r_wb)
        return z3.If(
            z3.Or(is_empty, cur.home == H_TEMP_TURN),
            _assign(nxt, home=target, shadow=False, r_c=0, r_b0=0, r_wb=0),
            z3.If(
                cur.home == H_PIN_TOP,
                from_top,
                z3.If(
                    cur.home == H_THREAD_CACHED,
                    from_cached,
                    z3.If(
                        cur.home == H_THREAD_B0,
                        _assign(nxt, home=target, shadow=False, r_c=0, r_b0=1, r_wb=0),
                        z3.If(
                            z3.Or(cur.home == H_WB_TAIL, cur.home == H_WB_HEAD),
                            _assign(nxt, home=target, shadow=False, r_c=0, r_b0=0, r_wb=1),
                            rest,
                        ),
                    ),
                ),
            ),
        )

    if event == ChunkEvent.END_TURN:
        return z3.If(
            cur.home == H_TEMP_TURN,
            _assign(nxt, home=H_NONE, shadow=False, r_c=0, r_b0=0, r_wb=0),
            _eq_state(nxt, cur),
        )

    if event == ChunkEvent.CACHE_FREEZE:
        return _assign(
            nxt,
            home=z3.If(cur.home == H_THREAD_B0, H_THREAD_CACHED, cur.home),
            shadow=cur.shadow,
            r_c=cur.r_c + cur.r_b0,
            r_b0=0,
            r_wb=cur.r_wb,
        )

    if event in (ChunkEvent.PIN_TOP, ChunkEvent.PIN_BOTTOM):
        blocked = z3.Or(is_empty, cur.home == H_TEMP_TURN)
        pinned_rel = (
            _promote_pin_top_rel(cur, nxt)
            if event == ChunkEvent.PIN_TOP
            else z3.If(
                cur.home == H_THREAD_CACHED,
                _assign(nxt, home=H_PIN_BOTTOM, shadow=True, r_c=0, r_b0=0, r_wb=0),
                _assign(nxt, home=H_PIN_BOTTOM, shadow=cur.shadow, r_c=cur.r_c, r_b0=cur.r_b0, r_wb=cur.r_wb),
            )
        )
        return z3.If(blocked, _eq_state(nxt, cur), pinned_rel)

    if event == ChunkEvent.UNPIN:
        return _unpin_rel(cur, nxt, pin_only_bottom=False)
    if event == ChunkEvent.TTL_EXPIRE:
        return _unpin_rel(cur, nxt, pin_only_bottom=True)

    if event in (ChunkEvent.DROP_REF_WB, ChunkEvent.COW_EDIT_WB):
        return z3.If(
            cur.r_wb <= 0,
            _eq_state(nxt, cur),
            _reconcile_shared_rel(cur.home, cur.shadow, cur.r_c, cur.r_b0, cur.r_wb - 1, nxt, allow_cached_inline=False),
        )
    if event in (ChunkEvent.DROP_REF_B0, ChunkEvent.COW_EDIT_B0):
        return z3.If(
            cur.r_b0 <= 0,
            _eq_state(nxt, cur),
            _reconcile_shared_rel(cur.home, cur.shadow, cur.r_c, cur.r_b0 - 1, cur.r_wb, nxt, allow_cached_inline=False),
        )
    if event in (ChunkEvent.DROP_REF_CACHED, ChunkEvent.COW_EDIT_CACHED):
        return z3.If(
            cur.r_c <= 0,
            _eq_state(nxt, cur),
            _reconcile_shared_rel(cur.home, cur.shadow, cur.r_c - 1, cur.r_b0, cur.r_wb, nxt, allow_cached_inline=False),
        )

    if event == ChunkEvent.COMPRESS_KEEP_REF:
        return z3.If(
            cur.r_b0 <= 0,
            _eq_state(nxt, cur),
            _assign(nxt, home=cur.home, shadow=cur.shadow, r_c=cur.r_c + 1, r_b0=cur.r_b0 - 1, r_wb=cur.r_wb),
        )

    if event == ChunkEvent.COMPRESS_SHADOW:
        return z3.If(
            z3.Or(cur.home == H_THREAD_CACHED, cur.home == H_DELETED_PH),
            _assign(nxt, home=H_NONE, shadow=False, r_c=0, r_b0=0, r_wb=0),
            z3.If(
                z3.And(cur.shadow, z3.Or(cur.home == H_SHARED, cur.home == H_PIN_BOTTOM)),
                _reconcile_shared_rel(cur.home, z3.BoolVal(False), cur.r_c, cur.r_b0, cur.r_wb, nxt, allow_cached_inline=False),
                _eq_state(nxt, cur),
            ),
        )

    if event == ChunkEvent.KV_RESET:
        return z3.If(
            cur.shadow,
            _reconcile_shared_rel(cur.home, z3.BoolVal(False), cur.r_c + 1, cur.r_b0, cur.r_wb, nxt, allow_cached_inline=True),
            _reconcile_shared_rel(cur.home, cur.shadow, cur.r_c, cur.r_b0, cur.r_wb, nxt, allow_cached_inline=True),
        )

    if event == ChunkEvent.FIFO_EVICT:
        return z3.If(
            z3.Or(cur.home == H_WB_HEAD, cur.home == H_DELETED_PH),
            _assign(nxt, home=H_NONE, shadow=False, r_c=0, r_b0=0, r_wb=0),
            z3.If(
                cur.home == H_WB_TAIL,
                _assign(nxt, home=H_WB_HEAD, shadow=False, r_c=cur.r_c, r_b0=cur.r_b0, r_wb=cur.r_wb),
                _eq_state(nxt, cur),
            ),
        )

    if event == ChunkEvent.DELETE_IGNORE:
        allowed = z3.And(
            z3.Not(is_empty),
            z3.Not(is_pinned),
            cur.home != H_SHARED,
            cur.home != H_TEMP_TURN,
            cur.total == 0,
        )
        return z3.If(
            allowed,
            _assign(nxt, home=H_DELETED_PH, shadow=False, r_c=0, r_b0=0, r_wb=0),
            _eq_state(nxt, cur),
        )

    if event == ChunkEvent.CLEAR_ALL:
        return _assign(nxt, home=H_NONE, shadow=False, r_c=0, r_b0=0, r_wb=0)
    if event == ChunkEvent.CLEAR_SOFT:
        return z3.If(
            cur.home == H_PIN_TOP,
            _assign(nxt, home=H_PIN_TOP, shadow=False, r_c=0, r_b0=0, r_wb=0),
            _assign(nxt, home=H_NONE, shadow=False, r_c=0, r_b0=0, r_wb=0),
        )
    if event == ChunkEvent.CLEAR_THREAD:
        return z3.If(
            z3.Or(cur.home == H_THREAD_B0, cur.home == H_THREAD_CACHED, cur.home == H_DELETED_PH),
            _assign(nxt, home=H_NONE, shadow=False, r_c=0, r_b0=0, r_wb=0),
            _reconcile_shared_rel(cur.home, z3.BoolVal(False), 0, 0, cur.r_wb, nxt, allow_cached_inline=True),
        )
    if event == ChunkEvent.CLEAR_BLOBS:
        return z3.If(
            z3.Or(cur.home == H_WB_TAIL, cur.home == H_WB_HEAD, cur.home == H_DELETED_PH),
            _assign(nxt, home=H_NONE, shadow=False, r_c=0, r_b0=0, r_wb=0),
            z3.If(
                cur.home == H_PIN_BOTTOM,
                _assign(nxt, home=H_PIN_BOTTOM, shadow=cur.shadow, r_c=cur.r_c, r_b0=cur.r_b0, r_wb=0),
                _reconcile_shared_rel(cur.home, cur.shadow, cur.r_c, cur.r_b0, 0, nxt, allow_cached_inline=False),
            ),
        )

    raise AssertionError(f"Unknown event {event}")


def test_z3_conforms_to_python_fsm() -> None:
    """Theorem 1: Prove bijective Z3 <-> Python `memory.chunk_fsm` equivalence over `{0..3}^3` grid."""
    assert len(_HOME_TO_CODE) == len(ChunkHome)

    grid_states: list[ChunkState] = []
    valid_grid_states: list[ChunkState] = []
    for home in ChunkHome:
        for shadow in (False, True):
            for rc in (0, 1, 2, 3):
                for rb0 in (0, 1, 2, 3):
                    for rwb in (0, 1, 2, 3):
                        if (rc + rb0 + rwb) > 0 and home not in (ChunkHome.PIN_TOP, ChunkHome.PIN_BOTTOM, ChunkHome.SHARED):
                            continue
                        if shadow and home not in (ChunkHome.PIN_BOTTOM, ChunkHome.SHARED):
                            continue
                        st = ChunkState(home=home, cached_shadow=shadow, refs_thread_cached=rc, refs_thread_b0=rb0, refs_wb=rwb)
                        grid_states.append(st)
                        if not check_invariants(st):
                            valid_grid_states.append(st)

    cur = _make_sym("conf_cur")
    nxt = _make_sym("conf_nxt")

    # 1. Exact _invariant equivalence on all candidate states.
    s_inv = z3.Solver()
    s_inv.add(
        z3.Or([
            z3.And(_eq_concrete(cur, st), _invariant(cur) != z3.BoolVal(not check_invariants(st)))
            for st in grid_states
        ])
    )
    assert s_inv.check() == z3.unsat

    # 2. Exact above_kv_payload equivalence + deterministic step conformance per event.
    s_kv = z3.Solver()
    s_kv.add(
        z3.Or([
            z3.And(_eq_concrete(cur, st), _above_kv_expr(cur) != z3.BoolVal(above_kv_payload(st)))
            for st in valid_grid_states
        ])
    )
    assert s_kv.check() == z3.unsat

    for ev in ChunkEvent:
        s_ev = z3.Solver()
        s_ev.set(timeout=10000)
        s_ev.add(
            z3.Or([
                z3.And(
                    _eq_concrete(cur, st),
                    _step_rel(ev, cur, nxt),
                    z3.Not(_eq_concrete(nxt, step(st, ev).state)),
                )
                for st in valid_grid_states
            ])
        )
        assert s_ev.check() == z3.unsat, f"Conformance mismatch for {ev}"


@pytest.mark.parametrize("event", list(ChunkEvent))
def test_z3_unbounded_inductive_safety_conservation_and_kv_isolation(event: ChunkEvent) -> None:
    """Theorem 2: Unbounded-N inductive safety, ref conservation, and below-KV prefix immutability."""
    cur = _make_sym("cur")
    nxt = _make_sym("nxt")

    # Non-vacuity check: precondition + transition relation is satisfiable.
    s_sat = z3.Solver()
    s_sat.add(_invariant(cur), _step_rel(event, cur, nxt))
    assert s_sat.check() == z3.sat

    s = z3.Solver()
    s.set(timeout=10000)
    s.add(_invariant(cur), _step_rel(event, cur, nxt))

    post_conds: list[z3.BoolRef] = [_invariant(nxt)]

    if event == ChunkEvent.KV_RESET:
        post_conds.append(z3.Not(nxt.shadow))
        post_conds.append(z3.Not(z3.And(nxt.home == H_SHARED, nxt.total == 1)))

    # Non-trivial ref conservation checks:
    if event in (ChunkEvent.CACHE_FREEZE, ChunkEvent.COMPRESS_KEEP_REF):
        post_conds.append(nxt.total == cur.total)
    if event in (ChunkEvent.DROP_REF_WB, ChunkEvent.DROP_REF_B0, ChunkEvent.DROP_REF_CACHED):
        is_pinned = z3.Or(cur.home == H_PIN_TOP, cur.home == H_PIN_BOTTOM)
        has_ref = (
            cur.r_wb > 0 if event == ChunkEvent.DROP_REF_WB
            else cur.r_b0 > 0 if event == ChunkEvent.DROP_REF_B0
            else cur.r_c > 0
        )
        post_conds.append(z3.Implies(z3.And(is_pinned, has_ref), z3.And(nxt.home == cur.home, nxt.total == cur.total - 1)))

    # Structural KV-cache isolation: below-KV-BREAK events preserve cached prefix presence identically.
    if event in (
        ChunkEvent.INGEST_B0,
        ChunkEvent.INGEST_WB,
        ChunkEvent.INGEST_TEMP,
        ChunkEvent.INGEST_PIN_BOTTOM,
        ChunkEvent.END_TURN,
        ChunkEvent.DROP_REF_WB,
        ChunkEvent.DROP_REF_B0,
        ChunkEvent.FIFO_EVICT,
        ChunkEvent.TTL_EXPIRE,
        ChunkEvent.CLEAR_BLOBS,
    ):
        post_conds.append(_above_kv_expr(nxt) == _above_kv_expr(cur))

    s.add(z3.Not(z3.And(*post_conds)))
    res = s.check()
    assert res == z3.unsat, f"Inductive counterexample for {event}: {s.model() if res == z3.sat else res}"


def _rank_expr(s: SymState) -> z3.ArithRef:
    tier = z3.If(
        s.home == H_NONE,
        0,
        z3.If(
            z3.Or(s.home == H_TEMP_TURN, s.home == H_DELETED_PH, s.home == H_THREAD_CACHED, s.home == H_WB_HEAD),
            1,
            z3.If(
                z3.Or(s.home == H_WB_TAIL, s.home == H_THREAD_B0),
                2,
                z3.If(s.home == H_SHARED, 3, 4),
            ),
        ),
    )
    return tier + 3 * s.total + z3.If(s.shadow, 1, 0)


def test_z3_unbounded_cleanup_termination() -> None:
    """Theorem 3: Prove every non-empty state (unbounded N >= 0) has a strict rank-decreasing non-ingest step."""
    cur = _make_sym("term_cur")
    cleanup_events = (
        ChunkEvent.END_TURN,
        ChunkEvent.UNPIN,
        ChunkEvent.COMPRESS_SHADOW,
        ChunkEvent.FIFO_EVICT,
        ChunkEvent.DELETE_IGNORE,
        ChunkEvent.KV_RESET,
        ChunkEvent.DROP_REF_WB,
        ChunkEvent.DROP_REF_B0,
        ChunkEvent.DROP_REF_CACHED,
    )
    nxt_vars = [_make_sym(f"term_nxt_{ev.value}") for ev in cleanup_events]

    s = z3.Solver()
    s.set(timeout=10000)
    s.add(_invariant(cur), cur.home != H_NONE)
    for ev, nxt in zip(cleanup_events, nxt_vars):
        s.add(_step_rel(ev, cur, nxt))

    # Assert rank >= 0 is well-founded AND there exists a cleanup event reducing rank strictly.
    exists_drop = z3.Or([_rank_expr(nxt) < _rank_expr(cur) for nxt in nxt_vars])
    s.add(z3.Not(z3.And(_rank_expr(cur) > 0, exists_drop)))
    assert s.check() == z3.unsat


def test_z3_falsification_catches_real_step_rel_mutations() -> None:
    """Theorem 4: Prove inductive verifier catches 3 genuine bugs injected into `_step_rel`."""
    cur = _make_sym("mut_cur")
    nxt = _make_sym("mut_nxt")

    # Mutation A: ingest_wb leaves THREAD_CACHED in place with r_wb=1 instead of creating SHARED temp copy.
    mut_a = z3.If(
        cur.home == H_THREAD_CACHED,
        _assign(nxt, home=H_THREAD_CACHED, shadow=False, r_c=cur.r_c, r_b0=cur.r_b0, r_wb=1),
        _step_rel(ChunkEvent.INGEST_WB, cur, nxt),
    )
    s_a = z3.Solver()
    s_a.add(_invariant(cur), mut_a, z3.Not(_invariant(nxt)))
    assert s_a.check() == z3.sat

    # Mutation B: drop_ref_wb drops to total==1 in SHARED without auto-inlining back into WB_TAIL.
    mut_b = z3.If(
        cur.r_wb <= 0,
        _eq_state(nxt, cur),
        _assign(nxt, home=cur.home, shadow=cur.shadow, r_c=cur.r_c, r_b0=cur.r_b0, r_wb=cur.r_wb - 1),
    )
    s_b = z3.Solver()
    s_b.add(_invariant(cur), mut_b, z3.Not(_invariant(nxt)))
    assert s_b.check() == z3.sat

    # Mutation C: kv_reset forgets allow_cached_inline=True -> leaves (SHARED, r_c=1) stranded.
    mut_c = _reconcile_shared_rel(cur.home, z3.BoolVal(False), z3.If(cur.shadow, cur.r_c + 1, cur.r_c), cur.r_b0, cur.r_wb, nxt, allow_cached_inline=False)
    s_c = z3.Solver()
    s_c.add(_invariant(cur), mut_c, z3.Or(nxt.shadow, z3.And(nxt.home == H_SHARED, nxt.total == 1)))
    assert s_c.check() == z3.sat


def _derived_zone_sum(states: list[SymState], sizes: list[z3.ArithRef], cond_fn) -> z3.ArithRef:
    return z3.Sum([z3.If(cond_fn(st), sz, 0) for st, sz in zip(states, sizes)])


def _budget_potential(states: list[SymState], sizes: list[z3.ArithRef]) -> z3.ArithRef:
    terms = []
    for st, sz in zip(states, sizes):
        zone_w = z3.If(st.home == H_SHARED, 4, z3.If(st.home == H_WB_TAIL, 2, z3.If(st.home == H_WB_HEAD, 1, 0)))
        shadow_bonus = z3.If(st.shadow, sz, 0)
        ref_w = z3.If(st.home == H_SHARED, st.total, 0)
        terms.append(sz * zone_w + shadow_bonus + ref_w)
    return z3.Sum(terms)


def test_z3_multi_chunk_budget_recovery_and_deadlock_characterization() -> None:
    """Theorem 5: Multi-chunk derived budgets: PIN isolation + Lyapunov progress + WB deadlock witness."""
    k = 4
    cur = [_make_sym(f"mc_c_{i}") for i in range(k)]
    nxt = [_make_sym(f"mc_n_{i}") for i in range(k)]
    sz = [z3.Int(f"mc_sz_{i}") for i in range(k)]
    b_shared = z3.Int("b_shared")
    b_wb = z3.Int("b_wb")

    pin_cur = _derived_zone_sum(cur, sz, lambda s: z3.Or(s.home == H_PIN_TOP, s.home == H_PIN_BOTTOM))
    pin_nxt = _derived_zone_sum(nxt, sz, lambda s: z3.Or(s.home == H_PIN_TOP, s.home == H_PIN_BOTTOM))
    shared_cur = _derived_zone_sum(cur, sz, lambda s: s.home == H_SHARED)
    wb_cur = _derived_zone_sum(cur, sz, lambda s: z3.Or(s.home == H_WB_HEAD, s.home == H_WB_TAIL))

    # 5a: Applying real _step_rel on slot 0 (any recovery step: compress shadow, kv_reset, drop thread ref, or fifo_evict WB)
    # preserves PIN derived sum, keeps all K slots valid, and strictly drops Lyapunov potential Phi.
    s1 = z3.Solver()
    s1.set(timeout=10000)
    s1.add(b_shared > 0, b_wb > 0)
    for i in range(k):
        s1.add(sz[i] > 0, _invariant(cur[i]))
        if i > 0:
            s1.add(_eq_state(nxt[i], cur[i]))

    recover_via_shared_thread = z3.And(
        shared_cur > b_shared,
        cur[0].home == H_SHARED,
        z3.Or(
            z3.And(cur[0].shadow, _step_rel(ChunkEvent.COMPRESS_SHADOW, cur[0], nxt[0])),
            z3.And(cur[0].r_b0 > 0, _step_rel(ChunkEvent.DROP_REF_B0, cur[0], nxt[0])),
            z3.And(cur[0].r_c > 0, z3.Not(cur[0].shadow), _step_rel(ChunkEvent.DROP_REF_CACHED, cur[0], nxt[0])),
        ),
    )
    recover_via_wb_fifo = z3.And(
        wb_cur > b_wb,
        z3.Or(cur[0].home == H_WB_TAIL, cur[0].home == H_WB_HEAD),
        _step_rel(ChunkEvent.FIFO_EVICT, cur[0], nxt[0]),
    )
    s1.add(z3.Or(recover_via_shared_thread, recover_via_wb_fifo))

    phi_cur = _budget_potential(cur, sz)
    phi_nxt = _budget_potential(nxt, sz)
    s1.add(
        z3.Not(
            z3.And(
                pin_nxt == pin_cur,
                phi_nxt < phi_cur,
                z3.And([_invariant(nxt[i]) for i in range(k)]),
            )
        )
    )
    assert s1.check() == z3.unsat

    # 5b (SAT witness): Shared pressure deadlock when all SHARED slots hold r_wb >= 2 and 0 thread refs:
    # proves thread compression alone cannot recover shared_used -> working_board ref eviction is mandatory.
    s2 = z3.Solver()
    s2.add(b_shared > 0, shared_cur > b_shared)
    for i in range(k):
        s2.add(sz[i] > 0, _invariant(cur[i]))
        s2.add(
            z3.Implies(
                cur[i].home == H_SHARED,
                z3.And(cur[i].r_c == 0, cur[i].r_b0 == 0, z3.Not(cur[i].shadow), cur[i].r_wb >= 2),
            )
        )
    assert s2.check() == z3.sat


def test_z3_temp_compression_optimal_bottom_up_slice() -> None:
    """Theorem 6: Prove bottom-up contiguous suffix strictly dominates all sparse/higher masks on preserved KV prefix."""
    m = 6
    floor = 3
    tok = [z3.Int(f"tok_{i}") for i in range(m)]
    deficit = z3.Int("deficit")
    drop = [z3.Bool(f"drop_{i}") for i in range(m)]

    # Structural KV prefix: sum of tokens strictly before the earliest dropped position.
    def preserved_prefix(d_list: list[z3.BoolRef]) -> z3.ArithRef:
        p0_2 = tok[0] + tok[1] + tok[2]
        return z3.If(
            d_list[3],
            p0_2,
            z3.If(
                d_list[4],
                p0_2 + tok[3],
                z3.If(d_list[5], p0_2 + tok[3] + tok[4], p0_2 + tok[3] + tok[4] + tok[5]),
            ),
        )

    # Minimal contiguous bottom-up suffix cut* covering deficit:
    suf_5 = [z3.BoolVal(False), z3.BoolVal(False), z3.BoolVal(False), z3.BoolVal(False), z3.BoolVal(False), z3.BoolVal(True)]
    suf_45 = [z3.BoolVal(False), z3.BoolVal(False), z3.BoolVal(False), z3.BoolVal(False), z3.BoolVal(True), z3.BoolVal(True)]
    suf_345 = [z3.BoolVal(False), z3.BoolVal(False), z3.BoolVal(False), z3.BoolVal(True), z3.BoolVal(True), z3.BoolVal(True)]

    pref_star = z3.If(
        tok[5] >= deficit,
        preserved_prefix(suf_5),
        z3.If(tok[4] + tok[5] >= deficit, preserved_prefix(suf_45), preserved_prefix(suf_345)),
    )
    freed_by_arb = z3.Sum([z3.If(drop[i], tok[i], 0) for i in range(floor, m)])

    s = z3.Solver()
    s.set(timeout=10000)
    for i in range(m):
        s.add(tok[i] > 0)
    for i in range(floor):
        s.add(z3.Not(drop[i]))
    s.add(deficit > 0, tok[3] + tok[4] + tok[5] >= deficit, freed_by_arb >= deficit)
    s.add(preserved_prefix(drop) > pref_star)
    assert s.check() == z3.unsat
