"""SAM-97: сжатие ставится при записи реплики в историю при любой основной модели, его состояние видно в /health."""
import asyncio
from datetime import datetime, timedelta

import pytest

from gateway import compression
from gateway.compression_watch import CompressionWatch
from gateway.event_bus import EventBus
from gateway.repos.archive_repo import ArchiveRepo
from gateway.repos.session_repo import SessionRepo
from tests.fakes_core import app_client  # noqa: F401  фикстура

_ORIG_BUILD_BUCKET_MATRIX = compression.build_bucket_matrix


@pytest.fixture(autouse=True)
def pin_legacy_matrix_30(monkeypatch):
    """Фиксирует матрицу L=30, B3=5 для сценариев наблюдателя, рассчитанных на 30 сообщений."""
    monkeypatch.setattr(compression, "HISTORY_LIMIT", 30)
    monkeypatch.setattr(compression, "B3_MAX_MSGS", 5)
    monkeypatch.setattr(compression, "CEILING_MSGS", 30)
    monkeypatch.setattr(
        compression,
        "build_bucket_matrix",
        lambda limit=30, b3_max=5, b0_pct=compression.B0_SHARE_PCT,
               evict_pct=compression.EVICT_PCT, raw_spec=None: _ORIG_BUILD_BUCKET_MATRIX(
            limit=limit, b3_max=b3_max, b0_pct=b0_pct, evict_pct=evict_pct, raw_spec=raw_spec
        ),
    )


class _Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


def _watch(db, scheduled, busy=(), **kw):
    """Наблюдатель на mongomock; постановка записывает (сессия, сразу ли) и не запускает сжатие."""
    def _schedule(sid, urgent):
        scheduled.append((sid, urgent))
        return True
    return CompressionWatch(SessionRepo(db).get_all_for_compression, ArchiveRepo(db).last_compressed_at,
                            _schedule, in_progress=lambda sid: sid in busy, **kw)


def _bus(db, watch):
    bus = EventBus()
    bus.set_db(db)
    bus.set_history_listener(watch.on_history_write)
    return bus


def _talk(bus, session, pairs, text="коротко"):
    """Разговор без хода модели шлюза: фраза человека и ответ основной модели вне шлюза (POST .../reply)."""
    for i in range(pairs):
        bus.emit("user_message", {"content": f"{text} {i}", "session": session})
        bus.emit("assistant_reply", {"content": f"<voice>{text} {i}</voice>", "session": session,
                                     "source": "observer"})


# ─── постановка при записи в историю ──────────────────────────────────────────

def _talk_then(pairs, text="коротко", session="voice"):
    return lambda bus: _talk(bus, session, pairs, text)


def _worker_and_system(bus):
    for i in range(40):
        bus.emit("tool_call", {"name": "mcp_call", "args": {}, "session": "task:abcd1234"})
        bus.emit("user_message", {"content": f"[TASK_DONE] {i}", "session": "voice", "system": True})


def _warm_talk_then(pairs, session="voice"):
    """Тёплый тред: 1 сводка в B1 (B0 ужимается до квоты B0=6) + pairs пар реплик."""
    def _write(bus):
        bus._db.sessions.insert_one({
            "_id": "sum-warm-b1", "session_id": session, "role": "summary",
            "is_summary": True, "compression_level": 1, "content": "ранний контекст",
            "timestamp": datetime(2026, 10, 10, 0, 1), "msg_id": "sum-warm-b1",
        })
        _talk(bus, session, pairs)
    return _write


@pytest.mark.parametrize("busy, write, expected", [
    # Холодный старт (B1..B3 пусты, L=30): 20 сообщений <= 30 — всё в кэше без сжатия
    ((), _talk_then(10), []),
    # Тёплый тред (есть B1, всего < 30): 4 пары (7-я и 8-я записи > квоты B0=6) — ставится сжатие в паузе
    ((), _warm_talk_then(4), [("voice", False), ("voice", False)]),
    # уже ждёт паузы - вторая постановка не нужна
    ({"voice"}, _talk_then(20), []),
    # воркер и системные записи сжатие не ставят
    ((), _worker_and_system, []),
    # потолок холодного старта по счёту: на 30-й записи (L=30) ставится urgent
    ((), _talk_then(15), [("voice", True)]),
    # потолок холодного старта по токенам: 6 сообщений по ~2000 токенов (>= 6000 ток.)
    ((), _talk_then(3, text="слово " * 1100), "urgent-last"),
], ids=["inside-window", "chunk-beyond-window", "already-waiting", "worker-and-system", "ceiling-by-count",
        "ceiling-by-tokens"])
async def test_history_write_schedules_compression(mongo_db, busy, write, expected):
    scheduled = []
    write(_bus(mongo_db, _watch(mongo_db, scheduled, busy=busy)))
    if expected == "urgent-last":
        assert scheduled and scheduled[-1] == ("voice", True)
    else:
        assert scheduled == expected


# ─── состояние для /health ────────────────────────────────────────────────────

class _GateClock(_Clock):
    async def sleep(self, seconds):
        self.t += seconds
        await asyncio.sleep(0)


async def test_compression_status_is_shown_in_health(mongo_db, app_client, monkeypatch):
    # Ожидание, ошибка и последнее сжатие по ручным часам наблюдателя
    clock, now = _Clock(), datetime(2026, 10, 10, 1, 0)
    watch = _watch(mongo_db, [], clock=clock, now=lambda: now)
    _talk(_bus(mongo_db, watch), "voice", 15)
    ArchiveRepo(mongo_db).col.insert_one({"session_id": "voice", "archive_reason": "compressed",
                                          "archived_at": now - timedelta(minutes=37)})
    watch.waiting("voice")
    clock.t += 40
    voice = watch.status()["sessions"]["voice"]
    assert (voice["pending_msgs"], voice["above_ceiling"], voice["waiting_s"]) == (30, True, 40)
    assert voice["last_ok"] == "2026-10-10T00:23:00Z" and voice["last_ok_ago_s"] == 37 * 60
    watch.started("voice")
    watch.finished("voice", "LLM down")
    voice = watch.status()["sessions"]["voice"]
    assert (voice["waiting_s"], voice["running_s"], voice["last_error"]) == (None, None, "LLM down")
    watch.finished("voice", None)
    assert watch.status()["sessions"]["voice"]["last_error"] is None

    # Через настоящий планировщик: ворота закрыты - «ждёт», после предела - сжато и не ждёт
    from gateway.idle_gate import IdleGate
    gate_clock = _GateClock()
    gate = IdleGate(idle_s=60, clock=gate_clock, poll_s=1, sleep=gate_clock.sleep, timer=gate_clock)

    async def _llm():
        return {"model": "m"}

    async def _compress(*a, **kw):
        return "ok"

    def _schedule(sid, urgent):
        return compression.schedule_background_compression(
            sid, _llm, session_repo=None, archive_repo=None, meta_repo=None, summarizer=None,
            is_trivial_summary=lambda s: False, gate=gate, urgent=urgent, idle_max_s=120,
            status=real, compress=_compress)
    real = CompressionWatch(SessionRepo(mongo_db).get_all_for_compression,
                            ArchiveRepo(mongo_db).last_compressed_at, _schedule)
    gate.touch()
    # Тёплый тред с 1 сводкой B1 и 8 сырыми > B0 (6), но < L (30) -> ждёт паузы у ворот
    mongo_db.sessions.insert_one({
        "_id": "s-real-sum", "session_id": "s-real", "role": "summary",
        "is_summary": True, "compression_level": 1, "content": "начало",
        "timestamp": datetime(2026, 10, 10, 0, 1), "msg_id": "s-real-sum",
    })
    _talk(_bus(mongo_db, real), "s-real", 4)
    await asyncio.sleep(0)
    assert real.status()["sessions"]["s-real"]["waiting_s"] is not None
    await next(t for t in asyncio.all_tasks() if t.get_name() == "compress:s-real")
    assert real.status()["sessions"]["s-real"]["waiting_s"] is None
    assert not compression.in_progress("s-real")

    # Раздел compression в /health
    from gateway import main

    async def _best_llm(*a, **kw):
        return {"source": "test", "model": "m"}
    client, _ = app_client
    monkeypatch.setattr(main, "get_best_llm", _best_llm)
    monkeypatch.setattr(main, "_health_probes", lambda: {})
    monkeypatch.setattr(main, "compression_watch", watch)
    body = client.get("/health").json()
    assert body["compression"]["limit"] == compression.HISTORY_LIMIT
    assert body["compression"]["max_tokens"] > 0
    assert len(body["compression"]["buckets"]) == 4
    assert all({"level", "max_msgs", "max_tokens", "evict_pct"} <= set(b) for b in body["compression"]["buckets"])
    assert "ceiling_msgs" not in body["compression"] and "ceiling_tokens" not in body["compression"]
    assert body["compression"]["sessions"]["voice"]["pending_msgs"] == 30
    assert body["compression"]["sessions"]["voice"]["total_msgs"] == 30
    assert len(body["compression"]["sessions"]["voice"]["buckets"]) == 4


# ─── лавина реплик ────────────────────────────────────────────────────────────

async def _avalanche(mongo_db, writes: int, every_s: float, **watch_kw) -> tuple[list[int], int]:
    """Поток записей через реальную постановку и сжатие без ворот;
    проход успевает закончиться до следующей записи. Возвращает (размеры кусков, число проходов)."""
    from gateway.repos.meta_repo import SessionMetaRepo
    clock, calls, passes = _Clock(), [], [0]
    repo, archive = SessionRepo(mongo_db), ArchiveRepo(mongo_db)
    archive.ensure_indexes()

    async def _llm():
        return {"model": "m"}

    async def _summ(messages, llm_config, prior):
        calls.append(len(messages))
        return f"сводка {len(calls)}"

    async def _merge(items, llm_config, background):
        return f"блок {len(items)}"

    def _schedule(sid, urgent):
        ok = compression.schedule_background_compression(
            sid, _llm, session_repo=repo, archive_repo=archive, meta_repo=SessionMetaRepo(mongo_db),
            summarizer=_summ, merger=_merge, is_trivial_summary=lambda s: False,
            urgent=urgent, status=watch)
        if ok:
            passes[0] += 1
        return ok
    watch = CompressionWatch(repo.get_all_for_compression, archive.last_compressed_at, _schedule,
                             clock=clock, **watch_kw)
    bus = _bus(mongo_db, watch)
    try:
        for i in range(writes):
            words = " ".join(f"w{i}x{j}" for j in range(50))   # ~100 токенов, свои слова: дедуп не трогает
            bus.emit("user_message" if i % 2 else "assistant_reply", {"content": words, "session": "voice"})
            while compression.in_progress("voice"):
                await asyncio.sleep(0)
            clock.t += every_s
    finally:
        compression._compress_in_progress.clear()
        compression._failed_at.clear()
        compression._compress_hashes.clear()
    return calls, passes[0]


@pytest.mark.parametrize("watch_kw, few", [
    # 200 записей по ~100 токенов каждые 3 с: с мин. паузой проходов <= 25, матрица держит тред <= L
    ({}, True),
    # без паузы между проходами: срабатываний существенно больше
    ({"min_gap_s": 0}, False),
], ids=["with-gap", "without-gap"])
async def test_avalanche_of_writes_compresses_in_few_passes(mongo_db, watch_kw, few):
    calls, passes = await _avalanche(mongo_db, 200, every_s=3.0, **watch_kw)
    assert calls
    visible = SessionRepo(mongo_db).get_all_for_compression("voice")
    pending, _ = compression.pending_tail(visible)
    if few:
        assert passes <= 25
        assert len(visible) <= compression.HISTORY_LIMIT
        assert pending < compression.HISTORY_LIMIT
    else:
        assert passes > 30


async def test_above_ceiling_schedules_urgent_even_when_needs_compression_is_false(mongo_db):
    """Если пачка linger-скиллов (>= L=30) сидит в окне и needs_compression=False, потолок всё равно ставит urgent."""
    for i in range(compression.HISTORY_LIMIT):
        mongo_db.sessions.insert_one({
            "_id": f"sk{i}", "session_id": "voice", "role": "tool", "tool_name": "load_skill",
            "content": "инструкция", "linger": True, "timestamp": datetime(2026, 10, 10, 1, i),
        })
    scheduled = []
    watch = _watch(mongo_db, scheduled)
    assert watch.on_history_write("voice") is True
    assert scheduled == [("voice", True)]


async def test_above_ceiling_duration_is_tracked_and_cleared(mongo_db):
    """above_ceiling_s накапливается пока матрица перегружена и сбрасывается в None, когда упала ниже."""
    clock = _Clock()
    watch = _watch(mongo_db, [], clock=clock)
    bus = _bus(mongo_db, watch)
    _talk(bus, "voice", compression.HISTORY_LIMIT // 2)  # ровно потолок L=30
    assert watch.status()["sessions"]["voice"]["above_ceiling"] is True
    assert watch.status()["sessions"]["voice"]["above_ceiling_s"] == 0

    clock.t += 420
    st = watch.status()["sessions"]["voice"]
    assert st["above_ceiling"] is True and st["above_ceiling_s"] == 420

    # Убираем сообщения ниже потолка и завершаем сжатие
    mongo_db.sessions.delete_many({"session_id": "voice"})
    watch.finished("voice", None)
    clock.t += 30
    st2 = watch.status()["sessions"]["voice"]
    assert st2["above_ceiling"] is False and st2["above_ceiling_s"] is None
