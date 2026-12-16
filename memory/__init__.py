"""Модуль сборки контекста и управления памятью SAM (#47, ADR-031).

Чистый слой без зависимостей от `gateway/` и органов (`voice/`, `radar/`, `mcp/`):
зависит только от `common/` и `cortex/core/`.
"""
from .context_builder import (
    MODE_ISOLATED_WORKFLOW,
    MODE_MIRROR_FALLBACK,
    MODE_NORMAL,
    ContextBlock,
    ContextInput,
    block_stats,
    build_context_blocks,
    build_context_messages,
    build_context_with_segments,
    ingest_to_board_or_inline,
    memory_pressure_line,
)
from .segments import (
    ZONE_ASSOCIATIONS,
    ZONE_BOARD,
    ZONE_THREAD,
    SegmentIndex,
    split_semantic_blocks,
)

__all__ = [
    "ContextBlock",
    "ContextInput",
    "MODE_ISOLATED_WORKFLOW",
    "MODE_MIRROR_FALLBACK",
    "MODE_NORMAL",
    "SegmentIndex",
    "ZONE_ASSOCIATIONS",
    "ZONE_BOARD",
    "ZONE_THREAD",
    "block_stats",
    "build_context_blocks",
    "build_context_messages",
    "build_context_with_segments",
    "ingest_to_board_or_inline",
    "memory_pressure_line",
    "split_semantic_blocks",
]
