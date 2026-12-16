"""Фабрика провайдера хранилища SAM (ADR-029, #15): SQLite (WAL + JSON1) по умолчанию, MongoDB опционально.

Граница провайдера: остальной код работает с `StorageBundle` (8 репозиториев), не зная о движке БД.
Подключение сетевого провайдера (PostgreSQL, MongoDB) добавляется новой веткой фабрики без правки бизнес-логики.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .repos import (
    ArchiveRepo,
    DialogueNotesRepo,
    MemoryRepo,
    SessionMetaRepo,
    SessionRepo,
    TokenUsageRepo,
)
from .repos.soul_repo import SoulRepo
from .repos.sqlite import (
    SqliteArchiveRepo,
    SqliteDialogueNotesRepo,
    SqliteMemoryRepo,
    SqliteSessionMetaRepo,
    SqliteSessionRepo,
    SqliteSoulRepo,
    SqliteTaskRunsRepo,
    SqliteTokenUsageRepo,
)
from .repos.task_runs_repo import TaskRunsRepo
from .sqlite_store import SqliteStore, default_db_path

STORE_ENV = "SAM_STORE"
STORE_SQLITE = "sqlite"
STORE_MONGO = "mongo"
VALID_STORES = frozenset({STORE_SQLITE, STORE_MONGO})


def resolve_store_kind(environ=None) -> str:
    """Возвращает активный провайдер хранилища (`sqlite` по умолчанию, `mongo` при явном задании)."""
    env = os.environ if environ is None else environ
    raw = env.get(STORE_ENV, "").strip().lower()
    if raw in VALID_STORES:
        return raw
    return STORE_SQLITE


@dataclass
class StorageBundle:
    kind: str
    ready: bool
    session_repo: Any
    archive_repo: Any
    meta_repo: Any
    memory_repo: Any
    dialogue_notes_repo: Any
    token_usage_repo: Any
    task_runs_repo: Any
    soul_repo: Any
    sqlite_store: SqliteStore | None = None
    mongo_db: Any = None

    def health_probe(self) -> None:
        if self.kind == STORE_SQLITE:
            if self.sqlite_store is None:
                raise ConnectionError("SQLite-хранилище не инициализировано")
            self.sqlite_store.fetchone("SELECT 1")
            return
        if self.mongo_db is None:
            raise ConnectionError("MongoDB недоступна при старте gateway")
        self.mongo_db.client.admin.command("ping")

    def close(self) -> None:
        if self.sqlite_store is not None:
            self.sqlite_store.close()


def create_sqlite_bundle(
    path: Path | str | None = None,
    *,
    scrub: Callable[[Any], Any] | None = None,
    dialogue_notes_max_age_s: float = 3600.0,
    soul_history_limit: int = 20,
) -> StorageBundle:
    store = SqliteStore(path if path is not None else default_db_path())
    return StorageBundle(
        kind=STORE_SQLITE,
        ready=True,
        session_repo=SqliteSessionRepo(store, scrub=scrub),
        archive_repo=SqliteArchiveRepo(store),
        meta_repo=SqliteSessionMetaRepo(store),
        memory_repo=SqliteMemoryRepo(store),
        dialogue_notes_repo=SqliteDialogueNotesRepo(store, dialogue_notes_max_age_s),
        token_usage_repo=SqliteTokenUsageRepo(store),
        task_runs_repo=SqliteTaskRunsRepo(store),
        soul_repo=SqliteSoulRepo(store, soul_history_limit),
        sqlite_store=store,
    )


def create_mongo_bundle(
    db: Any,
    *,
    scrub: Callable[[Any], Any] | None = None,
    dialogue_notes_max_age_s: float = 3600.0,
    soul_history_limit: int = 20,
    soul_connect: Callable[[], Any] | None = None,
) -> StorageBundle:
    token_repo = TokenUsageRepo(db)
    task_runs = TaskRunsRepo(db)
    if db is not None:
        token_repo.ensure_indexes()
        task_runs.ensure_indexes()
    return StorageBundle(
        kind=STORE_MONGO,
        ready=db is not None,
        session_repo=SessionRepo(db, scrub=scrub),
        archive_repo=ArchiveRepo(db),
        meta_repo=SessionMetaRepo(db),
        memory_repo=MemoryRepo(db),
        dialogue_notes_repo=DialogueNotesRepo(db, dialogue_notes_max_age_s),
        token_usage_repo=token_repo,
        task_runs_repo=task_runs,
        soul_repo=SoulRepo(db, soul_history_limit, connect=soul_connect),
        mongo_db=db,
    )
