"""Тесты архитектуры и нейминга пакета `memory/` (#56, ADR-031)."""
from __future__ import annotations

from pathlib import Path

from cortex.supervisor import recovery_agent
from gateway import recall as legacy_recall
from gateway.repos import (
    archive_repo as legacy_archive,
    dialogue_notes_repo as legacy_notes,
    memory_repo as legacy_memory,
    meta_repo as legacy_meta,
    session_repo as legacy_session,
)
from memory import (
    ArchiveRepo,
    ContextJournal,
    ContextThreadRepo,
    DialogueNotesRepo,
    MemoryRepo,
    SessionMetaRepo,
    SessionRepo,
    associations,
)
from memory.repos import EVENTS_CHANNEL, THOUGHTS_CHANNEL


def test_canonical_memory_exports_and_backward_compatible_aliases(tmp_path: Path):
    assert ContextJournal is recovery_agent.RecoverySessionStore
    assert ContextThreadRepo is SessionRepo is legacy_session.SessionRepo
    assert MemoryRepo is legacy_memory.MemoryRepo
    assert ArchiveRepo is legacy_archive.ArchiveRepo
    assert SessionMetaRepo is legacy_meta.SessionMetaRepo
    assert DialogueNotesRepo is legacy_notes.DialogueNotesRepo
    assert associations is legacy_recall
    assert EVENTS_CHANNEL == "events" and THOUGHTS_CHANNEL == "thoughts"

    journal = ContextJournal(tmp_path)
    ids = journal.append([{"role": "user", "content": "ping"}])
    assert len(ids) == 1
    assert journal.peek_tail(1)[0]["id"] == ids[0]
    assert journal.evict_acked(ids) == 1
    assert journal.peek_tail(1) == []
