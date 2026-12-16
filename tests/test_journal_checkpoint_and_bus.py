"""Тесты EventBus без БД, независимой подписки ContextJournal (Checkpoint+WAL) и AssociationCircuit (#59)."""
from __future__ import annotations

from pathlib import Path

import mongomock
import pytest

from gateway.event_bus import EventBus
from memory import associations
from memory.context_journal import ContextJournal


def test_event_bus_works_without_db_and_context_journal_captures_turns(tmp_path: Path):
    """Без подключённой БД EventBus-клей доставляет события в ContextJournal, и агент не теряет контекст."""
    bus = EventBus()  # db=None
    journal = ContextJournal(tmp_path)
    bus.add_listener(journal.on_bus_event)

    bus.emit("user_message", {"session": "s1", "content": "привет с монитора"})
    bus.emit("assistant_reply", {"session": "s1", "content": "на связи"})
    bus.emit("user_message", {"session": "s1", "content": "фон", "ignore": "фон"})

    summaries, turns = journal.load_with_checkpoint()
    assert summaries == []
    assert [(t["role"], t["content"]) for t in turns] == [
        ("user", "привет с монитора"),
        ("assistant", "на связи"),
    ]


def test_independent_subscribers_ack_marks_wal_and_checkpoint_evicts_only_covered_prefix(tmp_path: Path):
    """Гонка thread_checkpoint(M4) vs thread_ack(M5): M5 не теряется, даже если ACK пришёл до старого чекпоинта."""
    db = mongomock.MongoClient().db
    bus = EventBus()
    journal = ContextJournal(tmp_path)
    bus.add_listener(journal.on_bus_event)
    bus.set_db(db)

    # 1. Прилетает M1 (первый ход) — БД жива, thread_ack помечает M1 как acked=True, но не удаляет до checkpoint
    bus.emit("user_message", {"session": "s1", "content": "первый ход"})
    assert db.sessions.count_documents({"session_id": "s1"}) == 1
    tail_after_m1 = journal.peek_tail(10)
    assert len(tail_after_m1) == 1 and tail_after_m1[0]["acked"] is True
    m1_id = tail_after_m1[0]["id"]
    m1_seq = tail_after_m1[0]["seq"]

    # 2. Пока в фоне собирается чекпоинт на момент M1 (watermark_seq=m1_seq), прилетает M2 и тоже успевает получить ACK!
    bus.emit("user_message", {"session": "s1", "content": "свежий ход во время снапшота"})
    tail_after_m2 = journal.peek_tail(10)
    assert len(tail_after_m2) == 2 and tail_after_m2[1]["acked"] is True
    m2_id = tail_after_m2[1]["id"]
    assert tail_after_m2[1]["seq"] > m1_seq

    # 3. Прилетает запоздавший thread_checkpoint, покрывающий только M1 (watermark_seq=m1_seq)
    bus.notify_listeners(
        "thread_checkpoint",
        {
            "thread_rev": "rev-1",
            "watermark_seq": m1_seq,
            "summaries": ["[03:00] обсудили план"],
            "turns": [{"id": m1_id, "role": "user", "content": "первый ход"}],
        },
    )

    # M1 вычистился из WAL (он уже в чекпоинте), а M2 ОСТАЛСЯ в WAL и НЕ потерялся!
    remaining_wal = journal.peek_tail(10)
    assert [e["id"] for e in remaining_wal] == [m2_id]

    # 4. БД внезапно падает — при восстановлении контекст содержит и M1 (из checkpoint), и M2 (из WAL), без дублей
    bus.set_db(None)
    bus.emit("user_message", {"session": "s1", "content": "БД упала, но мы продолжаем"})
    summaries, turns = journal.load_with_checkpoint()
    assert summaries == ["[03:00] обсудили план"]
    assert [(t["role"], t["content"]) for t in turns] == [
        ("user", "первый ход"),
        ("user", "свежий ход во время снапшота"),
        ("user", "БД упала, но мы продолжаем"),
    ]


async def test_association_circuit_gracefully_steps_aside_and_recovers():
    """Система ассоциаций мягко самоустраняется после fail_threshold сбоев и оживает по истечении cooldown."""
    now = [100.0]
    calls = [0]
    broken = [True]

    def search(query: str, limit: int) -> str:
        calls[0] += 1
        if broken[0]:
            raise RuntimeError("qdrant offline")
        return "- Мурка рыжий"

    circuit = associations.AssociationCircuit(fail_threshold=2, cooldown_s=30.0, clock=lambda: now[0])

    # 2 сбоя подряд открывают circuit
    assert (await associations.search_in_time(search, "кот", 3, 1.0, circuit=circuit)).facts == ""
    assert (await associations.search_in_time(search, "кот", 3, 1.0, circuit=circuit)).facts == ""
    assert calls[0] == 2 and circuit.is_open()

    # Во время cooldown search вообще не вызывается (0 задержки хода)
    assert (await associations.search_in_time(search, "кот", 3, 1.0, circuit=circuit)).facts == ""
    assert calls[0] == 2

    # После cooldown бэкенд ожил -> пробный вызов проходит и закрывает circuit
    now[0] += 35.0
    broken[0] = False
    found = await associations.search_in_time(search, "кот", 3, 1.0, circuit=circuit)
    assert found.facts == "- Мурка рыжий" and not circuit.is_open() and calls[0] == 3
