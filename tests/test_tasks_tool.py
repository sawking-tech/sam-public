"""get_tasks (gateway/tools/tasks.py) на настоящем gateway.tasks поверх mongomock."""
from datetime import datetime, timedelta

import pytest

from gateway import tasks
from gateway.tools import tasks as tasks_tool

TASKS = [
    # (id, статус, описание, возраст в минутах, устройство)
    ("freshrun", "running", "свежая задача", 5, "workpc"),
    ("stuckrun", "running", "застрявшая задача", 120, "workpc"),
    ("vikarun1", "pending", "задача на ноутбуке", 5, "pc2"),
    ("olddone1", "done", "готовая утром", 240, "workpc"),
    ("ancient1", "done", "позавчерашняя", 60 * 48, "workpc"),
]
FULL, EMPTY, NO_MONGO = "full", "empty", "no_mongo"


def _fill(db):
    for tid, status, desc, age, device in TASKS:
        task = tasks.new_task(desc, device)
        task.update(id=tid + "-0000-0000-0000-000000000000", status=status,
                    created_at=datetime.utcnow() - timedelta(minutes=age))
        tasks.save_task(db, task)


@pytest.mark.parametrize("db, params, shown, hidden", [
    (FULL, {}, ["freshrun", "vikarun1", "Закончились за 24 ч", "olddone1"], ["stuckrun", "ancient1"]),   # застрявшая скрыта, сутки закончившихся видны
    (FULL, {"status": "done"}, ["olddone1"], ["freshrun"]),                 # старая done видна
    (FULL, {"device": "pc2"}, ["vikarun1"], ["freshrun"]),
    (FULL, {"status": "failed"}, ["Нет задач со статусом 'failed'"], []),
    (EMPTY, {}, ["Нет ни идущих задач, ни закончившихся за 24 ч"], []),
    (NO_MONGO, {}, ["MongoDB недоступен"], []),
])
def test_get_tasks_shows_fresh_and_hides_stuck(mongo_db, db, params, shown, hidden):
    if db == FULL:
        _fill(mongo_db)
    text = tasks_tool.get_tasks_impl(params, None if db == NO_MONGO else mongo_db, tasks)
    assert all(s in text for s in shown) and not any(h in text for h in hidden)


def test_sqlite_task_helpers_support_update_inc_and_name_lookup(tmp_path):
    """Обновление полей/счётчиков и поиск по имени работают на SqliteStore без обращения к _db.tasks."""
    from gateway.sqlite_store import SqliteStore

    store = SqliteStore(tmp_path / "tasks.db")
    t0 = datetime(2026, 12, 18, 1, 0)
    old_done = {**tasks.new_task("старая", "pc"), "id": "aaaa0001-0000-0000-0000-000000000000",
                "name": "worker_a", "status": "done", "created_at": t0}
    new_run = {**tasks.new_task("свежая", "pc"), "id": "bbbb0002-0000-0000-0000-000000000000",
               "name": "worker_a", "status": "running", "created_at": t0 + timedelta(minutes=5)}
    cancelled = {**tasks.new_task("отменённая", "pc"), "id": "cccc0003-0000-0000-0000-000000000000",
                 "name": "worker_b", "status": "cancelled", "created_at": t0 + timedelta(minutes=10)}
    for item in (old_done, new_run, cancelled):
        tasks.save_task(store, item)

    assert tasks.find_task_by_name(store, "worker_a", statuses=("pending", "running", "done"))["id"] == new_run["id"]
    assert tasks.find_task_by_name(store, "worker_b", statuses=("pending", "running", "done")) is None
    assert [t["id"] for t in tasks.list_tasks_by_statuses(store, ("pending", "running", "done"), limit=5)] == [
        new_run["id"], old_done["id"]
    ]
    assert [t["id"] for t in tasks.recent_task_names(store, limit=2)] == [cancelled["id"], new_run["id"]]

    assert tasks.update_task_fields(store, new_run["id"], fields={"source": "openai", "model": "gpt"}, inc={"effort_changes": 1})
    assert tasks.update_task_fields(store, new_run["id"], inc={"effort_changes": 1})
    updated = tasks.get_task(store, new_run["id"])
    assert updated["source"] == "openai" and updated["model"] == "gpt" and updated["effort_changes"] == 2
    store.close()


def test_impl_send_to_task_suggests_similar_name_on_sqlite(monkeypatch, tmp_path):
    """_impl_send_to_task по name на SqliteStore возвращает подсказку без AttributeError SqliteStore.tasks."""
    from gateway import agent
    from gateway.sqlite_store import SqliteStore

    store = SqliteStore(tmp_path / "agent_tasks.db")
    t = {**tasks.new_task("починить вкладки", "workpc"), "id": "dddd0004-0000-0000-0000-000000000000",
         "name": "rename_tabs", "status": "running"}
    tasks.save_task(store, t)
    monkeypatch.setattr(agent, "_db", store)
    monkeypatch.setattr(agent, "_mongo_ok", True)

    reply = agent._impl_send_to_task({"name": "rename_tab", "message": "проверь"})
    store.close()
    assert "Не нашёл задачу с name='rename_tab'" in reply
    assert "rename_tabs" in reply and "dddd0004" in reply
