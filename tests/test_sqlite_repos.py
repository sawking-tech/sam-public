"""Контрактные параметризованные тесты (Mongo vs SQLite) для базовых репозиториев (ADR-029, #15)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import mongomock
import pytest

from gateway.repos.archive_repo import ArchiveRepo
from gateway.repos.dialogue_notes_repo import DialogueNotesRepo
from gateway.repos.memory_repo import MemoryRepo
from gateway.repos.meta_repo import SessionMetaRepo
from gateway.repos.session_repo import SessionRepo
from gateway.repos.soul_repo import SoulRepo
from gateway.repos.sqlite import (
    SqliteArchiveRepo,
    SqliteDialogueNotesRepo,
    SqliteMemoryRepo,
    SqliteSessionMetaRepo,
    SqliteSessionRepo,
    SqliteSoulRepo,
    SqliteTaskRunsRepo,
    SqliteTokenUsageRepo,
)
from gateway.repos.task_runs_repo import TaskRunsRepo
from gateway.repos.token_usage_repo import TokenUsageRepo
from gateway.sqlite_store import SqliteStore


@pytest.fixture(params=["mongo", "sqlite"])
def backend(request):
    if request.param == "mongo":
        db = mongomock.MongoClient()["sam_test"]
        yield ("mongo", db)
    else:
        store = SqliteStore(":memory:")
        try:
            yield ("sqlite", store)
        finally:
            store.close()


def _token_repo(kind, handle):
    return TokenUsageRepo(handle) if kind == "mongo" else SqliteTokenUsageRepo(handle)


def _notes_repo(kind, handle, max_age_s=600.0):
    return DialogueNotesRepo(handle, max_age_s) if kind == "mongo" else SqliteDialogueNotesRepo(handle, max_age_s)


def _meta_repo(kind, handle):
    return SessionMetaRepo(handle) if kind == "mongo" else SqliteSessionMetaRepo(handle)


def _task_runs_repo(kind, handle):
    return TaskRunsRepo(handle) if kind == "mongo" else SqliteTaskRunsRepo(handle)


def _soul_repo(kind, handle, history_limit=3):
    return SoulRepo(handle, history_limit) if kind == "mongo" else SqliteSoulRepo(handle, history_limit)


def test_sqlite_store_enables_wal_on_file(tmp_path):
    store = SqliteStore(tmp_path / "sam.db")
    try:
        mode = store.fetchone("PRAGMA journal_mode")[0]
        assert mode.lower() == "wal"
    finally:
        store.close()


def test_token_usage_contract(backend):
    kind, handle = backend
    repo = _token_repo(kind, handle)
    repo.ensure_indexes()
    t0 = datetime(2026, 12, 16, 10, 0, tzinfo=timezone.utc)
    t1 = t0 + timedelta(minutes=5)
    repo.record({"session_id": "s1", "role": "main", "timestamp": t0,
                 "input_tokens": 100, "cached_input_tokens": 20, "output_tokens": 50, "total_tokens": 150})
    repo.record({"session_id": "s1", "role": "main", "timestamp": t1, "total_tokens": None})
    repo.record({"session_id": "s2", "role": "worker", "timestamp": t1,
                 "input_tokens": 10, "cached_input_tokens": 0, "output_tokens": 5, "total_tokens": 15})

    totals = repo.totals_by_role("s1")
    assert totals["main"] == {
        "calls": 2, "calls_without_usage": 1,
        "input_tokens": 100, "cached_input_tokens": 20, "output_tokens": 50, "total_tokens": 150,
    }
    since_rows = repo.rows_since(t0 + timedelta(minutes=1))
    assert len(since_rows) == 2


def test_sqlite_token_usage_purge_expired():
    store = SqliteStore(":memory:")
    try:
        repo = SqliteTokenUsageRepo(store, ttl_days=7)
        old = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
        fresh = datetime(2026, 12, 15, 0, 0, tzinfo=timezone.utc)
        repo.record({"session_id": "s1", "role": "main", "timestamp": old, "total_tokens": 10})
        repo.record({"session_id": "s1", "role": "main", "timestamp": fresh, "total_tokens": 20})
        removed = repo.purge_expired(now=datetime(2026, 12, 16, 0, 0, tzinfo=timezone.utc))
        assert removed == 1
        assert repo.totals_by_role("s1")["main"]["total_tokens"] == 20
    finally:
        store.close()


def test_dialogue_notes_contract(backend):
    kind, handle = backend
    repo = _notes_repo(kind, handle, max_age_s=300.0)
    t0 = datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc)
    assert repo.get("s1", now=t0) is None
    assert repo.put("s1", {"topic": "sql", "line": "sqlite"}, now=t0) == 1
    assert repo.put("s1", {"topic": "sql", "line": "wal"}, now=t0 + timedelta(seconds=10)) == 2
    got = repo.get("s1", now=t0 + timedelta(seconds=60))
    assert got is not None and got["version"] == 2 and got["line"] == "wal"
    assert repo.get("s1", now=t0 + timedelta(seconds=400)) is None


def test_session_meta_contract(backend):
    kind, handle = backend
    repo = _meta_repo(kind, handle)
    assert repo.get("s1") is None
    repo.upsert_summary_cache("s1", "summary v1", "id1")
    repo.upsert_summary_cache("s1", "summary v2", "id2")
    got = repo.get("s1")
    assert got["summary"] == "summary v2" and got["compressed_up_to"] == "id2"
    repo.delete("s1")
    assert repo.get("s1") is None
    repo.upsert_summary_cache("s2", "x", "id3")
    repo.clear_all()
    assert repo.get("s2") is None


def test_task_runs_contract(backend):
    kind, handle = backend
    repo = _task_runs_repo(kind, handle)
    repo.ensure_indexes()
    t0 = datetime(2026, 12, 16, 9, 0, tzinfo=timezone.utc)
    repo.record({"task_id": "t1", "source": "llm", "model": "m1", "tier": "fast", "status": "done", "finished_at": t0})
    repo.record({"task_id": "t2", "source": "llm", "model": "m2", "tier": "pro", "status": "done",
                 "finished_at": t0 + timedelta(minutes=5)})
    recent = repo.recent(limit=10)
    assert [r["task_id"] for r in recent] == ["t2", "t1"]


def test_soul_repo_contract_and_optimistic_locking(backend):
    kind, handle = backend
    repo = _soul_repo(kind, handle, history_limit=2)
    t0 = datetime(2026, 12, 16, 8, 0, tzinfo=timezone.utc)
    inserted = repo.insert_missing({"IDENTITY": "SAM", "TONE": "прямой"}, {"IDENTITY": 1, "TONE": 2}, "seed", now=t0)
    assert set(inserted) == {"IDENTITY", "TONE"}
    assert repo.insert_missing({"IDENTITY": "other"}, {"IDENTITY": 1}, "seed", now=t0) == []
    assert [e["_id"] for e in repo.entries()] == ["IDENTITY", "TONE"]

    assert repo.put("IDENTITY", "SAM v2", "owner", expected=99, now=t0) == 0
    assert repo.put("IDENTITY", "SAM v2", "owner", expected=1, now=t0 + timedelta(minutes=1)) == 2
    assert repo.put("IDENTITY", "SAM v3", "owner", expected=2, now=t0 + timedelta(minutes=2)) == 3
    assert repo.put("IDENTITY", "SAM v4", "owner", expected=3, now=t0 + timedelta(minutes=3)) == 4

    hist = repo.history("IDENTITY")
    assert [h["version"] for h in hist] == [4, 3, 2]
    assert repo.delete(["TONE", "MISSING"]) == ["TONE"]
    assert repo.names() == {"IDENTITY"}


def test_archive_repo_contract_and_sqlite_fts5(backend):
    kind, handle = backend
    repo = ArchiveRepo(handle) if kind == "mongo" else SqliteArchiveRepo(handle)
    repo.ensure_indexes()
    t0 = datetime(2026, 12, 16, 10, 0, tzinfo=timezone.utc)
    msgs = [
        {"_id": "m1", "role": "user", "content": "Мурка любит рыбу по утрам", "timestamp": t0, "msg_id": "u1"},
        {"_id": "m2", "role": "assistant", "content": "Запомнила про кота", "timestamp": t0 + timedelta(seconds=5)},
    ]
    assert repo.archive_messages("home", msgs, "compressed") == 2
    assert repo.archive_messages("home", msgs, "compressed") == 0
    assert repo.last_compressed_at("home") is not None
    summary = repo.sessions_summary()
    assert len(summary) == 1 and summary[0]["id"] == "home" and summary[0]["count"] == 2
    by_sess = repo.search(session_id="home", limit=10)
    assert len(by_sess) == 2
    if kind == "sqlite":
        hits = repo.search(query="рыбу", session_id="home", limit=10)
        assert len(hits) == 1 and "рыбу" in hits[0]["content"]


def test_memory_repo_contract(backend):
    kind, handle = backend
    repo = MemoryRepo(handle) if kind == "mongo" else SqliteMemoryRepo(handle)
    mid = repo.insert("Володя предпочитает кофе без сахара", tags=["coffee", "family"],
                      summary="Кофе без сахара", questions=["Какой кофе пьёт Володя?"])
    assert mid is not None
    doc = repo.get_by_id(mid)
    assert doc is not None and doc["summary"] == "Кофе без сахара"

    assert repo.add_questions(mid, ["Какой кофе пьёт Володя?", "Пьёт ли сахар?"]) is True
    assert len(repo.get_by_id(mid)["questions"]) == 2
    assert repo.add_related(mid, "other-id") is True
    assert repo.add_related(mid, "other-id") is False

    assert repo.archive(mid) is True
    assert repo.find_active({"tags": "coffee"}) == []
    assert repo.unarchive(mid) is True
    assert len(repo.find_active({"tags": "coffee"})) == 1

    assert repo.update_by_id(mid, {"protected": True}) is True
    assert repo.delete_by_id(mid, force=False) is False
    assert repo.delete_by_id(mid, force=True) is True
    assert repo.get_by_id(mid) is None


def test_session_repo_contract(backend):
    kind, handle = backend
    repo = SessionRepo(handle) if kind == "mongo" else SqliteSessionRepo(handle)
    repo.ensure_indexes()
    t0 = datetime(2026, 12, 16, 14, 0, tzinfo=timezone.utc)
    repo.insert({"session_id": "s1", "role": "user", "content": "привет", "timestamp": t0, "msg_id": "u1"})
    repo.insert({"session_id": "s1", "role": "assistant", "content": "привет!", "timestamp": t0 + timedelta(seconds=1), "msg_id": "a1"})
    repo.insert({"session_id": "s1", "role": "user", "content": "второй", "timestamp": t0 + timedelta(seconds=2), "msg_id": "u2"})
    repo.insert({"session_id": "s1", "role": "assistant", "content": "ответ2", "timestamp": t0 + timedelta(seconds=3), "msg_id": "a2"})

    recent = repo.get_recent("s1", limit=10)
    assert [m["msg_id"] for m in recent] == ["u1", "a1", "u2", "a2"]
    assert repo.ignore_reply("s1", "ответ2", "поправка") == ["a2"]
    assert [m["msg_id"] for m in repo.get_recent("s1", limit=10)] == ["u1", "a1", "u2"]

    sid = repo.insert_summary({
        "session_id": "s1", "role": "summary", "content": "сводка", "is_summary": True,
        "timestamp": t0 + timedelta(seconds=4),
    })
    assert len(repo.active_summaries("s1")) == 1
    repo.extend_summary(sid, "14:10", "14:00-14:10")
    assert repo.active_summaries("s1")[0]["time_range"] == "14:00-14:10"
    assert repo.clear_summaries("s1") == 1
    assert repo.delete_last_exchange("s1") == 1
    assert repo.distinct_session_ids() == ["s1"]


def test_session_repo_upsert_summary_strips_stale_tool_and_linger_fields(backend):
    kind, handle = backend
    repo = SessionRepo(handle) if kind == "mongo" else SqliteSessionRepo(handle)
    t0 = datetime(2026, 12, 17, 21, 45, tzinfo=timezone.utc)
    doc = {
        "session_id": "s_clean",
        "role": "tool",
        "content": "# self-recovery",
        "timestamp": t0,
        "msg_id": "tool-linger-1",
        "linger": True,
        "tool_name": "load_skill",
        "tool_args": {"name": "self-recovery"},
        "tool_calls": [{"function": {"name": "load_skill"}}],
    }
    repo.insert(doc)
    stored = repo.get_all_for_compression("s_clean")[0]
    repo.upsert_summary(stored["_id"], "Сводка этапа", "21:45", "21:46", "2026-12-17 21:45 - 21:46")
    updated = repo.get_all_for_compression("s_clean")[0]
    assert updated["role"] == "summary"
    for stale in ("linger", "tool_name", "tool_args", "tool_calls"):
        assert stale not in updated
