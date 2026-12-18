"""Модуль памяти и сборки контекста SAM (#47, #49, #56, ADR-031).

Четыре опоры + система ассоциаций, 0 зависимостей на `gateway/` и органы (`voice/`, `radar/`, `mcp/`):
- `ContextJournal` (`memory/context_journal.py`) - первичный локальный опорный журнал ходов (WAL + CAS `pop_tail` + `evict_acked`);
- `ContextThreadRepo` (`memory/repos/context_thread_repo.py`) - хранилище треда контекста (события/диалог + мысли);
- `ContextBuilder` (`memory/context_builder.py`) - кэш-дружелюбная сборка контекста;
- `SegmentIndex` (`memory/segments.py`) - зональная разметка (`t`/`b`/`a`) для точечного `--from ... --pin`;
- `associations` (`memory/associations.py`) - система ассоциаций на входе.
"""
from . import associations
from .context_builder import (
    MODE_ISOLATED_WORKFLOW,
    MODE_MIRROR_FALLBACK,
    MODE_NORMAL,
    ContextBlock,
    ContextInput,
    block_stats,
    build_canonical_prompt,
    build_context_blocks,
    build_context_messages,
    build_context_with_segments,
    build_snapshot_state,
    compute_kv_diff,
    estimate_tokens,
    extract_context_slice,
    format_context_toc,
    ingest_to_board_or_inline,
    inspect_context_frame,
    memory_pressure_line,
)
from .context_snapshot import (
    DEFAULT_PREFIX_REFRESH_KV_PCT,
    DEFAULT_TRAIL_DEPTH,
    ContextSnapshotStore,
    apply_delta,
    compute_static_prefix_hash,
    diff_states,
    resolve_static_prefix,
)
from .context_journal import (
    DEFAULT_WINDOW_CHARS,
    SHORT_MEMORY_FILE,
    SHORT_MEMORY_WINDOW_CHARS,
    ContextJournal,
    trim_sliding_window,
)
from .repos import (
    ArchiveRepo,
    ContextThreadRepo,
    DialogueNotesRepo,
    MemoryRepo,
    SessionMetaRepo,
    SessionRepo,
)
from .segments import (
    ZONE_ASSOCIATIONS,
    ZONE_BOARD,
    ZONE_THREAD,
    SegmentIndex,
    split_semantic_blocks,
)

__all__ = [
    "ArchiveRepo",
    "ContextBlock",
    "ContextInput",
    "ContextJournal",
    "ContextSnapshotStore",
    "ContextThreadRepo",
    "DEFAULT_PREFIX_REFRESH_KV_PCT",
    "DEFAULT_TRAIL_DEPTH",
    "DEFAULT_WINDOW_CHARS",
    "DialogueNotesRepo",
    "MODE_ISOLATED_WORKFLOW",
    "MODE_MIRROR_FALLBACK",
    "MODE_NORMAL",
    "MemoryRepo",
    "SHORT_MEMORY_FILE",
    "SHORT_MEMORY_WINDOW_CHARS",
    "SegmentIndex",
    "SessionMetaRepo",
    "SessionRepo",
    "ZONE_ASSOCIATIONS",
    "ZONE_BOARD",
    "ZONE_THREAD",
    "apply_delta",
    "associations",
    "block_stats",
    "build_canonical_prompt",
    "build_context_blocks",
    "build_context_messages",
    "build_context_with_segments",
    "build_snapshot_state",
    "compute_kv_diff",
    "compute_static_prefix_hash",
    "diff_states",
    "estimate_tokens",
    "extract_context_slice",
    "format_context_toc",
    "ingest_to_board_or_inline",
    "inspect_context_frame",
    "memory_pressure_line",
    "resolve_static_prefix",
    "split_semantic_blocks",
    "trim_sliding_window",
]
