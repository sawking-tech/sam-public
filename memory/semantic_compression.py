"""Compact semantic compression pool and lazy deterministic packer (#104).

Pure stdlib module with zero imports from ``gateway/``. Implements:
- Single instantaneous snapshot contract (no deleted-chunk resurrection).
- Rare tail ``temp`` LLM output with 3 fields: ``chunks`` (0..4), ``new_blocks``
  (per bucket ``B0..B3`` and adjacent boundaries ``B3|B2``, ``B2|B1``, ``B1|B0``),
  and ``line`` (recommended ordered mix of original and new slugs).
- Structural invariant for every compressed block: strictly ``n`` contiguous
  time-linear sources and at most ``MAX_BLOCK_TOPICS = 2`` distinct topics
  (existing 2-topic summaries are allowed as long as union stays <= 2).
- ``SemanticPool`` caching valid replacements keyed by source content hashes
  so subsequent budget hits apply substitutions with 0 LLM calls while keeping
  strict one-hot slug conservation and monotonic bucket order ``B3 >= B2 >= B1 >= B0``.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from typing import AbstractSet, Any, Mapping, Sequence

UTILITY_LEVEL_MIN = 0
UTILITY_LEVEL_MAX = 4
UTILITY_LEVEL_COUNT = 5
DEFAULT_UTILITY_LEVEL = 2
HARD_PROTECT_LEVEL = 4
UTILITY_LEVEL_WEIGHTS: dict[int, float] = {
    0: 0.0,
    1: 0.25,
    2: 0.50,
    3: 0.75,
    4: 1.0,
}

MAX_BLOCK_TOPICS = 2
MAX_BUCKET_LEVEL = 3

BACKLINK_DECAY = 0.85
KV_TOP_PENALTY = 0.25
LINE_PREFERENCE_BONUS = 0.10
MAX_UTILITY_LOSS_RATIO = 0.15
PROTECTED_FLOOR_UPPER = 3
CHARS_PER_TOKEN = 4.0

CALIBRATION_SKEW_RATIO = 0.80
CALIBRATION_MIN_ITEMS = 4
CALIBRATION_MAX_MISSING_RATIO = 0.20

PROTECTED_ROLES = frozenset({"system"})
DEFAULT_TOPIC = "general"

VALID_SCOPES = ("B3", "B3|B2", "B2", "B2|B1", "B1", "B1|B0", "B0")

_FENCE_RE = re.compile(r"```(?:json|xml)?\s*(.*?)```", re.DOTALL | re.IGNORECASE)
_XML_DETECT_RE = re.compile(r"<(?:ranks|blocks|r\s|block\s)", re.IGNORECASE)
_XML_ATTR_RE = re.compile(r"""(\w+)\s*=\s*(?:"([^"]*)"|'([^']*)')""")
_XML_R_RE = re.compile(r"<r\b([^>]*?)(?:/>|>(.*?)</r>)", re.DOTALL | re.IGNORECASE)
_XML_BLOCK_RE = re.compile(r"<block\b([^>]*)>(.*?)</block>", re.DOTALL | re.IGNORECASE)
_XML_LINE_RE = re.compile(r"<line\b[^>]*>(.*?)</line>", re.DOTALL | re.IGNORECASE)
_SECTION_RE = re.compile(r"^\s*(?:#+\s*|\*\*)?\[(RANKS|BLOCKS|LINE)\](?:\*\*)?\s*$", re.IGNORECASE)
_BLOCK_ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_:-]*$")
_LEVEL_STR_RE = re.compile(r"^(?:[0-4]|(?:0?\.[0-9]+|1\.0+))$")
_SLUG_RANGE_RE = re.compile(r"^\s*([^\s.,;]+)\s*(?:\.\.|–)\s*([^\s.,;]+)\s*$")
_HASH_LEN = 12


class ConservationViolationError(ValueError):
    """Raised when packing violates slug conservation, protection, topic, or monotonicity invariants."""


@dataclass(frozen=True)
class ChunkItem:
    """Single visible chunk in the instantaneous context snapshot."""

    slug: str
    index: int
    bucket: int
    role: str
    tokens: int
    text: str
    timestamp: str = ""
    topics: tuple[str, ...] = ()
    pinned: bool = False
    ref_count: int = 0
    protected: bool = False

    def content_hash(self) -> str:
        """Short deterministic hash of chunk text used to invalidate stale pool entries."""
        return hashlib.sha256((self.text or "").encode("utf-8")).hexdigest()[:_HASH_LEN]


@dataclass(frozen=True)
class ChunkRank:
    """LLM utility ranking for one visible original chunk."""

    slug: str
    level: int
    topics: tuple[str, ...] = (DEFAULT_TOPIC,)
    links: tuple[str, ...] = ()
    reason: str = ""
    missing: bool = False


@dataclass(frozen=True)
class CompressedBlock:
    """Pre-computed replacement block for a contiguous slice of chunks."""

    slug: str
    sources: tuple[str, ...]
    source_hashes: tuple[str, ...]
    level: int
    text: str
    tokens: int
    scope: str
    dst_bucket: int
    merged_id: str
    topics: tuple[str, ...] = (DEFAULT_TOPIC,)
    in_model_line: bool = False
    reason: str = ""


@dataclass(frozen=True)
class PackingResult:
    """Result of lazy deterministic packing from a SemanticPool."""

    line: tuple[str, ...]
    line_buckets: tuple[int, ...]
    kept: tuple[str, ...]
    applied: tuple[CompressedBlock, ...]
    tokens_before: int
    tokens_after: int
    utility_before: float
    utility_after: float
    utility_loss_ratio: float
    efficiency_before: float
    efficiency_after: float
    within_budget: bool


@dataclass(frozen=True)
class CalibrationAudit:
    """Separate audit of LLM 5-level scoring and pool validity."""

    ok: bool
    warnings: tuple[str, ...]
    level_histogram: dict[int, int]
    missing_slugs: tuple[str, ...]
    hallucinated_slugs: tuple[str, ...]
    line_missing_slugs: tuple[str, ...]
    line_duplicate_slugs: tuple[str, ...]
    rejected_blocks: int = 0


def _estimate_tokens(text: str) -> int:
    return max(1, round(len(text or "") / CHARS_PER_TOKEN))


def _clamp_level(raw: Any) -> int:
    if isinstance(raw, bool) or raw is None:
        return DEFAULT_UTILITY_LEVEL
    try:
        val = int(round(float(raw)))
    except (TypeError, ValueError):
        return DEFAULT_UTILITY_LEVEL
    return max(UTILITY_LEVEL_MIN, min(UTILITY_LEVEL_MAX, val))


def _level_from_score(raw_score: Any) -> int:
    try:
        val = float(raw_score)
    except (TypeError, ValueError):
        return DEFAULT_UTILITY_LEVEL
    clamped = max(0.0, min(1.0, val))
    return _clamp_level(round(clamped * UTILITY_LEVEL_MAX))


def _clean_topics(raw_topics: Any, fallback: Sequence[str] = ()) -> tuple[str, ...]:
    items: list[str] = []
    if isinstance(raw_topics, str):
        parts = [raw_topics]
    elif isinstance(raw_topics, (list, tuple)):
        parts = [str(p) for p in raw_topics]
    else:
        parts = []
    for raw in (*fallback, *parts):
        topic = str(raw or "").strip().lower()
        if topic and topic != DEFAULT_TOPIC and topic not in items:
            items.append(topic)
    if not items:
        return (DEFAULT_TOPIC,)
    return tuple(items)


def _union_topics(topic_lists: Sequence[Sequence[str]]) -> tuple[str, ...]:
    merged: list[str] = []
    for seq in topic_lists:
        for raw in seq:
            topic = str(raw or "").strip().lower()
            if topic and topic != DEFAULT_TOPIC and topic not in merged:
                merged.append(topic)
    if not merged:
        return (DEFAULT_TOPIC,)
    return tuple(merged)


def deterministic_merged_id(sources: Sequence[str], *, dst_level: int = 1) -> str:
    """Derive a repeatable summary ID from ordered source chunk slugs and target level."""
    payload = f"B{dst_level}|" + "|".join(str(s) for s in sources)
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:_HASH_LEN]
    return f"sem:b{dst_level}:{digest}"


def _extract_json_object(raw_text: str) -> dict[str, Any]:
    text = (raw_text or "").strip()
    if not text:
        raise ValueError("Empty semantic compression response")
    candidates: list[str] = [m.group(1).strip() for m in _FENCE_RE.finditer(text)]
    candidates.append(text)
    for cand in candidates:
        start = cand.find("{")
        end = cand.rfind("}")
        if start == -1 or end <= start:
            continue
        try:
            data = json.loads(cand[start : end + 1])
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            return data
    raise ValueError("Semantic compression response does not contain a valid JSON object")


def _scope_and_dst_bucket(buckets: Sequence[int]) -> tuple[str, int] | None:
    b_min = min(buckets)
    b_max = max(buckets)
    if b_max - b_min > 1:
        return None
    if b_max > b_min:
        return f"B{b_max}|B{b_min}", min(MAX_BUCKET_LEVEL, b_max)
    dst = 1 if b_min == 0 else min(MAX_BUCKET_LEVEL, b_min)
    return f"B{b_min}", dst


def _is_contiguous(indices: Sequence[int]) -> bool:
    if not indices:
        return False
    return list(indices) == list(range(indices[0], indices[0] + len(indices)))


def _is_monotonic(buckets: Sequence[int]) -> bool:
    return all(buckets[i] >= buckets[i + 1] for i in range(len(buckets) - 1))


def _protected_slugs(
    chunks: Sequence[ChunkItem],
    levels: Mapping[str, int],
    *,
    protected_tail_count: int = 2,
) -> set[str]:
    protected: set[str] = set()
    b0_items = [c for c in chunks if c.bucket == 0]
    tail_slugs = {c.slug for c in b0_items[-protected_tail_count:]} if protected_tail_count > 0 else set()
    for c in chunks:
        if (
            c.pinned
            or c.protected
            or c.role in PROTECTED_ROLES
            or c.ref_count > 1
            or c.slug in tail_slugs
            or levels.get(c.slug, DEFAULT_UTILITY_LEVEL) >= HARD_PROTECT_LEVEL
        ):
            protected.add(c.slug)
    return protected


def _block_is_valid_for_chunks(
    block: CompressedBlock,
    by_slug: Mapping[str, ChunkItem],
    ranks: Mapping[str, ChunkRank],
) -> bool:
    if not block.sources or not block.text.strip():
        return False
    if len(block.sources) != len(block.source_hashes):
        return False
    items: list[ChunkItem] = []
    for slug, expected_hash in zip(block.sources, block.source_hashes):
        item = by_slug.get(slug)
        if item is None or item.content_hash() != expected_hash:
            return False
        items.append(item)
    if not _is_contiguous([i.index for i in items]):
        return False
    scope_dst = _scope_and_dst_bucket([i.bucket for i in items])
    if scope_dst is None:
        return False
    # Re-check topic cap against current chunk topics and pool ranks.
    topic_lists: list[Sequence[str]] = []
    for item in items:
        rank = ranks.get(item.slug)
        combined = _union_topics([item.topics, rank.topics if rank else ()])
        topic_lists.append(combined)
    union_topics = _union_topics(topic_lists)
    return len(union_topics) <= MAX_BLOCK_TOPICS


def _simulate_line(
    chunks: Sequence[ChunkItem],
    applied_blocks: Sequence[CompressedBlock],
) -> tuple[tuple[str, ...], tuple[int, ...]]:
    by_first: dict[str, CompressedBlock] = {b.sources[0]: b for b in applied_blocks}
    covered: set[str] = set()
    for b in applied_blocks:
        covered.update(b.sources)
    line: list[str] = []
    buckets: list[int] = []
    for c in chunks:
        if c.slug in by_first:
            blk = by_first[c.slug]
            line.append(blk.slug)
            buckets.append(blk.dst_bucket)
        elif c.slug not in covered:
            line.append(c.slug)
            buckets.append(c.bucket)
    return tuple(line), tuple(buckets)


def _greedy_non_overlapping_savings(
    candidates: Sequence[CompressedBlock],
    by_slug: Mapping[str, ChunkItem],
) -> int:
    used: set[str] = set()
    savings = 0
    ordered = sorted(
        candidates,
        key=lambda b: sum(by_slug[s].tokens for s in b.sources) - b.tokens,
        reverse=True,
    )
    for b in ordered:
        src_tok = sum(by_slug[s].tokens for s in b.sources)
        if b.tokens >= src_tok or any(s in used for s in b.sources):
            continue
        savings += src_tok - b.tokens
        used.update(b.sources)
    return savings


@dataclass(frozen=True)
class SemanticPool:
    """Cached reserve of rankings and candidate replacements per bucket and boundary."""

    session_id: str
    chunks: dict[str, ChunkRank]
    scores: dict[str, float]
    blocks: tuple[CompressedBlock, ...]
    model_line: tuple[str, ...] = ()
    distant_links: tuple[tuple[str, str], ...] = ()
    created_at: str = ""

    def valid_blocks(self, current_chunks: Sequence[ChunkItem]) -> tuple[CompressedBlock, ...]:
        """Return only blocks whose sources still exist contiguously with matching hashes and <=2 topics."""
        by_slug = {c.slug: c for c in current_chunks}
        return tuple(b for b in self.blocks if _block_is_valid_for_chunks(b, by_slug, self.chunks))

    def blocks_by_scope(self, current_chunks: Sequence[ChunkItem]) -> dict[str, tuple[CompressedBlock, ...]]:
        """Group valid replacement blocks by bucket and boundary scope in B3..B0 order."""
        grouped: dict[str, list[CompressedBlock]] = {s: [] for s in VALID_SCOPES}
        for b in self.valid_blocks(current_chunks):
            grouped.setdefault(b.scope, []).append(b)
        return {k: tuple(v) for k, v in grouped.items() if v}

    def potential_savings(self, current_chunks: Sequence[ChunkItem]) -> int:
        """Maximum non-overlapping token savings currently available in the pool."""
        by_slug = {c.slug: c for c in current_chunks}
        levels = {slug: rank.level for slug, rank in self.chunks.items()}
        protected = _protected_slugs(current_chunks, levels)
        usable = [
            b
            for b in self.valid_blocks(current_chunks)
            if not any(s in protected for s in b.sources)
        ]
        return _greedy_non_overlapping_savings(usable, by_slug)

    def can_cover_deficit(self, current_chunks: Sequence[ChunkItem], *, target_tokens: int) -> bool:
        """Return True if valid pool replacements can meet or cover the token deficit."""
        total = sum(c.tokens for c in current_chunks)
        deficit = total - target_tokens
        if deficit <= 0:
            return True
        return self.potential_savings(current_chunks) >= deficit

    def consume(self, applied_slugs: AbstractSet[str]) -> "SemanticPool":
        """Drop blocks overlapping applied source slugs, keeping the rest for later turns."""
        if not applied_slugs:
            return self
        remaining = tuple(b for b in self.blocks if not any(s in applied_slugs for s in b.sources))
        return SemanticPool(
            session_id=self.session_id,
            chunks=dict(self.chunks),
            scores=dict(self.scores),
            blocks=remaining,
            model_line=self.model_line,
            distant_links=self.distant_links,
            created_at=self.created_at,
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize pool into a JSON-compatible dictionary."""
        return {
            "session_id": self.session_id,
            "created_at": self.created_at,
            "chunks": {
                slug: {
                    "slug": r.slug,
                    "level": r.level,
                    "topics": list(r.topics),
                    "links": list(r.links),
                    "reason": r.reason,
                    "missing": r.missing,
                }
                for slug, r in self.chunks.items()
            },
            "scores": dict(self.scores),
            "blocks": [
                {
                    "slug": b.slug,
                    "sources": list(b.sources),
                    "source_hashes": list(b.source_hashes),
                    "level": b.level,
                    "text": b.text,
                    "tokens": b.tokens,
                    "scope": b.scope,
                    "dst_bucket": b.dst_bucket,
                    "merged_id": b.merged_id,
                    "topics": list(b.topics),
                    "in_model_line": b.in_model_line,
                    "reason": b.reason,
                }
                for b in self.blocks
            ],
            "model_line": list(self.model_line),
            "distant_links": [list(pair) for pair in self.distant_links],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "SemanticPool":
        """Deserialize pool from a JSON-compatible dictionary."""
        chunks = {
            slug: ChunkRank(
                slug=str(v["slug"]),
                level=_clamp_level(v.get("level")),
                topics=_clean_topics(v.get("topics")),
                links=tuple(str(x) for x in v.get("links") or ()),
                reason=str(v.get("reason") or ""),
                missing=bool(v.get("missing", False)),
            )
            for slug, v in (data.get("chunks") or {}).items()
        }
        blocks = tuple(
            CompressedBlock(
                slug=str(b["slug"]),
                sources=tuple(str(s) for s in b["sources"]),
                source_hashes=tuple(str(h) for h in b["source_hashes"]),
                level=_clamp_level(b.get("level")),
                text=str(b["text"]),
                tokens=int(b["tokens"]),
                scope=str(b["scope"]),
                dst_bucket=int(b["dst_bucket"]),
                merged_id=str(b["merged_id"]),
                topics=_clean_topics(b.get("topics")),
                in_model_line=bool(b.get("in_model_line", False)),
                reason=str(b.get("reason") or ""),
            )
            for b in (data.get("blocks") or ())
        )
        return cls(
            session_id=str(data.get("session_id") or ""),
            chunks=chunks,
            scores={str(k): float(v) for k, v in (data.get("scores") or {}).items()},
            blocks=blocks,
            model_line=tuple(str(s) for s in (data.get("model_line") or ())),
            distant_links=tuple((str(a), str(b)) for a, b in (data.get("distant_links") or ())),
            created_at=str(data.get("created_at") or ""),
        )


def build_tail_analysis_message(
    chunks: Sequence[ChunkItem],
    *,
    token_budget: int,
    target_tokens: int,
) -> dict[str, str]:
    """Build the ephemeral tail user prompt appended below KV-BREAK (never stored in 4_thread).

    Uses compact tolerant XML tags (``<ranks>``, ``<blocks>``, optional ``<line>``)
    and strictly real chunk slugs (never 1..N numeric aliases).
    """
    lines = [
        "[SEMANTIC_COMPRESSION_TEMP]",
        "Проанализируй текущий снимок контекста (только видимые чанки ниже).",
        f"Бюджет: {token_budget} ток., цель: <= {target_tokens} ток.",
        "",
        "Отвечай компактным XML БЕЗ JSON, используя ТОЛЬКО ТОЧНЫЕ реальные slug из списка ниже (никаких номеров 1..N):",
        "",
        "<ranks>",
        '<!-- обязательно для каждого slug: level="0..4"; topics/links/group опциональны -->',
        "<!-- шкала 0..4: 0=шум/дубль, 1=эпизод, 2=рабочий, 3=важное решение/факт, 4=фундамент (не трогать) -->",
        '<r slug="seed-1" level="4" topics="auth" links="seed-7"/>',
        '<r slug="seed-2" level="2" topics="auth,ui" group="C1"/>',
        '<r slug="seed-3" level="0" topics="misc" group="C2"/>',
        '<r slug="seed-4" level="0" topics="misc" group="C2"/>',
        "</ranks>",
        "",
        "<blocks>",
        "<!-- запас сжатых блоков ДЛЯ КАЖДОГО бакета (B0..B3) И соседних стыков (B3|B2, B2|B1, B1|B0) -->",
        f"<!-- правила: строго n ПОДРЯД идущих линейно во времени slug; не более {MAX_BLOCK_TOPICS} разных тем в блоке; -->",
        "<!-- B3|B1 запрещён; старая сводка с 2 темами допустима только с одной из них; текст короче суммы исходников. -->",
        '<!-- sources берутся из group="C<k>" в <ranks> либо задаются явно: sources="slug1,slug2" -->',
        '<block id="C2" level="1" topics="misc">',
        "Сжатый текст блока C2 (любые кавычки, таблицы, код, & и < допустимы).",
        "</block>",
        "</blocks>",
        "",
        "<!-- опционально (можно пропустить): оптимальная линия из реальных slug и C<k> -->",
        "<line>seed-1, seed-2, C2, seed-5</line>",
        "",
        "Запрещено: придумывать slug, заменять их номерами, удалять чанки, решать про БД/хранилище.",
        "",
        "Снимок чанков (от старых к свежим):",
    ]
    prev_bucket: int | None = None
    for c in chunks:
        if prev_bucket is not None and c.bucket != prev_bucket:
            lines.append(f"--- граница B{prev_bucket} | B{c.bucket} ---")
        prev_bucket = c.bucket
        flags: list[str] = []
        if c.pinned:
            flags.append("PIN")
        if c.ref_count > 1:
            flags.append(f"REF={c.ref_count}")
        if c.protected or c.role in PROTECTED_ROLES:
            flags.append("PROTECTED")
        if c.topics:
            flags.append("topics=" + ",".join(c.topics))
        meta = (" [" + " ".join(flags) + "]") if flags else ""
        preview = (c.text or "").replace("\n", " ").strip()[:240]
        lines.append(f"- {c.slug} | B{c.bucket} | {c.role} | {c.tokens}t{meta}: {preview}")
    return {"role": "user", "content": "\n".join(lines)}


def _normalize_scores(
    chunks: Sequence[ChunkItem],
    ranks: Mapping[str, ChunkRank],
    links: Sequence[tuple[str, str]],
) -> dict[str, float]:
    """Calibrate 0..4 weights inside each (bucket, primary_topic) and apply 1-pass link boost."""
    groups: dict[tuple[int, str], list[ChunkItem]] = {}
    for c in chunks:
        primary = ranks[c.slug].topics[0] if ranks[c.slug].topics else DEFAULT_TOPIC
        groups.setdefault((c.bucket, primary), []).append(c)

    scores: dict[str, float] = {}
    for group in groups.values():
        raw_vals = [UTILITY_LEVEL_WEIGHTS[ranks[c.slug].level] for c in group]
        lo, hi = min(raw_vals), max(raw_vals)
        span = hi - lo
        for c, raw in zip(group, raw_vals):
            level = ranks[c.slug].level
            if level == UTILITY_LEVEL_MIN:
                scores[c.slug] = 0.0
            elif level == UTILITY_LEVEL_MAX:
                scores[c.slug] = 1.0
            elif span > 1e-9:
                local = (raw - lo) / span
                scores[c.slug] = round(0.75 * raw + 0.25 * local, 4)
            else:
                scores[c.slug] = raw

    boosted = dict(scores)
    for src, dst in links:
        if src in scores and dst in scores:
            candidate = round(scores[src] * BACKLINK_DECAY, 4)
            if candidate > boosted[dst]:
                boosted[dst] = candidate
    return boosted


def _audit_calibration(
    chunks: Sequence[ChunkItem],
    ranks: Mapping[str, ChunkRank],
    *,
    missing_slugs: Sequence[str],
    hallucinated_slugs: Sequence[str],
    model_line: Sequence[str],
    blocks_by_slug: Mapping[str, CompressedBlock],
    rejected_blocks: int,
) -> CalibrationAudit:
    histogram = {lvl: 0 for lvl in range(UTILITY_LEVEL_MIN, UTILITY_LEVEL_MAX + 1)}
    for c in chunks:
        histogram[ranks[c.slug].level] += 1

    warnings: list[str] = []
    n = len(chunks)
    if n >= CALIBRATION_MIN_ITEMS:
        non_zero_levels = [lvl for lvl, cnt in histogram.items() if cnt > 0]
        if len(non_zero_levels) == 1:
            warnings.append(f"collapsed_scale: all {n} chunks at level {non_zero_levels[0]}")
        elif (histogram[3] + histogram[4]) / n >= CALIBRATION_SKEW_RATIO:
            warnings.append("inflated_scores: >=80% chunks rated level 3 or 4")
        elif (histogram[0] + histogram[1]) / n >= CALIBRATION_SKEW_RATIO:
            warnings.append("deflated_scores: >=80% chunks rated level 0 or 1")

    if n > 0 and len(missing_slugs) / n > CALIBRATION_MAX_MISSING_RATIO:
        warnings.append(f"high_missing_ratio: {len(missing_slugs)}/{n} slugs omitted")
    if hallucinated_slugs:
        warnings.append(f"hallucinated_slugs: {len(hallucinated_slugs)}")

    original_slugs = {c.slug for c in chunks}
    seen_counts: dict[str, int] = {s: 0 for s in original_slugs}
    for token in model_line:
        if token in seen_counts:
            seen_counts[token] += 1
        elif token in blocks_by_slug:
            for src in blocks_by_slug[token].sources:
                if src in seen_counts:
                    seen_counts[src] += 1
    line_missing: tuple[str, ...] = ()
    line_dups: tuple[str, ...] = ()
    if model_line:
        line_missing = tuple(s for s, cnt in seen_counts.items() if cnt == 0)
        line_dups = tuple(s for s, cnt in seen_counts.items() if cnt > 1)
        if line_missing:
            warnings.append(f"line_missing_slugs: {len(line_missing)}")
        if line_dups:
            warnings.append(f"line_duplicate_slugs: {len(line_dups)}")
    if rejected_blocks:
        warnings.append(f"rejected_blocks: {rejected_blocks}")

    return CalibrationAudit(
        ok=not warnings,
        warnings=tuple(warnings),
        level_histogram=histogram,
        missing_slugs=tuple(missing_slugs),
        hallucinated_slugs=tuple(hallucinated_slugs),
        line_missing_slugs=line_missing,
        line_duplicate_slugs=line_dups,
        rejected_blocks=rejected_blocks,
    )


def _resolve_slug(
    raw: Any,
    chunks: Sequence[ChunkItem],
    by_slug: Mapping[str, ChunkItem],
) -> str | None:
    """Strictly resolve an exact real chunk slug (never accepts 1..N numeric aliases)."""
    del chunks
    tok = str(raw or "").strip().strip("[]").lstrip("#").strip()
    if not tok:
        return None
    if tok in by_slug:
        return tok
    return None


def _expand_sources(
    raw: Any,
    chunks: Sequence[ChunkItem],
    by_slug: Mapping[str, ChunkItem],
) -> tuple[str, ...] | None:
    if isinstance(raw, (list, tuple)):
        if len(raw) == 1 and isinstance(raw[0], str) and _SLUG_RANGE_RE.match(raw[0]):
            return _expand_sources(raw[0], chunks, by_slug)
        resolved: list[str] = []
        for item in raw:
            slug = _resolve_slug(item, chunks, by_slug)
            if slug is None:
                return None
            resolved.append(slug)
        return tuple(resolved) if resolved else None
    text = str(raw or "").strip()
    if not text:
        return None
    match = _SLUG_RANGE_RE.match(text)
    if match:
        left_slug = _resolve_slug(match.group(1), chunks, by_slug)
        right_slug = _resolve_slug(match.group(2), chunks, by_slug)
        if left_slug is None or right_slug is None:
            return None
        left_i, right_i = by_slug[left_slug].index, by_slug[right_slug].index
        if right_i < left_i:
            return None
        return tuple(c.slug for c in chunks if left_i <= c.index <= right_i)
    parts = [p.strip() for p in re.split(r"[,\s]+", text) if p.strip()]
    resolved_parts: list[str] = []
    for p in parts:
        slug = _resolve_slug(p, chunks, by_slug)
        if slug is None:
            return None
        resolved_parts.append(slug)
    return tuple(resolved_parts) if resolved_parts else None


def _parse_block_header(
    line: str,
    by_slug: Mapping[str, ChunkItem],
    ranked_groups: Mapping[str, list[str]],
) -> dict[str, Any] | None:
    if "|" not in line:
        return None
    parts = [p.strip() for p in line.split("|")]
    b_slug = parts[0]
    if not b_slug or b_slug in by_slug or not _BLOCK_ID_RE.match(b_slug):
        return None
    if len(parts) >= 3 and _LEVEL_STR_RE.match(parts[2]) and not _LEVEL_STR_RE.match(parts[1]):
        extra = ",".join(parts[3:])
        topics = [t.strip() for t in re.split(r"[,;]+", extra) if t.strip()] if extra else []
        return {
            "slug": b_slug,
            "sources": parts[1],
            "level": _parse_level_token(parts[2]),
            "topics": topics,
            "text": "",
        }
    if len(parts) >= 2 and _LEVEL_STR_RE.match(parts[1]):
        extra = ",".join(parts[2:])
        topics = [t.strip() for t in re.split(r"[,;]+", extra) if t.strip()] if extra else []
        return {
            "slug": b_slug,
            "sources": list(ranked_groups.get(b_slug) or ()),
            "level": _parse_level_token(parts[1]),
            "topics": topics,
            "text": "",
        }
    return None


def _parse_level_token(raw: str) -> int:
    tok = (raw or "").strip()
    if "." in tok:
        try:
            val = float(tok)
        except ValueError:
            return DEFAULT_UTILITY_LEVEL
        if 0.0 <= val <= 1.0:
            return _level_from_score(val)
        return _clamp_level(val)
    return _clamp_level(tok)


def _extract_plain_sections(raw_text: str) -> dict[str, list[str]] | None:
    sections: dict[str, list[str]] = {}
    current: str | None = None
    for line in (raw_text or "").splitlines():
        m = _SECTION_RE.match(line)
        if m:
            current = m.group(1).upper()
            sections.setdefault(current, [])
            continue
        if current is not None:
            sections[current].append(line)
    if "RANKS" in sections or "BLOCKS" in sections:
        return sections
    return None


def _plain_to_raw_dict(
    sections: Mapping[str, list[str]],
    chunks: Sequence[ChunkItem],
    by_slug: Mapping[str, ChunkItem],
) -> dict[str, Any]:
    raw_chunks: list[dict[str, Any]] = []
    ranked_groups: dict[str, list[str]] = {}
    for line in sections.get("RANKS", ()):
        s = line.strip()
        if not s or s.startswith("#") or "|" not in s:
            continue
        parts = [p.strip() for p in s.split("|")]
        if len(parts) < 2:
            continue
        slug_tok = parts[0]
        level = _parse_level_token(parts[1])
        topics: list[str] = []
        links: list[str] = []
        group_tags: list[str] = []
        for extra in parts[2:]:
            if not extra:
                continue
            if "->" in extra:
                after = extra.split("->", 1)[1]
                for item in re.split(r"[,\s]+", after):
                    if item.strip():
                        links.append(item.strip())
            elif extra.startswith("="):
                for tag in re.split(r"[,\s]+", extra):
                    g = tag.strip().lstrip("=").strip()
                    if g:
                        group_tags.append(g)
            else:
                for t in re.split(r"[,;]+", extra):
                    if t.strip():
                        topics.append(t.strip())
        resolved_slug = _resolve_slug(slug_tok, chunks, by_slug)
        if resolved_slug is not None:
            for g in group_tags:
                bucket = ranked_groups.setdefault(g, [])
                if resolved_slug not in bucket:
                    bucket.append(resolved_slug)
        raw_chunks.append({
            "slug": slug_tok,
            "level": level,
            "topics": topics,
            "links": links,
        })

    raw_blocks: list[dict[str, Any]] = []
    cur_header: dict[str, Any] | None = None
    cur_lines: list[str] = []

    def _flush_block() -> None:
        nonlocal cur_header, cur_lines
        if cur_header is not None:
            cur_header["text"] = "\n".join(cur_lines).strip()
            raw_blocks.append(cur_header)
        cur_header = None
        cur_lines = []

    for line in sections.get("BLOCKS", ()):
        stripped = line.strip()
        if cur_header is None and (not stripped or stripped.startswith("#")):
            continue
        header = _parse_block_header(line, by_slug, ranked_groups)
        if header is not None:
            _flush_block()
            cur_header = header
            cur_lines = []
        elif cur_header is not None:
            if stripped.startswith("#") and not cur_lines:
                continue
            cur_lines.append(line.rstrip())
    _flush_block()

    raw_line: list[str] = []
    for line in sections.get("LINE", ()):
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        for tok in re.split(r"[,\s]+", s):
            t = tok.strip()
            if not t:
                continue
            resolved = _resolve_slug(t, chunks, by_slug)
            raw_line.append(resolved if resolved is not None else t)

    return {"chunks": raw_chunks, "new_blocks": raw_blocks, "line": raw_line}


def _parse_xml_attrs(attr_str: str) -> dict[str, str]:
    return {m.group(1).lower(): (m.group(2) if m.group(2) is not None else m.group(3) or "").strip() for m in _XML_ATTR_RE.finditer(attr_str or "")}


def _extract_xml_to_raw_dict(
    raw_text: str,
    chunks: Sequence[ChunkItem],
    by_slug: Mapping[str, ChunkItem],
) -> dict[str, Any]:
    """Tolerant regex parser for <ranks>/<blocks>/<line> (handles unescaped &, <, and truncated tails)."""
    raw_chunks: list[dict[str, Any]] = []
    ranked_groups: dict[str, list[str]] = {}

    for m in _XML_R_RE.finditer(raw_text or ""):
        attrs = _parse_xml_attrs(m.group(1))
        slug_tok = attrs.get("slug") or attrs.get("id") or ""
        if not slug_tok:
            continue
        if "level" in attrs:
            level = _parse_level_token(attrs["level"])
        elif "score" in attrs:
            level = _level_from_score(attrs["score"])
        else:
            level = DEFAULT_UTILITY_LEVEL
        t_raw = attrs.get("topics") or attrs.get("topic") or ""
        topics = [t.strip() for t in re.split(r"[,;\s]+", t_raw) if t.strip()] if t_raw else []
        l_raw = attrs.get("links") or attrs.get("link") or ""
        links = [x.strip() for x in re.split(r"[,;\s]+", l_raw) if x.strip()] if l_raw else []
        g_raw = attrs.get("group") or attrs.get("groups") or ""
        group_tags = [g.strip().lstrip("=") for g in re.split(r"[,;\s]+", g_raw) if g.strip()] if g_raw else []
        resolved_slug = _resolve_slug(slug_tok, chunks, by_slug)
        if resolved_slug is not None:
            for g in group_tags:
                bucket = ranked_groups.setdefault(g, [])
                if resolved_slug not in bucket:
                    bucket.append(resolved_slug)
        raw_chunks.append({
            "slug": slug_tok,
            "level": level,
            "topics": topics,
            "links": links,
            "reason": attrs.get("reason") or "",
        })

    raw_blocks: list[dict[str, Any]] = []
    for m in _XML_BLOCK_RE.finditer(raw_text or ""):
        attrs = _parse_xml_attrs(m.group(1))
        b_slug = attrs.get("id") or attrs.get("slug") or ""
        body = (m.group(2) or "").strip()
        explicit_src = attrs.get("sources") or attrs.get("source") or ""
        sources: Any = explicit_src if explicit_src else list(ranked_groups.get(b_slug) or ())
        if "level" in attrs:
            level = _parse_level_token(attrs["level"])
        elif "score" in attrs:
            level = _level_from_score(attrs["score"])
        else:
            level = None
        t_raw = attrs.get("topics") or attrs.get("topic") or ""
        topics = [t.strip() for t in re.split(r"[,;\s]+", t_raw) if t.strip()] if t_raw else []
        raw_blocks.append({
            "slug": b_slug,
            "sources": sources,
            "level": level,
            "topics": topics,
            "text": body,
            "reason": attrs.get("reason") or "",
        })

    raw_line: list[str] = []
    lm = _XML_LINE_RE.search(raw_text or "")
    if lm:
        for tok in re.split(r"[,;\s]+", lm.group(1) or ""):
            t = tok.strip()
            if not t:
                continue
            resolved = _resolve_slug(t, chunks, by_slug)
            raw_line.append(resolved if resolved is not None else t)

    return {"chunks": raw_chunks, "new_blocks": raw_blocks, "line": raw_line}


def parse_and_build_pool(
    raw_text: str,
    chunks: Sequence[ChunkItem],
    *,
    session_id: str = "",
    created_at: str = "",
) -> tuple[SemanticPool, CalibrationAudit]:
    """Parse XML <ranks>/<blocks>/<line> (or [RANKS] / JSON fallback) into a validated SemanticPool."""
    by_slug = {c.slug: c for c in chunks}
    if _XML_DETECT_RE.search(raw_text or ""):
        data = _extract_xml_to_raw_dict(raw_text, chunks, by_slug)
    else:
        sections = _extract_plain_sections(raw_text)
        if sections is not None:
            data = _plain_to_raw_dict(sections, chunks, by_slug)
        else:
            data = _extract_json_object(raw_text)

    hallucinated: list[str] = []
    ranks: dict[str, ChunkRank] = {}
    all_links: list[tuple[str, str]] = []
    distant_links: list[tuple[str, str]] = []

    raw_chunks = data.get("chunks")
    if isinstance(raw_chunks, list):
        for entry in raw_chunks:
            if not isinstance(entry, Mapping):
                continue
            raw_id = entry.get("slug") if "slug" in entry else entry.get("id")
            slug = _resolve_slug(raw_id, chunks, by_slug)
            if slug is None:
                if str(raw_id or "").strip():
                    hallucinated.append(str(raw_id).strip())
                continue
            if "level" in entry and entry["level"] is not None:
                level = _clamp_level(entry["level"])
            elif "utility_level" in entry and entry["utility_level"] is not None:
                level = _clamp_level(entry["utility_level"])
            elif "score" in entry and entry["score"] is not None:
                level = _level_from_score(entry["score"])
            else:
                level = DEFAULT_UTILITY_LEVEL

            raw_t = entry.get("topics") if "topics" in entry else entry.get("topic")
            topics = _clean_topics(raw_t, fallback=by_slug[slug].topics)
            valid_links: list[str] = []
            for target in entry.get("links") or ():
                dst = _resolve_slug(target, chunks, by_slug)
                if dst is None or dst == slug:
                    continue
                if dst not in valid_links:
                    valid_links.append(dst)
                    all_links.append((slug, dst))
                    if abs(by_slug[slug].index - by_slug[dst].index) > 1:
                        distant_links.append((slug, dst))
            ranks[slug] = ChunkRank(
                slug=slug,
                level=level,
                topics=topics,
                links=tuple(valid_links),
                reason=str(entry.get("reason") or ""),
                missing=False,
            )

    missing_slugs: list[str] = []
    for c in chunks:
        if c.slug not in ranks:
            missing_slugs.append(c.slug)
            ranks[c.slug] = ChunkRank(
                slug=c.slug,
                level=DEFAULT_UTILITY_LEVEL,
                topics=_clean_topics(c.topics),
                links=(),
                reason="",
                missing=True,
            )

    raw_line_tokens = [str(s).strip() for s in (data.get("line") or ()) if str(s or "").strip()]
    model_line = tuple(
        (_resolve_slug(s, chunks, by_slug) or s) for s in raw_line_tokens
    )
    model_line_set = set(model_line)

    parsed_blocks: list[CompressedBlock] = []
    seen_block_slugs: set[str] = set()
    rejected_blocks = 0
    for entry in data.get("new_blocks") or ():
        if not isinstance(entry, Mapping):
            rejected_blocks += 1
            continue
        b_slug = str(entry.get("slug") or "").strip()
        text = str(entry.get("text") or "").strip()
        sources = _expand_sources(entry.get("sources"), chunks, by_slug)
        if (
            not b_slug
            or b_slug in by_slug
            or b_slug in seen_block_slugs
            or not text
            or not sources
            or len(set(sources)) != len(sources)
        ):
            rejected_blocks += 1
            continue
        src_items = [by_slug[s] for s in sources]
        if not _is_contiguous([i.index for i in src_items]):
            rejected_blocks += 1
            continue
        scope_dst = _scope_and_dst_bucket([i.bucket for i in src_items])
        if scope_dst is None:
            rejected_blocks += 1
            continue
        topic_lists = [_union_topics([i.topics, ranks[i.slug].topics]) for i in src_items]
        union_topics = _union_topics(topic_lists)
        if len(union_topics) > MAX_BLOCK_TOPICS:
            rejected_blocks += 1
            continue
        tokens = _estimate_tokens(text)
        source_tokens = sum(i.tokens for i in src_items)
        if tokens >= source_tokens:
            rejected_blocks += 1
            continue
        if "level" in entry and entry["level"] is not None:
            level = _clamp_level(entry["level"])
        elif "score" in entry and entry["score"] is not None:
            level = _level_from_score(entry["score"])
        else:
            level = max(ranks[s].level for s in sources)
        scope, dst_bucket = scope_dst
        seen_block_slugs.add(b_slug)
        parsed_blocks.append(
            CompressedBlock(
                slug=b_slug,
                sources=sources,
                source_hashes=tuple(i.content_hash() for i in src_items),
                level=level,
                text=text,
                tokens=tokens,
                scope=scope,
                dst_bucket=dst_bucket,
                merged_id=deterministic_merged_id(sources, dst_level=dst_bucket),
                topics=union_topics,
                in_model_line=(b_slug in model_line_set),
                reason=str(entry.get("reason") or ""),
            )
        )

    scores = _normalize_scores(chunks, ranks, all_links)
    blocks_by_slug = {b.slug: b for b in parsed_blocks}
    audit = _audit_calibration(
        chunks,
        ranks,
        missing_slugs=missing_slugs,
        hallucinated_slugs=hallucinated,
        model_line=model_line,
        blocks_by_slug=blocks_by_slug,
        rejected_blocks=rejected_blocks,
    )
    pool = SemanticPool(
        session_id=session_id,
        chunks=ranks,
        scores=scores,
        blocks=tuple(parsed_blocks),
        model_line=model_line,
        distant_links=tuple(distant_links),
        created_at=created_at,
    )
    return pool, audit


def _efficiency(utility: float, tokens: int) -> float:
    return round(utility / max(1, tokens), 6)


def select_from_pool(
    pool: SemanticPool,
    chunks: Sequence[ChunkItem],
    *,
    token_budget: int,
    target_tokens: int,
    protected_tail_count: int = 2,
    bucket_floor_upper: int = PROTECTED_FLOOR_UPPER,
) -> tuple[PackingResult, SemanticPool]:
    """Lazily substitute the minimum non-overlapping valid pool blocks needed to hit target_tokens."""
    del token_budget  # kept in signature for explicit caller contract
    by_slug = {c.slug: c for c in chunks}
    levels = {
        c.slug: (pool.chunks[c.slug].level if c.slug in pool.chunks else DEFAULT_UTILITY_LEVEL)
        for c in chunks
    }
    protected = _protected_slugs(chunks, levels, protected_tail_count=protected_tail_count)
    scores = {
        c.slug: pool.scores.get(c.slug, UTILITY_LEVEL_WEIGHTS[levels[c.slug]])
        for c in chunks
    }
    tokens_before = sum(c.tokens for c in chunks)
    utility_before = round(sum(scores[c.slug] for c in chunks), 4)
    eff_before = _efficiency(utility_before, tokens_before)

    if tokens_before <= target_tokens:
        line = tuple(c.slug for c in chunks)
        line_buckets = tuple(c.bucket for c in chunks)
        res = PackingResult(
            line=line,
            line_buckets=line_buckets,
            kept=line,
            applied=(),
            tokens_before=tokens_before,
            tokens_after=tokens_before,
            utility_before=utility_before,
            utility_after=utility_before,
            utility_loss_ratio=0.0,
            efficiency_before=eff_before,
            efficiency_after=eff_before,
            within_budget=True,
        )
        return res, pool

    n_chunks = max(1, len(chunks))
    ranked_candidates: list[tuple[float, CompressedBlock]] = []
    for block in pool.valid_blocks(chunks):
        if any(s in protected for s in block.sources):
            continue
        if len(block.topics) > MAX_BLOCK_TOPICS:
            continue
        src_items = [by_slug[s] for s in block.sources]
        if any(i.bucket >= 2 and block.level < bucket_floor_upper and levels[i.slug] >= bucket_floor_upper for i in src_items):
            continue
        src_tokens = sum(i.tokens for i in src_items)
        if block.tokens >= src_tokens:
            continue
        src_util = sum(scores[s] for s in block.sources)
        blk_util = min(src_util, UTILITY_LEVEL_WEIGHTS[block.level] * len(block.sources)) if src_util > 0 else 0.0
        gain = (blk_util / max(1, block.tokens)) - (src_util / max(1, src_tokens))
        top_pos_ratio = 1.0 - (src_items[0].index / n_chunks)
        bonus = LINE_PREFERENCE_BONUS if block.in_model_line else 0.0
        priority = gain + bonus - KV_TOP_PENALTY * top_pos_ratio
        ranked_candidates.append((priority, block))

    ranked_candidates.sort(key=lambda pair: (pair[0], -by_slug[pair[1].sources[0]].index), reverse=True)

    applied: list[CompressedBlock] = []
    used_sources: set[str] = set()
    cur_tokens = tokens_before
    cur_utility = utility_before

    for _priority, block in ranked_candidates:
        if cur_tokens <= target_tokens:
            break
        if any(s in used_sources for s in block.sources):
            continue
        src_tokens = sum(by_slug[s].tokens for s in block.sources)
        src_util = sum(scores[s] for s in block.sources)
        blk_util = min(src_util, UTILITY_LEVEL_WEIGHTS[block.level] * len(block.sources)) if src_util > 0 else 0.0
        new_util = cur_utility - src_util + blk_util
        if utility_before > 0 and (utility_before - new_util) / utility_before > MAX_UTILITY_LOSS_RATIO:
            continue
        trial_applied = [*applied, block]
        _trial_line, trial_buckets = _simulate_line(chunks, trial_applied)
        if not _is_monotonic(trial_buckets):
            continue
        applied.append(block)
        used_sources.update(block.sources)
        cur_tokens -= src_tokens - block.tokens
        cur_utility = new_util

    line, line_buckets = _simulate_line(chunks, applied)
    kept = tuple(c.slug for c in chunks if c.slug not in used_sources)
    cur_utility = round(cur_utility, 4)
    loss_ratio = round(max(0.0, utility_before - cur_utility) / utility_before, 4) if utility_before > 0 else 0.0
    result = PackingResult(
        line=line,
        line_buckets=line_buckets,
        kept=kept,
        applied=tuple(applied),
        tokens_before=tokens_before,
        tokens_after=cur_tokens,
        utility_before=utility_before,
        utility_after=cur_utility,
        utility_loss_ratio=loss_ratio,
        efficiency_before=eff_before,
        efficiency_after=_efficiency(cur_utility, cur_tokens),
        within_budget=(cur_tokens <= target_tokens),
    )
    verify_conservation(result, chunks, protected_slugs=protected)
    return result, pool.consume(used_sources)


def verify_conservation(
    result: PackingResult,
    chunks: Sequence[ChunkItem],
    *,
    protected_slugs: AbstractSet[str] = frozenset(),
) -> None:
    """Assert strict 1-to-1 slug coverage, protection safety, <=2 topics, contiguous sources, and monotonicity."""
    by_slug = {c.slug: c for c in chunks}
    expected = set(by_slug.keys())
    counts: dict[str, int] = {s: 0 for s in expected}

    for slug in result.kept:
        if slug not in expected:
            raise ConservationViolationError(f"Hallucinated kept slug: {slug}")
        counts[slug] += 1

    expected_line_tokens: set[str] = set(result.kept)
    for block in result.applied:
        if not block.sources or not block.text.strip():
            raise ConservationViolationError(f"Invalid empty block: {block.slug}")
        if len(block.topics) > MAX_BLOCK_TOPICS:
            raise ConservationViolationError(
                f"Block {block.slug} exceeds MAX_BLOCK_TOPICS={MAX_BLOCK_TOPICS}: {block.topics}"
            )
        indices: list[int] = []
        for slug in block.sources:
            if slug not in expected:
                raise ConservationViolationError(f"Hallucinated source slug in {block.slug}: {slug}")
            if slug in protected_slugs:
                raise ConservationViolationError(f"Protected slug replaced in {block.slug}: {slug}")
            counts[slug] += 1
            indices.append(by_slug[slug].index)
        if not _is_contiguous(indices):
            raise ConservationViolationError(f"Non-contiguous sources in {block.slug}: {block.sources}")
        expected_line_tokens.add(block.slug)

    missing = [s for s, cnt in counts.items() if cnt == 0]
    dups = [s for s, cnt in counts.items() if cnt > 1]
    if missing:
        raise ConservationViolationError(f"Missing slugs after packing: {missing}")
    if dups:
        raise ConservationViolationError(f"Duplicate slugs after packing: {dups}")
    if set(result.line) != expected_line_tokens:
        raise ConservationViolationError("PackingResult.line does not match kept + applied blocks")
    if len(result.line) != len(result.line_buckets):
        raise ConservationViolationError("PackingResult.line_buckets length mismatch")
    if not _is_monotonic(result.line_buckets):
        raise ConservationViolationError(f"Non-monotonic bucket order after packing: {result.line_buckets}")


def select_fallback_slice(
    pool: SemanticPool,
    chunks: Sequence[ChunkItem],
    *,
    protected_tail_count: int = 2,
    max_slice_len: int = 3,
) -> tuple[ChunkItem, ...]:
    """Pick the best contiguous unprotected slice (2..max_slice_len) for a narrow fallback merge call."""
    levels = {
        c.slug: (pool.chunks[c.slug].level if c.slug in pool.chunks else DEFAULT_UTILITY_LEVEL)
        for c in chunks
    }
    protected = _protected_slugs(chunks, levels, protected_tail_count=protected_tail_count)
    scores = {
        c.slug: pool.scores.get(c.slug, UTILITY_LEVEL_WEIGHTS[levels[c.slug]])
        for c in chunks
    }
    best_key: tuple[float, float, int] | None = None
    best_slice: tuple[ChunkItem, ...] = ()
    n = len(chunks)
    for start in range(n):
        for length in range(2, max_slice_len + 1):
            end = start + length
            if end > n:
                break
            sl = chunks[start:end]
            if any(c.slug in protected for c in sl):
                continue
            scope_dst = _scope_and_dst_bucket([c.bucket for c in sl])
            if scope_dst is None:
                continue
            _scope, dst_bucket = scope_dst
            trial_buckets = [c.bucket for c in chunks[:start]] + [dst_bucket] + [c.bucket for c in chunks[end:]]
            if not _is_monotonic(trial_buckets):
                continue
            topic_lists = [
                _union_topics([c.topics, pool.chunks[c.slug].topics if c.slug in pool.chunks else ()])
                for c in sl
            ]
            if len(_union_topics(topic_lists)) > MAX_BLOCK_TOPICS:
                continue
            avg_score = sum(scores[c.slug] for c in sl) / length
            total_tokens = sum(c.tokens for c in sl)
            # Lowest average utility first, then largest token slice, then lower frame position.
            key = (avg_score, -float(total_tokens), -start)
            if best_key is None or key < best_key:
                best_key = key
                best_slice = tuple(sl)
    return best_slice


def build_narrow_merge_message(
    slice_chunks: Sequence[ChunkItem],
    *,
    block_id: str = "C_FB",
) -> dict[str, str]:
    """Minimal fallback prompt asking the model to compress just 2..3 contiguous chunks."""
    src_tokens = sum(c.tokens for c in slice_chunks)
    target_max = max(1, src_tokens - 1)
    lines = [
        "[SEMANTIC_COMPRESSION_TEMP]",
        f"Сожми эти {len(slice_chunks)} подряд идущих чанка в один короткий блок (строго короче {target_max} ток.).",
        "Сохрани только факты. Верни один XML-блок:",
        f'<block id="{block_id}" level="0..4">',
        "краткий сжатый текст",
        "</block>",
        "",
    ]
    for c in slice_chunks:
        lines.append(f"- {c.slug} | B{c.bucket} | {c.role} | {c.tokens}t: {(c.text or '').strip()}")
    return {"role": "user", "content": "\n".join(lines)}


def parse_narrow_block(
    raw_text: str,
    slice_chunks: Sequence[ChunkItem],
    pool: SemanticPool,
    *,
    block_id: str = "C_FB",
) -> CompressedBlock | None:
    """Parse one narrow fallback block (XML <block> or plain trimmed summary text)."""
    if not slice_chunks:
        return None
    scope_dst = _scope_and_dst_bucket([c.bucket for c in slice_chunks])
    if scope_dst is None:
        return None
    topic_lists = [
        _union_topics([c.topics, pool.chunks[c.slug].topics if c.slug in pool.chunks else ()])
        for c in slice_chunks
    ]
    union_topics = _union_topics(topic_lists)
    if len(union_topics) > MAX_BLOCK_TOPICS:
        return None

    text = ""
    level = max(
        (pool.chunks[c.slug].level if c.slug in pool.chunks else DEFAULT_UTILITY_LEVEL)
        for c in slice_chunks
    )
    m = _XML_BLOCK_RE.search(raw_text or "")
    if m:
        attrs = _parse_xml_attrs(m.group(1))
        text = (m.group(2) or "").strip()
        if "level" in attrs:
            level = _parse_level_token(attrs["level"])
    else:
        text = (raw_text or "").strip()

    if not text:
        return None
    tokens = _estimate_tokens(text)
    if tokens >= sum(c.tokens for c in slice_chunks):
        return None
    scope, dst_bucket = scope_dst
    sources = tuple(c.slug for c in slice_chunks)
    return CompressedBlock(
        slug=block_id,
        sources=sources,
        source_hashes=tuple(c.content_hash() for c in slice_chunks),
        level=level,
        text=text,
        tokens=tokens,
        scope=scope,
        dst_bucket=dst_bucket,
        merged_id=deterministic_merged_id(sources, dst_level=dst_bucket),
        topics=union_topics,
        in_model_line=False,
        reason="narrow_fallback",
    )


def plan_from_pool(
    pool: SemanticPool,
    chunks: Sequence[ChunkItem],
    *,
    token_budget: int,
    target_tokens: int,
    protected_tail_count: int = 2,
    bucket_floor_upper: int = PROTECTED_FLOOR_UPPER,
) -> tuple[PackingResult, SemanticPool]:
    """Run lazy deterministic substitution directly from a cached SemanticPool (0 LLM calls)."""
    return select_from_pool(
        pool,
        chunks,
        token_budget=token_budget,
        target_tokens=target_tokens,
        protected_tail_count=protected_tail_count,
        bucket_floor_upper=bucket_floor_upper,
    )


def plan_from_llm_response(
    raw_text: str,
    chunks: Sequence[ChunkItem],
    *,
    session_id: str = "",
    token_budget: int,
    target_tokens: int,
    protected_tail_count: int = 2,
    bucket_floor_upper: int = PROTECTED_FLOOR_UPPER,
    created_at: str = "",
) -> tuple[PackingResult, CalibrationAudit, SemanticPool]:
    """Parse 3-field LLM response into a SemanticPool, audit calibration, and select lazy substitutions."""
    pool, audit = parse_and_build_pool(raw_text, chunks, session_id=session_id, created_at=created_at)
    result, remaining_pool = select_from_pool(
        pool,
        chunks,
        token_budget=token_budget,
        target_tokens=target_tokens,
        protected_tail_count=protected_tail_count,
        bucket_floor_upper=bucket_floor_upper,
    )
    return result, audit, remaining_pool
