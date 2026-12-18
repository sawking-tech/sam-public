"""Formal Finite State Machine for Context v2 chunk lifecycle and deduplication.

Pure transition core (no I/O, storage, or framework imports) encoding the
symmetric two-flow architecture from ADR-MEM-004 and docs/architecture/context/context-v2.md:

- Flow 1 (narrative, above KV-BREAK once frozen): PIN_TOP -> 4_thread (B3..B0)
- Flow 2 (working objects, below KV-BREAK): working_board (blobs head..tail) <-> shared <-> PIN_BOTTOM
- Placement routing: normal (B0/WB), temp (1-turn TEMP_TURN below KV-BREAK), pin_top, pin_bottom
- Clear modes: clear_thread, clear_blobs, clear_soft (keep PIN_TOP only), clear_all
- 3-way dedup on normal ingest:
  * original in PIN -> stays pinned (no copy in shared; dropping refs to 1/0 never unpins)
  * original in cached 4_thread (> KV-BREAK) -> temporary copy in shared (`cached_shadow`) until KV reset
  * original in unpinned dynamic zone (B0 / working_board) -> moves to shared, both become refs
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import Enum


class ChunkHome(str, Enum):
    """Physical residence of the authoritative chunk payload (or tombstone)."""

    NONE = "none"
    THREAD_B0 = "thread_b0"
    THREAD_CACHED = "thread_cached"
    WB_TAIL = "wb_tail"
    WB_HEAD = "wb_head"
    PIN_TOP = "pin_top"
    PIN_BOTTOM = "pin_bottom"
    SHARED = "shared"
    TEMP_TURN = "temp_turn"
    DELETED_PH = "deleted_ph"


class ChunkEvent(str, Enum):
    """Lifecycle events affecting a single addressable chunk `<doc_id>.<pos>.<own_hash>`."""

    INGEST_B0 = "ingest_b0"
    INGEST_WB = "ingest_wb"
    INGEST_TEMP = "ingest_temp"
    INGEST_PIN_TOP = "ingest_pin_top"
    INGEST_PIN_BOTTOM = "ingest_pin_bottom"
    END_TURN = "end_turn"
    CACHE_FREEZE = "cache_freeze"
    PIN_TOP = "pin_top"
    PIN_BOTTOM = "pin_bottom"
    UNPIN = "unpin"
    TTL_EXPIRE = "ttl_expire"
    DROP_REF_WB = "drop_ref_wb"
    DROP_REF_B0 = "drop_ref_b0"
    DROP_REF_CACHED = "drop_ref_cached"
    COW_EDIT_WB = "cow_edit_wb"
    COW_EDIT_B0 = "cow_edit_b0"
    COW_EDIT_CACHED = "cow_edit_cached"
    COMPRESS_KEEP_REF = "compress_keep_ref"
    COMPRESS_SHADOW = "compress_shadow"
    KV_RESET = "kv_reset"
    FIFO_EVICT = "fifo_evict"
    DELETE_IGNORE = "delete_ignore"
    CLEAR_THREAD = "clear_thread"
    CLEAR_BLOBS = "clear_blobs"
    CLEAR_SOFT = "clear_soft"
    CLEAR_ALL = "clear_all"


PINNED_HOMES = frozenset({ChunkHome.PIN_TOP, ChunkHome.PIN_BOTTOM})
DYNAMIC_HOMES = frozenset({ChunkHome.THREAD_B0, ChunkHome.WB_TAIL, ChunkHome.WB_HEAD})
EMPTY_HOMES = frozenset({ChunkHome.NONE, ChunkHome.DELETED_PH})

_DROP_OR_COW_FIELD = {
    ChunkEvent.DROP_REF_WB: "refs_wb",
    ChunkEvent.COW_EDIT_WB: "refs_wb",
    ChunkEvent.DROP_REF_B0: "refs_thread_b0",
    ChunkEvent.COW_EDIT_B0: "refs_thread_b0",
    ChunkEvent.DROP_REF_CACHED: "refs_thread_cached",
    ChunkEvent.COW_EDIT_CACHED: "refs_thread_cached",
}


@dataclass(frozen=True, slots=True)
class ChunkState:
    """Complete abstract state of a chunk and its external reference counts."""

    home: ChunkHome = ChunkHome.NONE
    cached_shadow: bool = False
    refs_thread_cached: int = 0
    refs_thread_b0: int = 0
    refs_wb: int = 0

    @property
    def ext_refs(self) -> int:
        """Total number of live external reference placeholders pointing to this chunk."""
        return self.refs_thread_cached + self.refs_thread_b0 + self.refs_wb


@dataclass(frozen=True, slots=True)
class TransitionResult:
    """Outcome of applying an event to a ChunkState."""

    state: ChunkState
    accepted: bool
    reason: str = "ok"


def above_kv_payload(state: ChunkState) -> bool:
    """Return True if an active payload copy resides in the KV-cached prefix (`PIN_TOP` or cached `4_thread`)."""
    return state.home in (ChunkHome.PIN_TOP, ChunkHome.THREAD_CACHED) or state.cached_shadow


def _inc(val: int, delta: int, ref_cap: int | None) -> int:
    nxt = val + delta
    return min(ref_cap, nxt) if ref_cap is not None else nxt


def _dec_choices(val: int, ref_cap: int | None) -> tuple[int, ...]:
    if val <= 0:
        return ()
    if ref_cap is not None and val >= ref_cap and ref_cap >= 2:
        return (ref_cap - 1, ref_cap)
    return (val - 1,)


def reconcile_shared(state: ChunkState, *, allow_cached_inline: bool = False) -> ChunkState:
    """Apply ref_count auto-transitions strictly for `home == ChunkHome.SHARED`.

    Pinned chunks (`PIN_TOP`, `PIN_BOTTOM`) never auto-move when refs drop.
    """
    if state.home != ChunkHome.SHARED:
        return state

    if state.cached_shadow:
        if state.ext_refs == 0:
            # All external refs vanished before KV_RESET: temp copy collapses cleanly back to cached 4_thread.
            return ChunkState(home=ChunkHome.THREAD_CACHED, cached_shadow=False)
        return state

    total = state.ext_refs
    if total >= 2:
        return state
    if total == 0:
        return ChunkState(home=ChunkHome.WB_TAIL, cached_shadow=False)

    # total == 1: sole-link fork by section
    if state.refs_wb == 1:
        return ChunkState(home=ChunkHome.WB_TAIL, cached_shadow=False)
    if state.refs_thread_b0 == 1:
        return ChunkState(home=ChunkHome.THREAD_B0, cached_shadow=False)
    if state.refs_thread_cached == 1 and allow_cached_inline:
        return ChunkState(home=ChunkHome.THREAD_CACHED, cached_shadow=False)
    return state


def _route_unpin(state: ChunkState) -> ChunkState:
    """Route a PIN_TOP or PIN_BOTTOM chunk on explicit UNPIN / TTL_EXPIRE."""
    total = state.ext_refs
    if state.cached_shadow:
        if total >= 1:
            return replace(state, home=ChunkHome.SHARED, cached_shadow=True)
        # No external refs: collapse back to untouched cached 4_thread without breaking KV.
        return ChunkState(home=ChunkHome.THREAD_CACHED, cached_shadow=False)

    if total >= 2:
        return replace(state, home=ChunkHome.SHARED, cached_shadow=False)
    if total == 1:
        if state.refs_wb == 1:
            return ChunkState(home=ChunkHome.WB_TAIL)
        if state.refs_thread_b0 == 1:
            return ChunkState(home=ChunkHome.THREAD_B0)
        # Sole link sits in cached 4_thread (> KV-BREAK): stage in shared until KV_RESET.
        return replace(state, home=ChunkHome.SHARED, cached_shadow=False)
    target_home = ChunkHome.WB_HEAD if state.home == ChunkHome.PIN_TOP else ChunkHome.WB_TAIL
    return ChunkState(home=target_home)


def check_invariants(state: ChunkState) -> list[str]:
    """Return human-readable invariant violations for `state` (empty list means valid)."""
    errors: list[str] = []
    if state.refs_thread_cached < 0 or state.refs_thread_b0 < 0 or state.refs_wb < 0:
        errors.append(f"negative ref count in {state}")
    if state.ext_refs > 0 and state.home not in (PINNED_HOMES | {ChunkHome.SHARED}):
        errors.append(f"I1 violated: live refs={state.ext_refs} with home={state.home.value}")
    if state.cached_shadow and not (
        (state.home == ChunkHome.SHARED and state.ext_refs >= 1)
        or state.home == ChunkHome.PIN_BOTTOM
    ):
        errors.append(f"I2 violated: cached_shadow=True on {state}")
    if state.home == ChunkHome.SHARED and not (
        state.ext_refs >= 2
        or (state.cached_shadow and state.ext_refs >= 1)
        or (state.ext_refs == 1 and state.refs_thread_cached == 1)
    ):
        errors.append(f"I7 violated: invalid SHARED residency on {state}")
    if state.home == ChunkHome.TEMP_TURN and (state.ext_refs > 0 or state.cached_shadow):
        errors.append(f"I10 violated: invalid TEMP_TURN state {state}")
    return errors


def _handle_ingest(state: ChunkState, incoming_is_b0: bool, ref_cap: int | None) -> TransitionResult:
    field_name = "refs_thread_b0" if incoming_is_b0 else "refs_wb"
    fresh_home = ChunkHome.THREAD_B0 if incoming_is_b0 else ChunkHome.WB_TAIL

    if state.home in EMPTY_HOMES or state.home == ChunkHome.TEMP_TURN:
        return TransitionResult(ChunkState(home=fresh_home), True)
    if state.home in PINNED_HOMES:
        cur = getattr(state, field_name)
        return TransitionResult(replace(state, **{field_name: _inc(cur, 1, ref_cap)}), True)
    if state.home == ChunkHome.THREAD_CACHED:
        return TransitionResult(
            ChunkState(
                home=ChunkHome.SHARED,
                cached_shadow=True,
                refs_thread_b0=1 if incoming_is_b0 else 0,
                refs_wb=0 if incoming_is_b0 else 1,
            ),
            True,
        )
    if state.home in DYNAMIC_HOMES:
        old_field = "refs_thread_b0" if state.home == ChunkHome.THREAD_B0 else "refs_wb"
        b0_count = (1 if old_field == "refs_thread_b0" else 0) + (1 if incoming_is_b0 else 0)
        wb_count = (1 if old_field == "refs_wb" else 0) + (0 if incoming_is_b0 else 1)
        return TransitionResult(
            ChunkState(
                home=ChunkHome.SHARED,
                cached_shadow=False,
                refs_thread_b0=_inc(0, b0_count, ref_cap),
                refs_wb=_inc(0, wb_count, ref_cap),
            ),
            True,
        )
    cur = getattr(state, field_name)
    return TransitionResult(replace(state, **{field_name: _inc(cur, 1, ref_cap)}), True)


def _promote_to_pin_top(state: ChunkState, ref_cap: int | None) -> ChunkState:
    """Move or promote any non-empty chunk into `PIN_TOP`, materializing shadow as a cached ref."""
    if state.home == ChunkHome.PIN_TOP:
        return state
    if state.home == ChunkHome.THREAD_CACHED:
        return ChunkState(home=ChunkHome.PIN_TOP, refs_thread_cached=1)
    if state.cached_shadow:
        return ChunkState(
            home=ChunkHome.PIN_TOP,
            cached_shadow=False,
            refs_thread_cached=_inc(state.refs_thread_cached, 1, ref_cap),
            refs_thread_b0=state.refs_thread_b0,
            refs_wb=state.refs_wb,
        )
    return replace(state, home=ChunkHome.PIN_TOP, cached_shadow=False)


def _handle_ingest_pin(state: ChunkState, to_top: bool, ref_cap: int | None) -> TransitionResult:
    if state.home in EMPTY_HOMES or state.home == ChunkHome.TEMP_TURN:
        return TransitionResult(ChunkState(home=ChunkHome.PIN_TOP if to_top else ChunkHome.PIN_BOTTOM), True)

    if not to_top and state.home == ChunkHome.PIN_TOP:
        # Never demote a session-cached PIN_TOP reference; incoming WB side becomes a ref.
        return TransitionResult(replace(state, refs_wb=_inc(state.refs_wb, 1, ref_cap)), True)

    if state.home == ChunkHome.THREAD_CACHED:
        if to_top:
            return TransitionResult(ChunkState(home=ChunkHome.PIN_TOP, refs_thread_cached=1), True)
        return TransitionResult(ChunkState(home=ChunkHome.PIN_BOTTOM, cached_shadow=True), True)

    if state.home == ChunkHome.THREAD_B0:
        return TransitionResult(
            ChunkState(home=ChunkHome.PIN_TOP if to_top else ChunkHome.PIN_BOTTOM, refs_thread_b0=1),
            True,
        )

    if state.home in (ChunkHome.WB_TAIL, ChunkHome.WB_HEAD):
        return TransitionResult(
            ChunkState(home=ChunkHome.PIN_TOP if to_top else ChunkHome.PIN_BOTTOM, refs_wb=1),
            True,
        )

    if to_top:
        return TransitionResult(_promote_to_pin_top(state, ref_cap), True)
    return TransitionResult(replace(state, home=ChunkHome.PIN_BOTTOM), True)


def _handle_clear(state: ChunkState, event: ChunkEvent) -> TransitionResult:
    if event == ChunkEvent.CLEAR_ALL:
        return TransitionResult(ChunkState(home=ChunkHome.NONE), True)
    if event == ChunkEvent.CLEAR_SOFT:
        if state.home == ChunkHome.PIN_TOP:
            return TransitionResult(ChunkState(home=ChunkHome.PIN_TOP), True)
        return TransitionResult(ChunkState(home=ChunkHome.NONE), True)
    if event == ChunkEvent.CLEAR_THREAD:
        if state.home in (ChunkHome.THREAD_B0, ChunkHome.THREAD_CACHED, ChunkHome.DELETED_PH):
            return TransitionResult(ChunkState(home=ChunkHome.NONE), True)
        nxt = replace(state, cached_shadow=False, refs_thread_cached=0, refs_thread_b0=0)
        return TransitionResult(reconcile_shared(nxt, allow_cached_inline=True), True)
    # CLEAR_BLOBS
    if state.home in (ChunkHome.WB_TAIL, ChunkHome.WB_HEAD, ChunkHome.PIN_BOTTOM, ChunkHome.DELETED_PH):
        if state.home == ChunkHome.PIN_BOTTOM:
            # Unpinned blobs cleared; PIN_BOTTOM stays unless TTL/unpin. Zero WB refs.
            return TransitionResult(replace(state, refs_wb=0), True)
        return TransitionResult(ChunkState(home=ChunkHome.NONE), True)
    nxt = replace(state, refs_wb=0)
    return TransitionResult(reconcile_shared(nxt, allow_cached_inline=False), True)


def step_variants(
    state: ChunkState,
    event: ChunkEvent,
    *,
    ref_cap: int | None = None,
) -> tuple[TransitionResult, ...]:
    """Compute all next states for `(state, event)`.

    With `ref_cap=None` (default), returns a 1-element tuple with exact integer counts.
    With bounded `ref_cap >= 2` (for finite-state BFS), decrementing a saturated count
    branches over `{ref_cap - 1, ref_cap}` to cover both concrete outcomes `== ref_cap`
    and `> ref_cap`.
    """
    if event == ChunkEvent.INGEST_B0:
        return (_handle_ingest(state, True, ref_cap),)
    if event == ChunkEvent.INGEST_WB:
        return (_handle_ingest(state, False, ref_cap),)
    if event == ChunkEvent.INGEST_TEMP:
        if state.home in EMPTY_HOMES or state.home == ChunkHome.TEMP_TURN:
            return (TransitionResult(ChunkState(home=ChunkHome.TEMP_TURN), True),)
        return (TransitionResult(state, True),)
    if event in (ChunkEvent.INGEST_PIN_TOP, ChunkEvent.INGEST_PIN_BOTTOM):
        return (_handle_ingest_pin(state, event == ChunkEvent.INGEST_PIN_TOP, ref_cap),)
    if event == ChunkEvent.END_TURN:
        if state.home == ChunkHome.TEMP_TURN:
            return (TransitionResult(ChunkState(home=ChunkHome.NONE), True),)
        return (TransitionResult(state, True),)

    if event == ChunkEvent.CACHE_FREEZE:
        nxt_home = ChunkHome.THREAD_CACHED if state.home == ChunkHome.THREAD_B0 else state.home
        nxt_cached = _inc(state.refs_thread_cached, state.refs_thread_b0, ref_cap)
        nxt = replace(state, home=nxt_home, refs_thread_cached=nxt_cached, refs_thread_b0=0)
        return (TransitionResult(nxt, True),)

    if event in (ChunkEvent.PIN_TOP, ChunkEvent.PIN_BOTTOM):
        if state.home in EMPTY_HOMES:
            return (TransitionResult(state, False, "cannot_pin_empty_or_deleted"),)
        if state.home == ChunkHome.TEMP_TURN:
            return (TransitionResult(state, False, "cannot_pin_temp_turn"),)
        if event == ChunkEvent.PIN_TOP:
            return (TransitionResult(_promote_to_pin_top(state, ref_cap), True),)
        if state.home == ChunkHome.THREAD_CACHED:
            return (TransitionResult(ChunkState(home=ChunkHome.PIN_BOTTOM, cached_shadow=True), True),)
        return (TransitionResult(replace(state, home=ChunkHome.PIN_BOTTOM), True),)

    if event == ChunkEvent.UNPIN:
        if state.home not in PINNED_HOMES:
            return (TransitionResult(state, False, "not_pinned"),)
        return (TransitionResult(_route_unpin(state), True),)

    if event == ChunkEvent.TTL_EXPIRE:
        if state.home != ChunkHome.PIN_BOTTOM:
            return (TransitionResult(state, False, "ttl_applies_only_to_pin_bottom"),)
        return (TransitionResult(_route_unpin(state), True),)

    if event in _DROP_OR_COW_FIELD:
        field_name = _DROP_OR_COW_FIELD[event]
        cur = getattr(state, field_name)
        choices = _dec_choices(cur, ref_cap)
        if not choices:
            return (TransitionResult(state, False, f"no_{field_name}"),)
        return tuple(
            TransitionResult(reconcile_shared(replace(state, **{field_name: c})), True)
            for c in choices
        )

    if event == ChunkEvent.COMPRESS_KEEP_REF:
        choices = _dec_choices(state.refs_thread_b0, ref_cap)
        if not choices:
            return (TransitionResult(state, False, "no_b0_ref"),)
        nxt_cached = _inc(state.refs_thread_cached, 1, ref_cap)
        return tuple(
            TransitionResult(replace(state, refs_thread_b0=c, refs_thread_cached=nxt_cached), True)
            for c in choices
        )

    if event == ChunkEvent.COMPRESS_SHADOW:
        if state.home in (ChunkHome.THREAD_CACHED, ChunkHome.DELETED_PH):
            return (TransitionResult(ChunkState(home=ChunkHome.NONE), True),)
        if state.cached_shadow and state.home in (ChunkHome.SHARED, ChunkHome.PIN_BOTTOM):
            return (TransitionResult(reconcile_shared(replace(state, cached_shadow=False)), True),)
        return (TransitionResult(state, False, "no_cached_original_to_compress"),)

    if event == ChunkEvent.KV_RESET:
        if state.cached_shadow:
            nxt = replace(
                state,
                cached_shadow=False,
                refs_thread_cached=_inc(state.refs_thread_cached, 1, ref_cap),
            )
            return (TransitionResult(reconcile_shared(nxt, allow_cached_inline=True), True),)
        return (TransitionResult(reconcile_shared(state, allow_cached_inline=True), True),)

    if event == ChunkEvent.FIFO_EVICT:
        if state.home in (ChunkHome.WB_HEAD, ChunkHome.DELETED_PH):
            return (TransitionResult(ChunkState(home=ChunkHome.NONE), True),)
        if state.home == ChunkHome.WB_TAIL:
            return (TransitionResult(replace(state, home=ChunkHome.WB_HEAD), True),)
        return (TransitionResult(state, False, "cannot_fifo_evict_non_wb"),)

    if event == ChunkEvent.DELETE_IGNORE:
        if state.home in EMPTY_HOMES:
            return (TransitionResult(state, False, "already_empty_or_deleted"),)
        if state.home == ChunkHome.TEMP_TURN:
            return (TransitionResult(state, False, "cannot_delete_temp_turn"),)
        if state.home in PINNED_HOMES:
            return (TransitionResult(state, False, "unpin_before_delete"),)
        if state.home == ChunkHome.SHARED or state.ext_refs > 0:
            return (TransitionResult(state, False, "cannot_delete_referenced_or_shared"),)
        return (TransitionResult(ChunkState(home=ChunkHome.DELETED_PH), True),)

    if event in (ChunkEvent.CLEAR_THREAD, ChunkEvent.CLEAR_BLOBS, ChunkEvent.CLEAR_SOFT, ChunkEvent.CLEAR_ALL):
        return (_handle_clear(state, event),)

    raise AssertionError(f"Unhandled event: {event!r}")  # pragma: no cover


def step(state: ChunkState, event: ChunkEvent) -> TransitionResult:
    """Deterministic concrete FSM step (unbounded integer ref counts)."""
    return step_variants(state, event, ref_cap=None)[0]


def verify_all_invariant_combinations() -> tuple[set[ChunkState], list[tuple[ChunkState, ChunkEvent, ChunkState]]]:
    """Explore all reachable abstract states (`ref_cap=2`) via BFS."""
    initial = ChunkState()
    visited: set[ChunkState] = {initial}
    queue = [initial]
    edges: list[tuple[ChunkState, ChunkEvent, ChunkState]] = []

    while queue:
        cur = queue.pop(0)
        for ev in ChunkEvent:
            for res in step_variants(cur, ev, ref_cap=2):
                nxt = res.state
                edges.append((cur, ev, nxt))
                if nxt not in visited:
                    visited.add(nxt)
                    queue.append(nxt)
    return visited, edges
