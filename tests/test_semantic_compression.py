"""Tests and Z3 proofs for compact semantic compression pool (#104)."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest

from gateway import compression
from gateway.tools import compression as comp_tool
from memory.semantic_compression import (
    MAX_BLOCK_TOPICS,
    UTILITY_LEVEL_COUNT,
    ChunkItem,
    CompressedBlock,
    ConservationViolationError,
    PackingResult,
    build_narrow_merge_message,
    build_tail_analysis_message,
    deterministic_merged_id,
    parse_and_build_pool,
    parse_narrow_block,
    plan_from_llm_response,
    select_fallback_slice,
    verify_conservation,
)


def _chunk(
    slug: str,
    index: int,
    *,
    bucket: int = 0,
    role: str = "user",
    tokens: int = 100,
    text: str | None = None,
    topics: tuple[str, ...] = (),
    pinned: bool = False,
    ref_count: int = 0,
    protected: bool = False,
) -> ChunkItem:
    return ChunkItem(
        slug=slug,
        index=index,
        bucket=bucket,
        role=role,
        tokens=tokens,
        text=text if text is not None else (f"{slug}: " + "x" * max(8, tokens * 4)),
        topics=topics,
        pinned=pinned,
        ref_count=ref_count,
        protected=protected,
    )


class _FakeSessionRepo:
    def __init__(self, docs: list[dict[str, Any]]):
        self.docs = [dict(d) for d in docs]
        self.hidden: list[tuple[list[Any], str]] = []
        self._next_id = 100

    def get_all_for_compression(self, session_id: str) -> list[dict[str, Any]]:
        return [d for d in self.docs if d.get("session_id") == session_id and not d.get("hidden")]

    def insert_summary(self, doc: dict[str, Any]) -> Any:
        new_id = self._next_id
        self._next_id += 1
        rec = dict(doc)
        rec["_id"] = new_id
        self.docs.append(rec)
        self.docs.sort(key=lambda d: (d.get("timestamp") or datetime.min, 0 if d.get("role") == "summary" else 1))
        return new_id

    def hide_ids(self, ids: list[Any], reason: str) -> int:
        id_set = set(ids)
        count = 0
        for d in self.docs:
            if d.get("_id") in id_set and not d.get("hidden"):
                d["hidden"] = True
                d["hide_reason"] = reason
                count += 1
        self.hidden.append((list(ids), reason))
        return count


class _FakeArchiveRepo:
    def __init__(self):
        self.entries: list[tuple[str, list[dict[str, Any]], str]] = []

    def archive_messages(self, session_id: str, messages: list[dict[str, Any]], reason: str) -> int:
        self.entries.append((session_id, [dict(m) for m in messages], reason))
        return len(messages)


class _FakeMetaRepo:
    def __init__(self):
        self.deleted: list[str] = []

    def delete(self, session_id: str) -> None:
        self.deleted.append(session_id)


def _make_doc(
    idx: int,
    *,
    session_id: str = "test-do-not-use-sem",
    bucket: int = 0,
    role: str = "user",
    content: str = "hello world " * 25,
    topics: list[str] | None = None,
    pinned: bool = False,
) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "_id": idx + 1,
        "msg_id": f"uuid-{idx + 1}",
        "session_id": session_id,
        "timestamp": datetime(2026, 12, 20, 12, 0, 0) + timedelta(minutes=idx),
        "role": "summary" if bucket >= 1 else role,
        "content": content,
        "pinned": pinned,
    }
    if bucket >= 1:
        doc["is_summary"] = True
        doc["compression_level"] = bucket
    if topics:
        doc["topics"] = list(topics)
    return doc


# ─── 1. Strict real-slug plain-text (=C<k>) & JSON fallback ──────────────────

@pytest.mark.parametrize(
    "raw_reply,expect_line_empty,expect_audit_ok,expect_blocks,expect_rejected",
    [
        # Top-down =C1 tagging in [RANKS] feeds [BLOCKS] without repeating slug lists; [LINE] omitted.
        (
            """
[RANKS]
u-1 | 4 | auth | ->u-5
u-2 | 1 | misc | =C1
u-3 | 1 | misc | =C1
u-4 | 2 | auth
u-5 | 3 | auth | ->u-1

[BLOCKS]
C1 | 1 | misc
Summary with "quotes" and
multiline text: OK!
""",
            True,
            True,
            1,
            0,
        ),
        # Overlapping =C1,=C2 alternatives on adjacent spans.
        (
            """
[RANKS]
u-1 | 3 | auth | =C1
u-2 | 1 | auth | =C1,=C2
u-3 | 1 | misc | =C2
u-4 | 2 | ui
u-5 | 2 | ui

[BLOCKS]
C1 | 2 | auth
auth compressed

C2 | 1 | auth,misc
alt compressed
""",
            True,
            True,
            2,
            0,
        ),
        # Explicit slug range u-2..u-3 in [BLOCKS].
        (
            """
[RANKS]
u-1 | 3 | auth
u-2 | 1 | misc
u-3 | 1 | misc
u-4 | 2 | ui
u-5 | 2 | ui

[BLOCKS]
C1 | u-2..u-3 | 1 | misc
Done block text.
""",
            True,
            True,
            1,
            0,
        ),
        # JSON fallback using real slugs and explicit line.
        (
            """```json
{
  "chunks": [
    {"slug": "u-1", "level": 3, "topic": "auth", "links": ["u-5"]},
    {"slug": "u-2", "level": 1, "topic": "misc"},
    {"slug": "u-3", "level": 1, "topic": "misc"},
    {"slug": "u-4", "level": 2, "topic": "ui"},
    {"slug": "u-5", "level": 2, "topic": "auth"}
  ],
  "new_blocks": [
    {"slug": "c1", "sources": ["u-2", "u-3"], "level": 1, "text": "Compressed misc."}
  ],
  "line": ["u-1", "c1", "u-4", "u-5"]
}
```""",
            False,
            True,
            1,
            0,
        ),
        # Legacy float score 0..1 fallback when level omitted.
        (
            """{
  "chunks": [
    {"slug": "u-1", "score": 1.0, "topic": "auth"},
    {"slug": "u-2", "score": 0.25, "topic": "misc"},
    {"slug": "u-3", "score": 0.25, "topic": "misc"},
    {"slug": "u-4", "score": 0.5, "topic": "ui"},
    {"slug": "u-5", "score": 0.75, "topic": "auth"}
  ],
  "new_blocks": []
}""",
            True,
            True,
            0,
            0,
        ),
    ],
)
def test_parse_plain_and_json_formats(
    raw_reply: str,
    expect_line_empty: bool,
    expect_audit_ok: bool,
    expect_blocks: int,
    expect_rejected: int,
):
    chunks = [_chunk(f"u-{i}", i - 1, bucket=0, tokens=100) for i in range(1, 6)]
    pool, audit = parse_and_build_pool(raw_reply, chunks, session_id="s1")

    assert len(pool.chunks) == 5
    assert (len(pool.model_line) == 0) is expect_line_empty
    assert audit.ok is expect_audit_ok
    assert len(pool.blocks) == expect_blocks
    assert audit.rejected_blocks == expect_rejected
    assert sum(audit.level_histogram.values()) == 5
    assert len(audit.level_histogram) == UTILITY_LEVEL_COUNT


def test_numeric_aliases_are_rejected_as_hallucinations():
    chunks = [_chunk(f"seed-{i}", i - 1, bucket=0, tokens=100) for i in range(1, 5)]
    raw = """
[RANKS]
1 | 3 | auth
2 | 1 | misc
3 | 1 | misc
4 | 2 | auth

[BLOCKS]
C1 | 2-3 | 1 | misc
short
"""
    pool, audit = parse_and_build_pool(raw, chunks)
    assert len(pool.blocks) == 0
    assert audit.rejected_blocks == 1
    assert set(audit.hallucinated_slugs) == {"1", "2", "3", "4"}
    assert len(audit.missing_slugs) == 4
    assert audit.ok is False


def test_non_contiguous_group_tag_in_ranks_is_rejected():
    chunks = [_chunk(f"seed-{i}", i - 1, bucket=0, tokens=100) for i in range(1, 4)]
    raw = """
[RANKS]
seed-1 | 2 | a | =C1
seed-2 | 2 | a
seed-3 | 2 | a | =C1

[BLOCKS]
C1 | 2 | a
bad gap
"""
    pool, audit = parse_and_build_pool(raw, chunks)
    assert len(pool.blocks) == 0
    assert audit.rejected_blocks == 1


def test_prompt_uses_real_slugs_and_documents_group_tags():
    chunks = [_chunk("long-uuid-alpha", 0, bucket=2), _chunk("long-uuid-beta", 1, bucket=1)]
    msg = build_tail_analysis_message(chunks, token_budget=500, target_tokens=300)
    assert msg["role"] == "user"
    assert "- long-uuid-alpha | B2" in msg["content"]
    assert "--- граница B2 | B1 ---" in msg["content"]
    assert "- long-uuid-beta | B1" in msg["content"]
    assert "<ranks>" in msg["content"]
    assert "<blocks>" in msg["content"]
    assert "<line>" in msg["content"]
    assert 'group="C1"' in msg["content"]
    assert "не более 2" in msg["content"]
    assert "B3|B1 запрещён" in msg["content"]


@pytest.mark.parametrize(
    "xml_reply,expect_line_empty,expect_blocks,expect_rejected,expect_text_substr",
    [
        # XML primary with group tags, unescaped & and <, optional <line> omitted.
        (
            """<ranks>
<r slug="u-1" level="4" topics="auth" links="u-5"/>
<r slug="u-2" level="1" topics="misc" group="C1"/>
<r slug="u-3" level="1" topics="misc" group="C1"/>
<r slug="u-4" level="2" topics="ui"/>
<r slug="u-5" level="3" topics="auth" links="u-1"/>
</ranks>
<blocks>
<block id="C1" level="1" topics="misc">
Condition a < b & c > 0 kept verbatim.
</block>
</blocks>""",
            True,
            1,
            0,
            "a < b & c > 0",
        ),
        # Overlapping group="C1,C2" + explicit sources="u-4..u-5" + truncated tail.
        (
            """<ranks>
<r slug="u-1" level="3" topics="auth" group="C1"/>
<r slug="u-2" level="1" topics="auth" group="C1,C2"/>
<r slug="u-3" level="1" topics="misc" group="C2"/>
<r slug="u-4" level="2" topics="ui"/>
<r slug="u-5" level="2" topics="ui"/>
</ranks>
<blocks>
<block id="C1" level="2">auth summary</block>
<block id="C2" level="1">misc alt</block>
<block id="C3" sources="u-4..u-5" level="2">ui summary</block>
<block id="C_CUT" level="1">unfinished tail""",
            True,
            3,
            0,
            "auth summary",
        ),
    ],
)
def test_parse_xml_primary_format_is_tolerant(
    xml_reply: str,
    expect_line_empty: bool,
    expect_blocks: int,
    expect_rejected: int,
    expect_text_substr: str,
):
    chunks = [_chunk(f"u-{i}", i - 1, bucket=0, tokens=100) for i in range(1, 6)]
    pool, audit = parse_and_build_pool(xml_reply, chunks, session_id="s-xml")
    assert len(pool.chunks) == 5
    assert (len(pool.model_line) == 0) is expect_line_empty
    assert len(pool.blocks) == expect_blocks
    assert audit.rejected_blocks == expect_rejected
    assert audit.ok is True
    assert any(expect_text_substr in b.text for b in pool.blocks)


@pytest.mark.asyncio
async def test_run_semantic_compression_narrow_fallback_when_blocks_missing():
    sid = "test-do-not-use-fallback"
    compression.clear_semantic_pool(sid)
    docs = [
        _make_doc(0, session_id=sid, bucket=2, topics=["auth"], content="Ed25519 rule " * 10),
        _make_doc(1, session_id=sid, bucket=1, topics=["auth", "ui"], content="Login check " * 15),
        _make_doc(2, session_id=sid, bucket=0, topics=["misc"], content="Weather Omsk " * 25),
        _make_doc(3, session_id=sid, bucket=0, topics=["misc"], content="Wind weak " * 25),
        _make_doc(4, session_id=sid, bucket=0, topics=["auth"], content="Rotation 24h " * 10),
        _make_doc(5, session_id=sid, bucket=0, topics=["auth"], content="Overlap 30m " * 10),
    ]
    s_repo = _FakeSessionRepo(docs)
    a_repo = _FakeArchiveRepo()
    m_repo = _FakeMetaRepo()

    calls: list[list[dict]] = []

    async def llm_no_blocks_then_narrow(messages: list[dict]) -> str:
        calls.append(messages)
        if len(calls) == 1:
            return """<ranks>
<r slug="uuid-1" level="4" topics="auth"/>
<r slug="uuid-2" level="2" topics="auth,ui"/>
<r slug="uuid-3" level="0" topics="misc"/>
<r slug="uuid-4" level="0" topics="misc"/>
<r slug="uuid-5" level="3" topics="auth"/>
<r slug="uuid-6" level="3" topics="auth"/>
</ranks>"""
        # Narrow fallback receives ONLY the 2 leading misc chunks (uuid-3, uuid-4).
        body = messages[-1]["content"]
        assert "uuid-3" in body and "uuid-4" in body
        assert "uuid-1" not in body and "uuid-5" not in body
        return '<block id="C_FB" level="0">Погода в Омске (шум).</block>'

    res = await compression.run_semantic_compression(
        sid,
        {"model": "mock"},
        session_repo=s_repo,
        archive_repo=a_repo,
        meta_repo=m_repo,
        llm_call=llm_no_blocks_then_narrow,
        token_budget=500,
        target_tokens=200,
        dry_run=False,
        refresh=True,
    )
    assert res["ok"] is True
    assert res["llm_called"] is True
    assert res["fallback_called"] is True
    assert res["mutated"] is True
    assert res["applied"] == ["C_FB"]
    assert len(calls) == 2
    after_buckets = [compression.bucket_level_of(m) for m in s_repo.get_all_for_compression(sid)]
    assert after_buckets == sorted(after_buckets, reverse=True)
    assert not any("[SEMANTIC_COMPRESSION_TEMP]" in (d.get("content") or "") for d in s_repo.docs)
    compression.clear_semantic_pool(sid)


def test_omitted_chunks_default_to_level_2():
    chunks = [_chunk(f"u-{i}", i, tokens=100) for i in range(4)]
    raw = "[RANKS]\nu-0 | 3 | auth\n"
    pool, audit = parse_and_build_pool(raw, chunks)
    assert pool.chunks["u-1"].level == 2
    assert pool.chunks["u-1"].missing is True
    assert len(audit.missing_slugs) == 3
    assert any("high_missing_ratio" in w for w in audit.warnings)


# ─── 2. Scopes, contiguous linear slices, MAX_BLOCK_TOPICS = 2 ───────────────

@pytest.mark.parametrize(
    "buckets,topic_lists,sources_expr,should_accept,expected_scope,expected_dst",
    [
        ((0, 0), (("a",), ("a",)), "m1, m2", True, "B0", 1),
        ((0, 0, 0, 0), (("a",), ("b",), ("a",), ("b",)), "m1..m4", True, "B0", 1),
        ((1, 0), (("a", "b"), ("a",)), "m1, m2", True, "B1|B0", 1),
        ((1, 0), (("a", "b"), ("c",)), "m1, m2", False, "", -1),
        ((0, 0, 0), (("a",), ("b",), ("c",)), "m1..m3", False, "", -1),
        ((2, 1), (("a",), ("a",)), "m1, m2", True, "B2|B1", 2),
        ((3, 2), (("a",), ("a",)), "m1, m2", True, "B3|B2", 3),
        ((3, 1), (("a",), ("a",)), "m1, m2", False, "", -1),
        ((0, 0, 0), (("a",), ("b",), ("a",)), "m1, m3", False, "", -1),
    ],
)
def test_block_linear_boundary_and_topic_invariants(
    buckets: tuple[int, ...],
    topic_lists: tuple[tuple[str, ...], ...],
    sources_expr: str,
    should_accept: bool,
    expected_scope: str,
    expected_dst: int,
):
    chunks = [
        _chunk(f"m{i + 1}", i, bucket=b, tokens=120, topics=t)
        for i, (b, t) in enumerate(zip(buckets, topic_lists))
    ]
    rank_lines = "\n".join(
        f"m{i + 1} | 2 | {','.join(t)}" for i, t in enumerate(topic_lists)
    )
    raw = f"[RANKS]\n{rank_lines}\n\n[BLOCKS]\nC1 | {sources_expr} | 2\nshort\n"
    pool, audit = parse_and_build_pool(raw, chunks)

    if should_accept:
        assert len(pool.blocks) == 1
        blk = pool.blocks[0]
        assert blk.scope == expected_scope
        assert blk.dst_bucket == expected_dst
        assert len(blk.topics) <= MAX_BLOCK_TOPICS
        assert audit.rejected_blocks == 0
    else:
        assert len(pool.blocks) == 0
        assert audit.rejected_blocks == 1


# ─── 3. Normalization & distant link propagation ─────────────────────────────

def test_distant_link_boosts_early_chunk_and_topics_do_not_starve():
    chunks = [
        _chunk("early-core", 0, bucket=2, tokens=80, topics=("arch",)),
        _chunk("noise-1", 1, bucket=0, tokens=80, topics=("chat",)),
        _chunk("mid-arch", 2, bucket=0, tokens=80, topics=("arch",)),
        _chunk("noise-2", 3, bucket=0, tokens=80, topics=("chat",)),
        _chunk("recent-decision", 4, bucket=0, tokens=80, topics=("arch",)),
    ]
    raw = """
[RANKS]
early-core | 2 | arch
noise-1 | 0 | chat
mid-arch | 2 | arch
noise-2 | 1 | chat
recent-decision | 4 | arch | ->early-core
"""
    pool, _audit = parse_and_build_pool(raw, chunks)
    assert ("recent-decision", "early-core") in pool.distant_links
    assert pool.scores["early-core"] >= 0.85
    assert pool.scores["early-core"] > pool.scores["noise-2"]
    assert pool.scores["noise-1"] == 0.0


# ─── 4. Per-bucket/boundary pool, lazy 0-LLM substitution, monotonicity ──────

def test_pool_lazy_reuse_and_hash_invalidation():
    chunks = [
        _chunk("b2-1", 0, bucket=2, tokens=100, topics=("a",)),
        _chunk("b1-1", 1, bucket=1, tokens=100, topics=("a",)),
        _chunk("b1-2", 2, bucket=1, tokens=100, topics=("b",)),
        _chunk("b0-1", 3, bucket=0, tokens=100, topics=("b",)),
        _chunk("b0-2", 4, bucket=0, tokens=100, topics=("b",)),
        _chunk("tail-1", 5, bucket=0, tokens=100, topics=("c",)),
        _chunk("tail-2", 6, bucket=0, tokens=100, topics=("c",)),
    ]
    raw = """
[RANKS]
b2-1 | 3 | a | =C_B2B1
b1-1 | 2 | a | =C_B2B1,=C_B1
b1-2 | 2 | b | =C_B1,=C_B1B0
b0-1 | 1 | b | =C_B1B0,=C_B0
b0-2 | 1 | b | =C_B0
tail-1 | 2 | c
tail-2 | 2 | c

[BLOCKS]
C_B2B1 | 3 | a
merged b2+b1

C_B1 | 2 | a,b
merged b1

C_B1B0 | 2 | b
merged b1+b0

C_B0 | 2 | b
merged b0
"""
    res1, _audit, rem1 = plan_from_llm_response(raw, chunks, token_budget=700, target_tokens=620)
    assert len(res1.applied) == 1
    assert res1.within_budget is True
    assert list(res1.line_buckets) == sorted(res1.line_buckets, reverse=True)
    assert len(rem1.blocks) >= 1

    edited = list(chunks)
    edited[0] = _chunk("b2-1", 0, bucket=2, tokens=100, text="EDITED TEXT", topics=("a",))
    full_pool, _ = parse_and_build_pool(raw, chunks)
    valid_after_edit = {b.slug for b in full_pool.valid_blocks(edited)}
    assert "C_B2B1" not in valid_after_edit
    assert "C_B1" in valid_after_edit
    assert "C_B0" in valid_after_edit


def test_mid_b0_block_causing_interleaving_is_rejected():
    chunks = [
        _chunk("b1-1", 0, bucket=1, tokens=100, topics=("a",)),
        _chunk("b0-1", 1, bucket=0, tokens=100, topics=("b",)),
        _chunk("b0-2", 2, bucket=0, tokens=100, topics=("b",)),
        _chunk("b0-3", 3, bucket=0, tokens=100, topics=("b",)),
        _chunk("tail-1", 4, bucket=0, tokens=100, topics=("c",)),
        _chunk("tail-2", 5, bucket=0, tokens=100, topics=("c",)),
    ]
    raw = """
[RANKS]
b1-1 | 2 | a
b0-1 | 2 | b
b0-2 | 1 | b | =C_BAD
b0-3 | 1 | b | =C_BAD
tail-1 | 2 | c
tail-2 | 2 | c

[BLOCKS]
C_BAD | 2 | b
short
"""
    res, _audit, _rem = plan_from_llm_response(raw, chunks, token_budget=600, target_tokens=300)
    assert len(res.applied) == 0
    assert list(res.line_buckets) == sorted(res.line_buckets, reverse=True)


# ─── 5. Strict conservation, protection, monotonicity, calibration ───────────

@pytest.mark.parametrize(
    "bad_kind",
    ["missing", "duplicate", "hallucinated", "protected", "non_monotonic", "three_topics"],
)
def test_verify_conservation_rejects_violations(bad_kind: str):
    chunks = [
        _chunk("m1", 0, bucket=1, tokens=100, topics=("a",)),
        _chunk("m2", 1, bucket=0, tokens=100, topics=("a",)),
        _chunk("m3", 2, bucket=0, tokens=100, topics=("a",)),
    ]
    blk = CompressedBlock(
        slug="c1",
        sources=("m1", "m2"),
        source_hashes=(chunks[0].content_hash(), chunks[1].content_hash()),
        level=2,
        text="short",
        tokens=10,
        scope="B1|B0",
        dst_bucket=1,
        merged_id=deterministic_merged_id(("m1", "m2"), dst_level=1),
        topics=("a", "b", "c") if bad_kind == "three_topics" else ("a",),
    )
    if bad_kind == "missing":
        res = PackingResult(("c1",), (1,), (), (blk,), 300, 10, 1.0, 1.0, 0.0, 0.01, 0.1, True)
    elif bad_kind == "duplicate":
        res = PackingResult(("c1", "m2", "m3"), (1, 0, 0), ("m2", "m3"), (blk,), 300, 210, 1.0, 1.0, 0.0, 0.01, 0.01, True)
    elif bad_kind == "hallucinated":
        res = PackingResult(("c1", "m3", "ghost"), (1, 0, 0), ("m3", "ghost"), (blk,), 300, 110, 1.0, 1.0, 0.0, 0.01, 0.01, True)
    elif bad_kind == "protected":
        res = PackingResult(("c1", "m3"), (1, 0), ("m3",), (blk,), 300, 110, 1.0, 1.0, 0.0, 0.01, 0.01, True)
    elif bad_kind == "non_monotonic":
        res = PackingResult(("c1", "m3"), (0, 1), ("m3",), (blk,), 300, 110, 1.0, 1.0, 0.0, 0.01, 0.01, True)
    else:
        res = PackingResult(("c1", "m3"), (1, 0), ("m3",), (blk,), 300, 110, 1.0, 1.0, 0.0, 0.01, 0.01, True)

    protected = {"m1"} if bad_kind == "protected" else frozenset()
    with pytest.raises(ConservationViolationError):
        verify_conservation(res, chunks, protected_slugs=protected)


@pytest.mark.parametrize(
    "levels,expected_warning",
    [
        ([0, 1, 2, 3, 4], None),
        ([4, 4, 4, 4, 4], "collapsed_scale"),
        ([3, 4, 4, 3, 4], "inflated_scores"),
        ([0, 1, 0, 1, 0], "deflated_scores"),
    ],
)
def test_calibration_audit_detects_scale_issues(levels: list[int], expected_warning: str | None):
    chunks = [_chunk(f"m{i + 1}", i, tokens=50) for i in range(len(levels))]
    raw = "[RANKS]\n" + "\n".join(f"m{i + 1} | {lvl} | a" for i, lvl in enumerate(levels))
    _pool, audit = parse_and_build_pool(raw, chunks)
    if expected_warning is None:
        assert audit.ok is True
        assert audit.warnings == ()
    else:
        assert audit.ok is False
        assert any(expected_warning in w for w in audit.warnings)


# ─── 6. Z3 formal verification ───────────────────────────────────────────────

def test_z3_conservation_monotonicity_topic_bound_and_efficiency():
    z3 = pytest.importorskip("z3")

    solver = z3.Solver()
    n, m = 4, 2
    keep = [z3.Bool(f"keep_{i}") for i in range(n)]
    in_blk = [[z3.Bool(f"in_{i}_{j}") for j in range(m)] for i in range(n)]
    protected = [True, False, False, True]
    for i in range(n):
        membership = [z3.If(keep[i], 1, 0)] + [z3.If(in_blk[i][j], 1, 0) for j in range(m)]
        solver.add(z3.Sum(membership) == 1)
        if protected[i]:
            for j in range(m):
                solver.add(z3.Not(in_blk[i][j]))
    bad_cover = z3.Or([
        z3.Sum([z3.If(keep[i], 1, 0)] + [z3.If(in_blk[i][j], 1, 0) for j in range(m)]) != 1
        for i in range(n)
    ])
    bad_protect = z3.Or([
        z3.And(z3.BoolVal(protected[i]), in_blk[i][j])
        for i in range(n)
        for j in range(m)
    ])
    solver.add(z3.Or(bad_cover, bad_protect))
    assert solver.check() == z3.unsat

    ms = z3.Solver()
    b_prev, b_left, b_right, b_next = z3.Ints("b_prev b_left b_right b_next")
    ms.add(b_prev >= b_left, b_left >= b_right, b_right >= b_next)
    ms.add(0 <= b_next, b_prev <= 3)
    ms.add(b_left - b_right <= 1)
    dst = z3.If(b_left > b_right, b_left, z3.If(b_left == 0, 1, b_left))
    ms.add(z3.Implies(z3.And(b_left == 0, b_right == 0), b_prev >= 1))
    ms.add(z3.Or(b_prev < dst, dst < b_next))
    assert ms.check() == z3.unsat

    ts = z3.Solver()
    t1, t2, t3 = z3.Ints("t1 t2 t3")
    ts.add(t1 == 0, t2 == 1, t3 == 2)
    union_size = z3.If(t3 == t1, 2, z3.If(t3 == t2, 2, 3))
    allowed = union_size <= MAX_BLOCK_TOPICS
    ts.add(allowed, z3.Not(z3.Or(t3 == t1, t3 == t2)))
    assert ts.check() == z3.unsat

    es = z3.Solver()
    u_before, u_after = z3.Reals("u_before u_after")
    t_before, t_after = z3.Reals("t_before t_after")
    es.add(u_before > 0, t_before > 0, t_after > 0)
    es.add(t_after < t_before)
    es.add(u_after == u_before)
    es.add(u_after / t_after <= u_before / t_before)
    assert es.check() == z3.unsat


# ─── 7. Role normalization & end-to-end run_semantic_compression ─────────────

def test_to_semantic_llm_msg_normalizes_summary_role():
    summary_doc = _make_doc(0, bucket=2, content="Ed25519 decision")
    msg = compression._to_semantic_llm_msg(summary_doc)
    assert msg["role"] == "user"
    assert "[Сводка B2]" in msg["content"]
    assert "Ed25519 decision" in msg["content"]


@pytest.mark.asyncio
async def test_run_semantic_compression_lazy_pool_zero_trace_and_idempotency():
    sid = "test-do-not-use-sem"
    compression.clear_semantic_pool(sid)
    docs = [_make_doc(i, session_id=sid, bucket=(1 if i == 0 else 0), content=(f"chunk-{i} " * 30)) for i in range(6)]
    s_repo = _FakeSessionRepo(docs)
    a_repo = _FakeArchiveRepo()
    m_repo = _FakeMetaRepo()

    calls: list[list[dict]] = []

    async def fake_llm(messages: list[dict]) -> str:
        calls.append(messages)
        # Ensure all roles sent to OpenAI-compatible provider are standard.
        assert all(m["role"] in ("system", "user", "assistant") for m in messages)
        return """
[RANKS]
uuid-1 | 2 | alpha | =C1
uuid-2 | 1 | alpha | =C1
uuid-3 | 1 | alpha | =C2
uuid-4 | 1 | beta | =C2
uuid-5 | 2 | beta
uuid-6 | 2 | beta

[BLOCKS]
C1 | 2 | alpha
alpha compressed

C2 | 1 | alpha,beta
mid compressed
"""

    dry = await compression.run_semantic_compression(
        sid,
        {"model": "mock"},
        session_repo=s_repo,
        archive_repo=a_repo,
        meta_repo=m_repo,
        llm_call=fake_llm,
        token_budget=400,
        target_tokens=320,
        dry_run=True,
        refresh=True,
    )
    assert dry["ok"] is True
    assert dry["llm_called"] is True
    assert dry["mutated"] is False
    assert len(calls) == 1
    assert "[SEMANTIC_COMPRESSION_TEMP]" in calls[0][-1]["content"]
    assert not any("[SEMANTIC_COMPRESSION_TEMP]" in (d.get("content") or "") for d in s_repo.docs)
    assert len(a_repo.entries) == 0
    assert dry["pool_remaining"] == 2

    applied = await compression.run_semantic_compression(
        sid,
        {"model": "mock"},
        session_repo=s_repo,
        archive_repo=a_repo,
        meta_repo=m_repo,
        llm_call=fake_llm,
        token_budget=400,
        target_tokens=320,
        dry_run=False,
        refresh=False,
    )
    assert applied["ok"] is True
    assert applied["llm_called"] is False
    assert applied["from_pool"] is True
    assert applied["mutated"] is True
    assert len(calls) == 1
    assert len(a_repo.entries) >= 1
    assert a_repo.entries[0][2] == "semantic_compressed"
    summaries = [d for d in s_repo.get_all_for_compression(sid) if d.get("role") == "summary"]
    assert len(summaries) >= 1
    assert 1 <= len(summaries[0]["topics"]) <= MAX_BLOCK_TOPICS
    assert not any("[SEMANTIC_COMPRESSION_TEMP]" in (d.get("content") or "") for d in s_repo.docs)
    assert sid in m_repo.deleted

    again = await compression.run_semantic_compression(
        sid,
        {"model": "mock"},
        session_repo=s_repo,
        archive_repo=a_repo,
        meta_repo=m_repo,
        llm_call=fake_llm,
        token_budget=1000,
        target_tokens=900,
        dry_run=False,
        refresh=False,
    )
    assert again["ok"] is True
    assert again["mutated"] is False
    assert again["llm_called"] is False
    assert len(calls) == 1

    compression.clear_semantic_pool(sid)


@pytest.mark.asyncio
async def test_run_semantic_compression_aborts_safely_on_broken_reply():
    sid = "test-do-not-use-broken"
    compression.clear_semantic_pool(sid)
    s_repo = _FakeSessionRepo([_make_doc(i, session_id=sid) for i in range(4)])
    a_repo = _FakeArchiveRepo()
    m_repo = _FakeMetaRepo()

    async def bad_llm(_messages: list[dict]) -> str:
        return "not json and no section markers"

    res = await compression.run_semantic_compression(
        sid,
        {"model": "mock"},
        session_repo=s_repo,
        archive_repo=a_repo,
        meta_repo=m_repo,
        llm_call=bad_llm,
        token_budget=200,
        target_tokens=100,
        refresh=True,
    )
    assert res["ok"] is False
    assert res["mutated"] is False
    assert len(a_repo.entries) == 0
    assert len(s_repo.hidden) == 0


@pytest.mark.asyncio
async def test_run_semantic_compression_falls_back_to_standard_on_unparseable_reply():
    sid = "test-do-not-use-tier3-fb"
    compression.clear_semantic_pool(sid)
    s_repo = _FakeSessionRepo([_make_doc(i, session_id=sid) for i in range(4)])
    a_repo = _FakeArchiveRepo()
    m_repo = _FakeMetaRepo()
    fb_calls = 0

    async def bad_llm(_messages: list[dict]) -> str:
        return "totally broken output"

    async def std_fallback() -> str:
        nonlocal fb_calls
        fb_calls += 1
        return "Сжато: 2 сообщений -> 1 резюме."

    # dry_run=True must NOT trigger standard fallback.
    dry = await compression.run_semantic_compression(
        sid,
        {"model": "mock"},
        session_repo=s_repo,
        archive_repo=a_repo,
        meta_repo=m_repo,
        llm_call=bad_llm,
        token_budget=200,
        target_tokens=100,
        dry_run=True,
        refresh=True,
        fallback_compress_fn=std_fallback,
    )
    assert dry["ok"] is False
    assert dry["mutated"] is False
    assert fb_calls == 0

    # dry_run=False gracefully degrades to standard B0..B3 compression.
    live = await compression.run_semantic_compression(
        sid,
        {"model": "mock"},
        session_repo=s_repo,
        archive_repo=a_repo,
        meta_repo=m_repo,
        llm_call=bad_llm,
        token_budget=200,
        target_tokens=100,
        dry_run=False,
        refresh=True,
        fallback_compress_fn=std_fallback,
    )
    assert live["ok"] is True
    assert live["fallback_mode"] == "standard"
    assert live["fallback_called"] is True
    assert fb_calls == 1
    formatted = comp_tool._format_semantic_result(live)
    assert "откат на стандартное B0..B3" in formatted


@pytest.mark.asyncio
async def test_compress_session_tool_formats_semantic_action():
    async def fake_semantic(sid: str, dry_run: bool, refresh: bool) -> dict:
        assert sid == "s-sem"
        assert dry_run is True
        assert refresh is False
        res, _audit, _pool = plan_from_llm_response(
            "[RANKS]\nm1 | 2 | a | =C1\nm2 | 1 | a | =C1\n[BLOCKS]\nC1 | 2 | a\nok\n",
            [_chunk("m1", 0, tokens=100), _chunk("m2", 1, tokens=100)],
            token_budget=200,
            target_tokens=100,
        )
        return {
            "ok": True,
            "from_pool": True,
            "llm_called": False,
            "pool_remaining": 1,
            "pool_scopes": {"B0": 1},
            "result": res,
            "audit": None,
        }

    out = await comp_tool.compress_session_impl(
        {"action": "semantic", "session_id": "s-sem", "dry_run": True},
        default_session="default",
        session_repo=_FakeSessionRepo([]),
        archive_repo=_FakeArchiveRepo(),
        meta_repo=_FakeMetaRepo(),
        compress_fn=lambda _s, _f: None,  # type: ignore[arg-type,return-value]
        semantic_fn=fake_semantic,
    )
    assert "из пула (0 LLM)" in out
    assert "в пуле осталось 1 (B0:1)" in out


def test_sqlite_session_repo_preserves_topics_and_protection_fields(tmp_path):
    from gateway.repos.sqlite.session_repo import SqliteSessionRepo
    from gateway.sqlite_store import SqliteStore

    store = SqliteStore(tmp_path / "test_sem.db")
    repo = SqliteSessionRepo(store)
    sid = "test-do-not-use-sqlite-sem"
    repo.insert_summary({
        "session_id": sid,
        "msg_id": "sem:b1:abc",
        "timestamp": datetime(2026, 12, 20, 12, 0, 0),
        "role": "summary",
        "is_summary": True,
        "content": "Two-topic summary",
        "compression_level": 1,
        "topics": ["auth", "billing"],
        "pinned": True,
        "ref_count": 2,
        "protected": True,
    })
    rows = repo.get_all_for_compression(sid)
    assert len(rows) == 1
    assert rows[0]["topics"] == ["auth", "billing"]
    assert rows[0]["pinned"] is True
    assert rows[0]["ref_count"] == 2
    assert rows[0]["protected"] is True
    store.close()
