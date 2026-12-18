"""Exhaustive BFS model-checking and transition tests for `memory.chunk_fsm`."""

from __future__ import annotations

from collections import defaultdict, deque
import pytest

from memory.chunk_fsm import (
    ChunkEvent,
    ChunkHome,
    ChunkState,
    PINNED_HOMES,
    above_kv_payload,
    check_invariants,
    step,
    step_variants,
    verify_all_invariant_combinations,
)

_DROP_AND_COW_EVENTS = frozenset({
    ChunkEvent.DROP_REF_WB,
    ChunkEvent.DROP_REF_B0,
    ChunkEvent.DROP_REF_CACHED,
    ChunkEvent.COW_EDIT_WB,
    ChunkEvent.COW_EDIT_B0,
    ChunkEvent.COW_EDIT_CACHED,
})

# Non-ingest cleanup events only (never INGEST_*, PIN_*, or CLEAR_*):
# ensures no sink/trap states hide behind re-ingestion or manual reset.
_CLEANUP_EVENTS = frozenset({
    ChunkEvent.DROP_REF_WB,
    ChunkEvent.DROP_REF_B0,
    ChunkEvent.DROP_REF_CACHED,
    ChunkEvent.UNPIN,
    ChunkEvent.TTL_EXPIRE,
    ChunkEvent.COMPRESS_SHADOW,
    ChunkEvent.FIFO_EVICT,
    ChunkEvent.KV_RESET,
    ChunkEvent.END_TURN,
    ChunkEvent.DELETE_IGNORE,
})

_BELOW_KV_BREAK_EVENTS = frozenset({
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
})


def test_bfs_exhaustive_state_invariants_and_liveness() -> None:
    visited, edges = verify_all_invariant_combinations()

    assert {s.home for s in visited} == set(ChunkHome), "BFS missed a ChunkHome"
    assert len(edges) == len(visited) * len(ChunkEvent) + sum(
        len(step_variants(s, ev, ref_cap=2)) - 1 for s in visited for ev in ChunkEvent
    )

    # Structural invariants I1, I2, I7, I10 hold in 100% of reachable states.
    for state in visited:
        violations = check_invariants(state)
        assert violations == [], f"Violations for {state}: {violations}"

    cleanup_rev: dict[ChunkState, set[ChunkState]] = defaultdict(set)
    accepted_events: set[ChunkEvent] = set()

    for cur in visited:
        for ev in ChunkEvent:
            for res in step_variants(cur, ev, ref_cap=2):
                nxt = res.state
                if res.accepted:
                    accepted_events.add(ev)
                if ev in _CLEANUP_EVENTS and res.accepted:
                    cleanup_rev[nxt].add(cur)

                # I3: After KV_RESET, cached_shadow is False and no sole-ref stays stranded in SHARED.
                if ev == ChunkEvent.KV_RESET:
                    assert not nxt.cached_shadow, f"cached_shadow survived KV_RESET from {cur}"
                    assert not (nxt.home == ChunkHome.SHARED and nxt.ext_refs == 1), (
                        f"SHARED with ext_refs==1 survived KV_RESET: {cur} -> {nxt}"
                    )

                # I4: DELETED_PH, NONE, and TEMP_TURN reject PIN_TOP and PIN_BOTTOM without mutation.
                if cur.home in (ChunkHome.DELETED_PH, ChunkHome.NONE, ChunkHome.TEMP_TURN) and ev in (
                    ChunkEvent.PIN_TOP,
                    ChunkEvent.PIN_BOTTOM,
                ):
                    assert not res.accepted
                    assert nxt == cur

                # I5: PIN_TOP / PIN_BOTTOM never auto-move when refs drop to 1 or 0.
                if cur.home in PINNED_HOMES and ev in _DROP_AND_COW_EVENTS:
                    assert nxt.home == cur.home, f"Pinned home moved on {ev}: {cur} -> {nxt}"

                # I6: SHARED rejects FIFO_EVICT, UNPIN, TTL_EXPIRE, and DELETE_IGNORE.
                if cur.home == ChunkHome.SHARED and ev in (
                    ChunkEvent.FIFO_EVICT,
                    ChunkEvent.UNPIN,
                    ChunkEvent.TTL_EXPIRE,
                    ChunkEvent.DELETE_IGNORE,
                ):
                    assert not res.accepted, f"SHARED accepted forbidden {ev}: {cur}"
                    assert nxt == cur

                # TTL_EXPIRE applies strictly to PIN_BOTTOM.
                if ev == ChunkEvent.TTL_EXPIRE:
                    assert res.accepted == (cur.home == ChunkHome.PIN_BOTTOM)
                    if cur.home != ChunkHome.PIN_BOTTOM:
                        assert nxt == cur

                # DELETE_IGNORE is rejected on PIN, TEMP_TURN, EMPTY, SHARED, and referenced blocks.
                if ev == ChunkEvent.DELETE_IGNORE:
                    deletable = (
                        cur.home in (ChunkHome.THREAD_B0, ChunkHome.THREAD_CACHED, ChunkHome.WB_TAIL, ChunkHome.WB_HEAD)
                        and cur.ext_refs == 0
                    )
                    assert res.accepted == deletable

                # COMPRESS_KEEP_REF preserves home/shadow and triggers iff refs_thread_b0 > 0.
                if ev == ChunkEvent.COMPRESS_KEEP_REF:
                    assert res.accepted == (cur.refs_thread_b0 > 0)
                    assert nxt.home == cur.home
                    assert nxt.cached_shadow == cur.cached_shadow

                # Explicit PIN_BOTTOM never demotes session-cached PIN_TOP.
                if cur.home == ChunkHome.PIN_TOP and ev == ChunkEvent.INGEST_PIN_BOTTOM:
                    assert nxt.home == ChunkHome.PIN_TOP

                # Below-KV-BREAK events never disturb the cached prefix or shadow presence.
                if ev in _BELOW_KV_BREAK_EVENTS:
                    assert above_kv_payload(nxt) == above_kv_payload(cur), (
                        f"Below-KV event {ev} changed above_kv_payload: {cur} -> {nxt}"
                    )

                # I10: TEMP_TURN clears on END_TURN and ignores non-temp live chunks on INGEST_TEMP.
                if ev == ChunkEvent.END_TURN:
                    if cur.home == ChunkHome.TEMP_TURN:
                        assert nxt == ChunkState(home=ChunkHome.NONE)
                    else:
                        assert nxt == cur
                if ev == ChunkEvent.INGEST_TEMP and cur.home not in (
                    ChunkHome.NONE,
                    ChunkHome.DELETED_PH,
                    ChunkHome.TEMP_TURN,
                ):
                    assert nxt == cur, f"INGEST_TEMP mutated live chunk {cur} -> {nxt}"

    assert accepted_events == set(ChunkEvent), f"Unexercised events: {set(ChunkEvent) - accepted_events}"

    # I8a: Every cached_shadow state clears shadow in 1 step via KV_RESET and COMPRESS_SHADOW.
    shadow_states = [s for s in visited if s.cached_shadow]
    assert shadow_states
    for s in shadow_states:
        for ev in (ChunkEvent.KV_RESET, ChunkEvent.COMPRESS_SHADOW):
            for res in step_variants(s, ev, ref_cap=2):
                assert res.accepted
                assert not res.state.cached_shadow

    # I8b: Pure cleanup termination (no INGEST_*, no PIN_*, no CLEAR_*):
    # every reachable state returns to NONE via cleanup events alone.
    can_reach_none: set[ChunkState] = {ChunkState(home=ChunkHome.NONE)}
    q = deque(can_reach_none)
    while q:
        target = q.popleft()
        for prev in cleanup_rev[target]:
            if prev not in can_reach_none:
                can_reach_none.add(prev)
                q.append(prev)
    assert can_reach_none == visited, f"Cleanup trap states: {visited - can_reach_none}"


@pytest.mark.parametrize(
    ("pin_event", "refs", "cached_shadow", "expected_home", "expected_cached_refs"),
    [
        (ChunkEvent.PIN_TOP, {}, False, ChunkHome.WB_HEAD, 0),
        (ChunkEvent.PIN_BOTTOM, {}, False, ChunkHome.WB_TAIL, 0),
        (ChunkEvent.PIN_BOTTOM, {}, True, ChunkHome.THREAD_CACHED, 0),
        (ChunkEvent.PIN_BOTTOM, {"refs_wb": 1}, True, ChunkHome.SHARED, 0),
        (ChunkEvent.PIN_TOP, {"refs_wb": 1}, False, ChunkHome.WB_TAIL, 0),
        (ChunkEvent.PIN_BOTTOM, {"refs_wb": 1}, False, ChunkHome.WB_TAIL, 0),
        (ChunkEvent.PIN_TOP, {"refs_thread_b0": 1}, False, ChunkHome.THREAD_B0, 0),
        (ChunkEvent.PIN_BOTTOM, {"refs_thread_b0": 1}, False, ChunkHome.THREAD_B0, 0),
        (ChunkEvent.PIN_TOP, {"refs_thread_cached": 1}, False, ChunkHome.SHARED, 1),
        (ChunkEvent.PIN_BOTTOM, {"refs_thread_cached": 1}, False, ChunkHome.SHARED, 1),
        (ChunkEvent.PIN_TOP, {"refs_wb": 2}, False, ChunkHome.SHARED, 0),
        (ChunkEvent.PIN_BOTTOM, {"refs_thread_b0": 1, "refs_wb": 1}, False, ChunkHome.SHARED, 0),
    ],
)
def test_unpin_symmetry_and_fork(
    pin_event: ChunkEvent,
    refs: dict[str, int],
    cached_shadow: bool,
    expected_home: ChunkHome,
    expected_cached_refs: int,
) -> None:
    """Explicit UNPIN routes cleanly by external ref count, shadow status, and sole-link zone."""
    pin_home = ChunkHome.PIN_TOP if pin_event == ChunkEvent.PIN_TOP else ChunkHome.PIN_BOTTOM
    state = ChunkState(home=pin_home, cached_shadow=cached_shadow, **refs)
    res = step(state, ChunkEvent.UNPIN)
    assert res.accepted
    assert res.state.home == expected_home
    assert res.state.refs_thread_cached == expected_cached_refs
    if expected_home == ChunkHome.SHARED and not res.state.cached_shadow and expected_cached_refs == 1:
        reset = step(res.state, ChunkEvent.KV_RESET)
        assert reset.state == ChunkState(home=ChunkHome.THREAD_CACHED)


@pytest.mark.parametrize("pin_home", [ChunkHome.PIN_TOP, ChunkHome.PIN_BOTTOM])
def test_pinned_chunk_never_auto_moves_on_ref_drop(pin_home: ChunkHome) -> None:
    """Dropping external refs from 2 -> 1 -> 0 leaves a pinned chunk in PIN."""
    s = ChunkState(home=pin_home, refs_wb=1, refs_thread_b0=1)
    s1 = step(s, ChunkEvent.DROP_REF_WB).state
    assert s1 == ChunkState(home=pin_home, refs_thread_b0=1)
    s0 = step(s1, ChunkEvent.DROP_REF_B0).state
    assert s0 == ChunkState(home=pin_home)


def test_cached_4_thread_temp_copy_survival_and_collapse() -> None:
    """Cached 4_thread copy survives compression, or collapses if refs drop before KV_RESET."""
    s0 = ChunkState(home=ChunkHome.THREAD_CACHED)
    s1 = step(s0, ChunkEvent.INGEST_WB).state
    assert s1 == ChunkState(home=ChunkHome.SHARED, cached_shadow=True, refs_wb=1)

    # Path A: 4_thread shadow compresses before KV_RESET -> SHARED survives & inlines to WB.
    assert step(s1, ChunkEvent.COMPRESS_SHADOW).state == ChunkState(home=ChunkHome.WB_TAIL)

    # Path B: WB ref drops before KV_RESET -> temp copy collapses, original stays in THREAD_CACHED.
    assert step(s1, ChunkEvent.DROP_REF_WB).state == ChunkState(home=ChunkHome.THREAD_CACHED)


def test_deleted_placeholder_cannot_be_pinned_and_evicts_cleanly() -> None:
    s0 = ChunkState(home=ChunkHome.THREAD_B0)
    s_del = step(s0, ChunkEvent.DELETE_IGNORE).state
    assert s_del == ChunkState(home=ChunkHome.DELETED_PH)

    for pin_ev in (ChunkEvent.PIN_TOP, ChunkEvent.PIN_BOTTOM):
        blocked = step(s_del, pin_ev)
        assert not blocked.accepted
        assert blocked.state == s_del

    assert step(s_del, ChunkEvent.FIFO_EVICT).state == ChunkState(home=ChunkHome.NONE)
    assert step(s_del, ChunkEvent.COMPRESS_SHADOW).state == ChunkState(home=ChunkHome.NONE)
    assert step(s_del, ChunkEvent.INGEST_B0).state == ChunkState(home=ChunkHome.THREAD_B0)


def test_temp_turn_lifecycle_and_zero_kv_disruption() -> None:
    """`placement=temp` burns cleanly on END_TURN and never mutates warm live chunks."""
    temp_state = step(ChunkState(), ChunkEvent.INGEST_TEMP).state
    assert temp_state == ChunkState(home=ChunkHome.TEMP_TURN)
    assert not step(temp_state, ChunkEvent.PIN_TOP).accepted
    assert not step(temp_state, ChunkEvent.PIN_BOTTOM).accepted
    assert step(temp_state, ChunkEvent.CACHE_FREEZE).state == temp_state
    assert step(temp_state, ChunkEvent.END_TURN).state == ChunkState(home=ChunkHome.NONE)

    for live in (
        ChunkState(home=ChunkHome.THREAD_CACHED),
        ChunkState(home=ChunkHome.PIN_TOP, refs_wb=1),
        ChunkState(home=ChunkHome.PIN_BOTTOM, cached_shadow=True, refs_wb=1),
        ChunkState(home=ChunkHome.SHARED, cached_shadow=True, refs_wb=1),
    ):
        assert step(live, ChunkEvent.INGEST_TEMP).state == live


@pytest.mark.parametrize(
    ("ingest_ev", "start", "expected"),
    [
        (ChunkEvent.INGEST_PIN_TOP, ChunkState(), ChunkState(home=ChunkHome.PIN_TOP)),
        (ChunkEvent.INGEST_PIN_BOTTOM, ChunkState(home=ChunkHome.TEMP_TURN), ChunkState(home=ChunkHome.PIN_BOTTOM)),
        (ChunkEvent.INGEST_PIN_TOP, ChunkState(home=ChunkHome.THREAD_B0), ChunkState(home=ChunkHome.PIN_TOP, refs_thread_b0=1)),
        (ChunkEvent.INGEST_PIN_BOTTOM, ChunkState(home=ChunkHome.WB_TAIL), ChunkState(home=ChunkHome.PIN_BOTTOM, refs_wb=1)),
        (ChunkEvent.INGEST_PIN_TOP, ChunkState(home=ChunkHome.THREAD_CACHED), ChunkState(home=ChunkHome.PIN_TOP, refs_thread_cached=1)),
        (ChunkEvent.INGEST_PIN_BOTTOM, ChunkState(home=ChunkHome.THREAD_CACHED), ChunkState(home=ChunkHome.PIN_BOTTOM, cached_shadow=True)),
        (ChunkEvent.INGEST_PIN_BOTTOM, ChunkState(home=ChunkHome.PIN_TOP, refs_wb=1), ChunkState(home=ChunkHome.PIN_TOP, refs_wb=2)),
        (ChunkEvent.INGEST_PIN_TOP, ChunkState(home=ChunkHome.PIN_BOTTOM, cached_shadow=True, refs_wb=1), ChunkState(home=ChunkHome.PIN_TOP, refs_thread_cached=1, refs_wb=1)),
        (ChunkEvent.INGEST_PIN_BOTTOM, ChunkState(home=ChunkHome.SHARED, refs_wb=2), ChunkState(home=ChunkHome.PIN_BOTTOM, refs_wb=2)),
        (ChunkEvent.INGEST_PIN_BOTTOM, ChunkState(home=ChunkHome.SHARED, cached_shadow=True, refs_wb=1), ChunkState(home=ChunkHome.PIN_BOTTOM, cached_shadow=True, refs_wb=1)),
    ],
)
def test_explicit_ingest_pin_placement_and_pin_top_protection(
    ingest_ev: ChunkEvent,
    start: ChunkState,
    expected: ChunkState,
) -> None:
    res = step(start, ingest_ev)
    assert res.accepted
    assert res.state == expected


@pytest.mark.parametrize(
    ("clear_ev", "start", "expected"),
    [
        (ChunkEvent.CLEAR_THREAD, ChunkState(home=ChunkHome.SHARED, cached_shadow=True, refs_wb=1), ChunkState(home=ChunkHome.WB_TAIL)),
        (ChunkEvent.CLEAR_BLOBS, ChunkState(home=ChunkHome.SHARED, cached_shadow=True, refs_wb=1), ChunkState(home=ChunkHome.THREAD_CACHED)),
        (ChunkEvent.CLEAR_SOFT, ChunkState(home=ChunkHome.PIN_TOP, refs_wb=2, refs_thread_b0=1), ChunkState(home=ChunkHome.PIN_TOP)),
        (ChunkEvent.CLEAR_SOFT, ChunkState(home=ChunkHome.PIN_BOTTOM, refs_wb=1), ChunkState(home=ChunkHome.NONE)),
        (ChunkEvent.CLEAR_ALL, ChunkState(home=ChunkHome.PIN_TOP, refs_wb=1), ChunkState(home=ChunkHome.NONE)),
    ],
)
def test_clear_modes_preserve_invariants(
    clear_ev: ChunkEvent,
    start: ChunkState,
    expected: ChunkState,
) -> None:
    res = step(start, clear_ev)
    assert res.accepted
    assert res.state == expected
    assert check_invariants(res.state) == []
