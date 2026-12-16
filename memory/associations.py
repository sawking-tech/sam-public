"""Система ассоциаций на входе (бывший `gateway/recall.py`, SAM-101, ADR-018, ADR-031, #56).

Подбор релевантных фактов памяти до развилки основной модели: идёт вместе со входом, а опоздавшие
ассоциации догоняют отдельной записью без блокировки хода. Логика не знает про файлы и сокеты:
поиск и доставка передаются параметрами из корня композиции.
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Callable

from common.env import env_float, env_int

# Срок поиска до входа. Имя переменной прежнее: срок общий для всех входов.
TIMEOUT_S = env_float("VOICE_RAG_TIMEOUT_S", 1.5)
# Мягкое самоустранение при падении бэкенда ассоциаций (эмбеддер/Qdrant/БД, #59)
COOLDOWN_S = env_float("SAM_ASSOCIATIONS_COOLDOWN_S", 30.0)
FAIL_THRESHOLD = env_int("SAM_ASSOCIATIONS_FAIL_THRESHOLD", 2)
FACTS = "facts"            # поле фактов в записи deliver и в тике
LATE_SOURCE = "rag"        # source записи с ассоциациями к уже доставленному входу
# Тик должен читаться глазами: длинная заметка памяти режется, суть в начале. 240 знаков - две-три фразы
FACT_CHARS = env_int("SAM_RECALL_FACT_CHARS", 240)
# Цитата фразы в записи ассоциаций: по ней видно, к чему факты, даже если время входа не совпало с тиком
PHRASE_CHARS = 80
_BULLET = "- "


@dataclass
class Found:
    facts: str                                # успевшие факты строками «- факт»; пусто - нет или не успели
    late: asyncio.Future | None = None        # поиск, не успевший к сроку; None - успел, упал или не нужен


class AssociationCircuit:
    """Мягкое самоустранение системы ассоциаций при недоступности бэкенда (#59).

    После `fail_threshold` подряд сбоев или таймаутов открывает короткий cooldown (`cooldown_s`),
    чтобы каждый ход не висел на таймауте. По истечении cooldown пробует снова автоматически.
    """

    def __init__(
        self,
        *,
        fail_threshold: int = FAIL_THRESHOLD,
        cooldown_s: float = COOLDOWN_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.fail_threshold = max(1, int(fail_threshold))
        self.cooldown_s = max(0.0, float(cooldown_s))
        self._clock = clock
        self._failures = 0
        self._open_until = 0.0

    def is_open(self) -> bool:
        return self._open_until > 0.0 and self._clock() < self._open_until

    def record_success(self) -> None:
        self._failures = 0
        self._open_until = 0.0

    def record_failure(self) -> None:
        self._failures += 1
        if self._failures >= self.fail_threshold and self.cooldown_s > 0.0:
            self._open_until = self._clock() + self.cooldown_s

    def reset(self) -> None:
        self.record_success()


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def fact_lines(facts: str, max_chars: int = FACT_CHARS) -> list[str]:
    """Факты для тика: по строке на факт, без маркера списка, длинный обрезан."""
    out = []
    for line in facts.splitlines():
        line = line.strip()
        if line.startswith(_BULLET):
            line = line[len(_BULLET):].strip()
        if line:
            out.append(line if len(line) <= max_chars else line[:max_chars - 1].rstrip() + "…")
    return out


def _result(task: asyncio.Future) -> str:
    if task.cancelled():
        return ""
    exc = task.exception()
    if exc is not None:
        print(f"[Associations] поиск ассоциаций упал, вход без него: {exc}")
        return ""
    return task.result() or ""


async def search_in_time(
    search: Callable[[str, int], str],
    query: str,
    limit: int,
    timeout_s: float,
    *,
    circuit: AssociationCircuit | None = None,
) -> Found:
    """Поиск в потоке не дольше срока: эмбеддер, Qdrant и хранилище синхронны (SAM-74). Опоздавший поиск не
    отменяется - его итог в Found.late. При открытом `circuit` мгновенно возвращает пустой результат."""
    if not query or (circuit is not None and circuit.is_open()):
        return Found("")
    task = asyncio.ensure_future(asyncio.to_thread(search, query, limit))
    done, _ = await asyncio.wait({task}, timeout=timeout_s)
    if not done:
        print(f"[Associations] память не успела за {timeout_s:g} с, вход уходит без неё")
        if circuit is not None:
            circuit.record_failure()
        return Found("", late=task)
    if task.cancelled() or task.exception() is not None:
        if circuit is not None:
            circuit.record_failure()
    elif circuit is not None:
        circuit.record_success()
    return Found(_result(task))


def late_record(facts: str, at: str, phrase: str, session: str) -> dict:
    """Запись ассоциаций к уже доставленному входу: at - время входа, phrase - его начало."""
    return {"source": LATE_SOURCE, "at": at, "phrase": phrase[:PHRASE_CHARS], "session": session,
            FACTS: fact_lines(facts)}


def hand_over(deliver: Callable[[dict], None], found: Found, *, message: dict | None, at: str, phrase: str,
              session: str) -> None:
    """Вход и найденные ассоциации - модели вне шлюза."""
    if message is not None:
        deliver({"ts": at, **message, **({FACTS: fact_lines(found.facts)} if found.facts else {})})
    elif found.facts:
        deliver(late_record(found.facts, at, phrase, session))
    if found.late is not None:
        def _catch_up(task: asyncio.Future) -> None:
            facts = _result(task)
            if facts:
                deliver(late_record(facts, at, phrase, session))
        found.late.add_done_callback(_catch_up)


async def at_input(model, search: Callable[[str, int], str], query: str, *, limit: int, timeout_s: float,
                   at: str, phrase: str, session: str, message: dict | None = None) -> str:
    """Поиск ассоциаций на входе, до развилки основной модели.
    Модели вне шлюза вход и факты уходят в её deliver; возвращает успевшие факты - контекст модели в шлюзе."""
    found = await search_in_time(search, query, limit, timeout_s)
    if not model.in_gateway:
        hand_over(model.deliver, found, message=message, at=at, phrase=phrase, session=session)
    elif found.late is not None:
        found.late.add_done_callback(_result)
    return found.facts
