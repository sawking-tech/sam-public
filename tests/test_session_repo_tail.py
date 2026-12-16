"""Параметризованные тесты CAS peek_tail/pop_tail в SessionRepo и именованных заметок в MemoryRepo (#49)."""
from __future__ import annotations

from datetime import datetime, timedelta

import mongomock
import pytest

from gateway.repos.memory_repo import MemoryRepo
from gateway.repos.session_repo import IGNORE, SessionRepo


def _seed_session(db, session_id: str = "s1"):
    t0 = datetime(2026, 12, 17, 3, 0, 0)
    docs = [
        {"session_id": session_id, "role": "summary", "is_summary": True, "content": "Сводка", "msg_id": "sum-1", "timestamp": t0},
        {"session_id": session_id, "role": "user", "content": "первый", "msg_id": "m1", "timestamp": t0 + timedelta(seconds=1)},
        {"session_id": session_id, "role": "assistant", "content": "ответ 1", "msg_id": "m2", "timestamp": t0 + timedelta(seconds=2)},
        {"session_id": session_id, "role": "user", "content": "фон", "msg_id": "m-ign", IGNORE: "фон", "timestamp": t0 + timedelta(seconds=3)},
        {"session_id": session_id, "role": "assistant", "content": "бред", "msg_id": "m3", "timestamp": t0 + timedelta(seconds=4)},
    ]
    db.sessions.insert_many(docs)


def test_peek_tail_skips_summaries_and_ignored_in_chronological_order():
    db = mongomock.MongoClient().db
    _seed_session(db)
    repo = SessionRepo(db)

    tail = repo.peek_tail("s1", count=2)
    assert [(d["tail_id"], d["content"]) for d in tail] == [("m2", "ответ 1"), ("m3", "бред")]


@pytest.mark.parametrize("hard_delete", [False, True])
def test_pop_tail_cas_succeeds_on_matching_last_id(hard_delete: bool):
    db = mongomock.MongoClient().db
    _seed_session(db)
    repo = SessionRepo(db)

    ok, popped, err = repo.pop_tail("s1", count=2, expected_last_id="m3", reason="hallucination", hard_delete=hard_delete)
    assert ok is True and err == ""
    assert popped == ["m2", "m3"]

    # Из видимого хвоста обе записи исчезли, осталась только m1
    after = repo.peek_tail("s1", count=5)
    assert [d["tail_id"] for d in after] == ["m1"]

    # При soft-hide запись остаётся в БД с полем ignore; при hard_delete удаляется физически
    raw_m3 = db.sessions.find_one({"msg_id": "m3"})
    if hard_delete:
        assert raw_m3 is None
    else:
        assert raw_m3 is not None and raw_m3.get(IGNORE) == "hallucination"


def test_pop_tail_cas_conflict_leaves_session_untouched():
    db = mongomock.MongoClient().db
    _seed_session(db)
    repo = SessionRepo(db)

    # Прилетела новая реплика, пока ревизор думал -> expected_last_id="m2" устарел
    ok, popped, err = repo.pop_tail("s1", count=1, expected_last_id="m2")
    assert ok is False and popped == [] and "conflict" in err
    assert [d["tail_id"] for d in repo.peek_tail("s1", count=5)] == ["m1", "m2", "m3"]


@pytest.mark.parametrize(
    "count,expected_id",
    [
        (0, "m3"),
        (-1, "m3"),
        (1, ""),
    ],
)
def test_pop_tail_rejects_invalid_args(count: int, expected_id: str):
    db = mongomock.MongoClient().db
    _seed_session(db)
    repo = SessionRepo(db)

    ok, popped, err = repo.pop_tail("s1", count=count, expected_last_id=expected_id)
    assert ok is False and popped == [] and err


def test_memory_repo_upsert_and_get_named_note_without_duplicates():
    db = mongomock.MongoClient().db
    repo = MemoryRepo(db)

    id1 = repo.upsert_note("arch-adr-031", "Первая версия решения", tags=["adr", "memory"], author="cortex")
    assert id1 is not None
    note = repo.get_note("arch-adr-031")
    assert note is not None and note["text"] == "Первая версия решения"
    assert "note" in note["tags"] and "adr" in note["tags"]

    # Повторный upsert по тому же slug обновляет документ, не создавая дубль
    id2 = repo.upsert_note("arch-adr-031", "Обновлённая версия решения", tags=["adr"])
    assert id2 == id1
    assert db["_memories"].count_documents({"note_slug": "arch-adr-031"}) == 1
    assert repo.get_note("arch-adr-031")["text"] == "Обновлённая версия решения"

    assert repo.upsert_note("", "текст") is None
    assert repo.upsert_note("empty-body", "   ") is None
    assert repo.get_note("missing") is None
