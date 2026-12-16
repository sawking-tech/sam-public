"""Контрактные тесты переключения на SQLite по умолчанию (ADR-029, #15)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import mongomock
import pytest

from gateway import catalog, deferred_tasks, session_purge, storage, tasks, worker_session
from gateway.event_bus import EventBus
from gateway.repos.sqlite import SqliteSessionRepo, runtime_stores, tasks_store
from gateway.self_config import SelfConfig
from gateway.sqlite_store import SqliteStore


@pytest.fixture(params=["mongo", "sqlite"])
def backend_db(request):
    if request.param == "mongo":
        yield mongomock.MongoClient()["sam_test"]
    else:
        store = SqliteStore(":memory:")
        try:
            yield store
        finally:
            store.close()


@pytest.mark.parametrize("env, expected", [
    ({}, storage.STORE_SQLITE),
    ({"SAM_STORE": "sqlite"}, storage.STORE_SQLITE),
    ({"SAM_STORE": "MONGO"}, storage.STORE_MONGO),
    ({"SAM_STORE": "unknown"}, storage.STORE_SQLITE),
])
def test_resolve_store_kind(env, expected):
    assert storage.resolve_store_kind(env) == expected


def test_storage_bundle_sqlite_health_and_close(tmp_path):
    db_file = tmp_path / "sam.db"
    bundle = storage.create_sqlite_bundle(db_file)
    try:
        assert bundle.kind == storage.STORE_SQLITE
        assert bundle.ready is True
        bundle.health_probe()
        assert db_file.exists()
    finally:
        bundle.close()


def test_storage_bundle_mongo_none_fails_health():
    bundle = storage.create_mongo_bundle(None)
    assert bundle.kind == storage.STORE_MONGO
    assert bundle.ready is False
    with pytest.raises(ConnectionError):
        bundle.health_probe()


def test_catalog_contract(backend_db):
    created = catalog.upsert(backend_db, "person", "Alice", {"display_name": "Алиса", "role": "host"})
    assert created["name"] == "alice"
    assert catalog.get(backend_db, "person", "ALICE")["display_name"] == "Алиса"

    catalog.register_device(backend_db, "HomePC", "127.0.0.1", {"capabilities": ["voice", "screen"]})
    catalog.heartbeat(backend_db, "HomePC", presence_score=0.9)
    online = catalog.get_online_devices(backend_db)
    assert len(online) == 1
    assert catalog.get_best_device(backend_db, capability="voice")["name"] == "homepc"

    catalog.mark_offline(backend_db, "HomePC")
    assert catalog.get(backend_db, "device", "HomePC")["online"] is False
    assert len(catalog.list_all(backend_db)) == 2
    assert catalog.delete(backend_db, "person", "alice") is True
    assert catalog.get(backend_db, "person", "alice") is None


def test_tasks_contract(backend_db):
    tasks.ensure_indexes(backend_db)
    t = tasks.new_task("Проверить почту", "workpc", stages=[{"name": "s0", "action": {"tool": "noop"}}])
    tid = tasks.save_task(backend_db, t)
    assert tasks.get_task(backend_db, tid)["description"] == "Проверить почту"
    assert tasks.find_task(backend_db, tid[:8])["id"] == tid

    tasks.mark_task_running(backend_db, tid)
    assert tasks.get_task(backend_db, tid)["status"] == "running"

    tasks.update_stage(backend_db, tid, 0, {"status": "done"})
    tasks.advance_stage(backend_db, tid, 1)
    updated = tasks.add_question(backend_db, tid[:8], "Удалять спам?")
    assert updated["current_stage"] == 1
    assert updated["stages"][0]["status"] == "done"
    assert updated["questions"][0]["text"] == "Удалять спам?"

    assert len(tasks.list_tasks(backend_db, device="workpc")) == 1
    assert len(tasks.list_pending_tasks(backend_db, device="workpc")) == 1
    assert tasks.recent_for_monitor(backend_db, 5)[0]["task_id"] == tid[:8]

    assert tasks.cancel_task(backend_db, tid[:8]) is True
    assert tasks.get_task(backend_db, tid)["status"] == "cancelled"
    assert len(tasks.list_finished_since(backend_db, datetime.utcnow() - timedelta(minutes=5))) == 1


def test_tasks_sqlite_purge_expired():
    store = SqliteStore(":memory:")
    try:
        t = tasks.new_task("Старая", "workpc")
        t["expires_at"] = datetime.utcnow() - timedelta(minutes=1)
        tasks.save_task(store, t)
        assert tasks_store.purge_expired(store) == 1
        assert tasks.get_task(store, t["id"]) is None
    finally:
        store.close()


def test_worker_session_contract(backend_db):
    worker_session.ensure_indexes(backend_db)
    tid = "abcdef12-0000-0000-0000-000000000001"
    ok = worker_session.save_session(
        backend_db, tid, device="workpc", description="test",
        messages=[{"role": "user", "content": "hi"}], parent_session="voice",
    )
    assert ok is True
    assert worker_session.load_session(backend_db, tid)["description"] == "test"
    assert worker_session.find_by_prefix(backend_db, "abcdef12")["_id"] == tid
    assert len(worker_session.list_idle(backend_db, parent_session="voice")) == 1

    worker_session.mark_running(backend_db, tid)
    assert worker_session.load_session(backend_db, tid)["status"] == "running"
    worker_session.mark_idle(backend_db, tid, messages=[{"role": "assistant", "content": "done"}])
    assert worker_session.load_session(backend_db, tid)["messages"][0]["content"] == "done"
    worker_session.mark_dead(backend_db, tid)
    assert worker_session.load_session(backend_db, tid)["status"] == "dead"


@pytest.mark.asyncio
async def test_deferred_tasks_contract(backend_db):
    first = deferred_tasks.enqueue(backend_db, {"description": "task 1", "steps": 5})
    deferred_tasks.enqueue(backend_db, {"description": "task 2", "steps": 5})
    assert deferred_tasks.pending_count(backend_db) == 2

    async def launch(params):
        return {"status": "ok", "task_id": "t-1"}

    started = await deferred_tasks.run_ready(backend_db, lambda d, s: (True, ""), launch, limit=1)
    assert started == [first]
    assert deferred_tasks.pending_count(backend_db) == 1


def test_self_config_contract(backend_db):
    cfg = SelfConfig(backend_db)
    ok, _ = cfg.tune("voice_speed", 1.35)
    assert ok is True
    reloaded = SelfConfig(backend_db)
    assert reloaded.get("voice_speed") == pytest.approx(1.35)


def test_sqlite_dream_lock_and_workflow_store():
    store = SqliteStore(":memory:")
    try:
        now = datetime(2026, 12, 16, 4, 0, 0)
        lock = runtime_stores.SqliteDreamLock(store)
        assert lock.last_run() is None
        assert lock.acquire(now) is True
        assert lock.acquire(now + timedelta(minutes=10)) is False
        lock.release(now + timedelta(minutes=15))
        assert lock.last_run() == now + timedelta(minutes=15)
        assert lock.acquire(now + timedelta(minutes=20)) is True

        wf = runtime_stores.SqliteWorkflowStore(store)
        t0 = datetime(2026, 12, 16, 4, 0, 0, tzinfo=timezone.utc)
        assert wf.acquire_lease("gw-1", t0, 60) is True
        assert wf.acquire_lease("gw-2", t0 + timedelta(seconds=10), 60) is False
        assert wf.acquire_lease("gw-1", t0 + timedelta(seconds=10), 60) is True
        wf.advance("morning", t0 + timedelta(hours=1), t0)
        wf.set_gate("morning", "abc123")
        all_wf = wf.load_all()
        assert "morning" in all_wf
        assert all_wf["morning"]["gate"] == "abc123"
    finally:
        store.close()


def test_sqlite_event_bus_and_session_purge():
    store = SqliteStore(":memory:")
    try:
        repo = SqliteSessionRepo(store)
        bus = EventBus()
        bus.set_db(store)
        bus.emit("user_message", {"session": "task:deadbeef", "content": "привет"})
        bus.emit("assistant_reply", {"session": "task:deadbeef", "content": "готово"})
        msgs = repo.get_recent("task:deadbeef", limit=10)
        assert [m["content"] for m in msgs] == ["привет", "готово"]

        assert session_purge.exists(store, "task:deadbeef") is True
        assert session_purge.dead_agent_sessions(
            store, datetime.utcnow() + timedelta(hours=48), timedelta(hours=24)
        ) == ["task:deadbeef"]
        gone = session_purge.purge(store, "task:deadbeef")
        assert gone.get("sessions") == 2
        assert session_purge.exists(store, "task:deadbeef") is False
    finally:
        store.close()
