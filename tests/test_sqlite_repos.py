"""Контрактные параметризованные тесты (Mongo vs SQLite) для базовых репозиториев (ADR-029, #15)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import mongomock
import pytest

from gateway.repos.dialogue_notes_repo import DialogueNotesRepo
from gateway.repos.meta_repo import SessionMetaRepo
from gateway.repos.soul_repo import SoulRepo
from gateway.repos.sqlite import (
    SqliteDialogueNotesRepo,
    SqliteSessionMetaRepo,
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
