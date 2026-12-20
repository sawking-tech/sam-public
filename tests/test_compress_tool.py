"""Тесты инструмента compress_session (gateway/tools/compression.py) и POST /sam/sessions/{id}/compress."""
from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from gateway import compression, main
from gateway.repos import ArchiveRepo, SessionMetaRepo, SessionRepo
from gateway.tools.compression import compress_session_impl
from tests.fakes_core import app_client  # noqa: F401

T0 = datetime(2026, 12, 18, 1, 0)


def _seed(db, sid="voice"):
    ArchiveRepo(db).ensure_indexes()
    SessionRepo(db).ensure_indexes()
    docs = [
        {
            "_id": "id-0001", "msg_id": "msg-0001-aa", "session_id": sid,
            "role": "user", "content": "Настройка IPv4 на локальном мосте роутера.",
            "timestamp": T0,
        },
        {
            "_id": "id-0002", "msg_id": "msg-0002-bb", "session_id": sid,
            "role": "assistant", "content": "Оставляем IPv4 и MTU 1420 для WireGuard.",
            "timestamp": T0 + timedelta(minutes=1),
        },
        {
            "_id": "id-0003", "msg_id": "msg-0003-cc", "session_id": sid,
            "role": "user",
            "content": "Шум логов 1\n\nШум логов 2\n\nВажное решение: целевой кеш 95%.",
            "timestamp": T0 + timedelta(minutes=2),
        },
    ]
    db.sessions.insert_many(docs)
    return SessionRepo(db), ArchiveRepo(db), SessionMetaRepo(db)


async def test_compress_tool_status_and_compress_action(mongo_db):
    repo, archive, meta = _seed(mongo_db)
    called = []

    async def _fake_compress(sid, force):
        called.append((sid, force))
        return f"Сжато {sid} (force={force})"

    st = await compress_session_impl(
        {"action": "status"},
        default_session="voice", session_repo=repo, archive_repo=archive, meta_repo=meta,
        compress_fn=_fake_compress,
    )
    assert "Сессия voice: 3/60 записей" in st and "B0: 3/60 зап." in st and "B3: 0/8 зап." in st

    # Тёплый тред (есть сводка B1): квота B0 возвращается к базовым 12 слотам (20% от L=60)
    mongo_db.sessions.insert_one({
        "_id": "id-sum-1", "msg_id": "sum-0001", "session_id": "voice",
        "role": "summary", "is_summary": True, "compression_level": 1,
        "content": "Ранняя сводка", "timestamp": T0 - timedelta(minutes=10),
    })
    warm_st = await compress_session_impl(
        {"action": "status"},
        default_session="voice", session_repo=repo, archive_repo=archive, meta_repo=meta,
        compress_fn=_fake_compress,
    )
    assert "B0: 3/12 зап." in warm_st and "B1: 1/26 зап." in warm_st

    res = await compress_session_impl(
        {"session_id": "voice", "force": False},
        default_session="other", session_repo=repo, archive_repo=archive, meta_repo=meta,
        compress_fn=_fake_compress,
    )
    assert called == [("voice", False)]
    assert "Сжато voice (force=False)" in res and "Матрица: B0 3/12" in res


@pytest.mark.parametrize("params, expect_substr", [
    ({"action": "ignore", "target": "msg-0002"}, "Скрыто записей: 1"),
    ({"action": "ignore", "target": "bad_xx"}, "не найдена"),
    ({"action": "cut_blocks", "target": "msg-0003", "blocks": "0,1"}, "вырезано подблоков: 2"),
    ({"action": "cut_blocks", "target": "msg-0003", "blocks": "99"}, "Некорректный выбор подблоков"),
    ({"action": "merge", "target": "msg-0001,msg-0002", "text": "Итог по роутеру: IPv4 + MTU 1420", "level": 2}, "сводку B2"),
    ({"action": "merge", "target": "msg-0001,msg-0002", "text": "   "}, "непустой текст"),
    ({"action": "merge", "target": "msg-0001", "text": "мало"}, "минимум 2"),
    ({"action": "unknown"}, "Неизвестное действие"),
], ids=["ignore-prefix", "ignore-missing", "cut-blocks", "cut-bad-blocks",
        "merge-b2", "merge-empty-text", "merge-too-few", "bad-action"])
async def test_compress_tool_manual_actions(mongo_db, params, expect_substr):
    repo, archive, meta = _seed(mongo_db)

    async def _noop(sid, force):
        return "ok"

    out = await compress_session_impl(
        params,
        default_session="voice", session_repo=repo, archive_repo=archive, meta_repo=meta,
        compress_fn=_noop,
    )
    assert expect_substr in out


async def test_compress_endpoint_returns_buckets_and_passes_force(mongo_db, app_client, monkeypatch):
    repo, _, _ = _seed(mongo_db, sid="s1")
    client, _ = app_client
    seen = []

    async def _best_llm(*a, **kw):
        return {"source": "test", "model": "m"}

    async def _fake_compress(sid, llm, force=False):
        seen.append((sid, force))
        return "Окно стабильно"

    from gateway import agent as _agent
    monkeypatch.setattr(main, "get_best_llm", _best_llm, raising=False)
    monkeypatch.setattr("gateway.llm_router.get_service_llm", _best_llm)
    monkeypatch.setattr(_agent, "compress_session_history", _fake_compress)
    monkeypatch.setattr(_agent, "session_repo", repo)

    # По умолчанию POST /compress включает форсированную лавину (force=True)
    resp = client.post("/sam/sessions/s1/compress", json={})
    assert resp.status_code == 200
    body = resp.json()
    assert seen == [("s1", True)]
    assert body["status"] == "ok" and body["limit"] == compression.HISTORY_LIMIT and body["total_msgs"] == 3
    assert len(body["buckets"]) == 4 and body["buckets"][0]["msgs"] == 3

    resp_soft = client.post("/sam/sessions/s1/compress?force=false", json={})
    assert resp_soft.status_code == 200
    assert seen == [("s1", True), ("s1", False)]
