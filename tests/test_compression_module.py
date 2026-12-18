"""Сжатие истории (SAM-36, SAM-62, SAM-76, SAM-97): настоящий gateway.compression с репозиториями на mongomock.

Подменён только суммаризатор - вызов LLM; признак пустой сводки - настоящий из gateway.prompts."""

import asyncio
import sys
from datetime import datetime, timedelta

import pytest

from gateway import compression, main_model
from gateway.prompts import is_trivial_summary
from gateway.repos import ArchiveRepo, SessionMetaRepo, SessionRepo

T0 = datetime(2026, 10, 10, 12, 0)
LLM = {"model": "fake"}


# ─── Утилиты ──────────────────────────────────────────────────────────────────

def _msg(_id, content, *, role="user", minute=0, session="s1", **extra):
    return {"_id": _id, "session_id": session, "role": role, "content": content,
            "timestamp": T0 + timedelta(minutes=minute), "msg_id": f"m-{_id}", **extra}


def _insert(db, n, text=lambda i: f"m{i}"):
    for i in range(n):
        db.sessions.insert_one(_msg(str(i), text(i), minute=i))


def _summarizer(answer="Сводка", calls=None):
    """Суммаризатор-фальшивка вместо LLM: ответ строкой или исключением, куски - в calls."""
    async def _summ(messages, llm_config, prior_context):
        if calls is not None:
            calls.append(messages)
        if isinstance(answer, BaseException):
            raise answer
        return answer
    return _summ


def _task(session):
    """Задача фонового сжатия сессии (имя ставит schedule_background_compression)."""
    return next(t for t in asyncio.all_tasks() if t.get_name() == f"compress:{session}")


@pytest.fixture(autouse=True)
def reset_state():
    """Хэши сжатых кусков и занятые сессии - состояние модуля на процесс."""
    compression._compress_hashes.clear()
    compression._compress_in_progress.clear()
    compression._failed_at.clear()
    yield
    compression._compress_hashes.clear()
    compression._compress_in_progress.clear()
    compression._failed_at.clear()


@pytest.fixture
def events():
    return []


@pytest.fixture
def deps(mongo_db, events):
    archive = ArchiveRepo(mongo_db)
    archive.ensure_indexes()
    return {
        "session_repo": SessionRepo(mongo_db),
        "archive_repo": archive,
        "meta_repo": SessionMetaRepo(mongo_db),
        "is_trivial_summary": is_trivial_summary,
        "event_emit": lambda kind, data: events.append((kind, data)),
    }


def _three_long(db):
    # Разные темы: иначе дедуп уберёт их как повторы
    topics = ("кот Мурка спит на окне", "рецепт борща со свёклой", "сборка дотнет проекта в райдере")
    for i, topic in enumerate(topics):
        db.sessions.insert_one(_msg(str(i), f"{i} " + f"{topic}. " * 350, minute=i))


# ─── окно, сводка и архив ─────────────────────────────────────────────────────

@pytest.mark.parametrize("fill, force, result_part, summaries, archived, raw_left", [
    (lambda db: _insert(db, 2), False, "Нечего сжимать", 0, 0, 2),
    # Холодный старт (L=30): 29 записей < 30 — всё в кэше без сжатия
    (lambda db: _insert(db, 29), False, "Окно стабильно", 0, 0, 29),
    # 30 записей: 1-й раунд 60% (18->6 B1), 2-й раунд (B0=12>6) 60% (8->3 B1) -> 9 сводок B1, 4 сырых
    (lambda db: _insert(db, 30), False, "Сжато: 26 сообщений → 9 резюме", 9, 26, 4),
    # SAM-62: длинные уходят из окна раньше, последний обмен дословно
    (_three_long, False, "Сжато: 1 сообщений → 1 резюме", 1, 1, 2),
    # force: 8 коротких с подъёмом 60% (5 старых -> 3+2 = 2 резюме, 3 свежих остаются, SAM-97)
    (lambda db: _insert(db, 8), True, "Сжато: 5 сообщений → 2 резюме", 2, 5, 3),
], ids=["not-enough", "window-stable", "one-chunk", "long-leave-first", "force"])
async def test_history_beyond_window_is_summarized_and_archived(
        mongo_db, deps, events, fill, force, result_part, summaries, archived, raw_left):
    fill(mongo_db)
    result = await compression.compress_session_history(
        "s1", LLM, summarizer=_summarizer("ВАЖНО: суть сжата"), force=force, **deps)

    assert result_part in result
    summary_docs = list(mongo_db.sessions.find({"is_summary": True}))
    assert len(summary_docs) == summaries
    assert mongo_db.sessions.count_documents({"is_summary": {"$ne": True}}) == raw_left
    assert mongo_db.sessions_archive.count_documents({}) == archived
    compressed = [d for kind, d in events if kind == "context_compressed"]
    if summaries:
        assert summary_docs[0]["content"] == "ВАЖНО: суть сжата" and summary_docs[0]["compression_level"] == 1
        assert compressed and compressed[0]["session"] == "s1" and compressed[0]["summaries"]
    else:
        assert compressed == []


@pytest.mark.parametrize("msgs, needed", [
    # Холодный старт по токенам: 4 длинных (~2000 tok * 4 = 8000 >= холодной квоты матрицы 6000)
    ([{"role": "user", "content": "слово " * 1100}] * 4, True),
    # 29 коротких < L=30 — стабильно
    ([{"role": "user", "content": "ага, понял"}] * 29, False),
    # 30 коротких == L=30 — триггер холодного старта
    ([{"role": "user", "content": "ага, понял"}] * compression.HISTORY_LIMIT, True),
    # Тёплый тред (есть сводка B1): 7 сырых > B0.max_msgs=6
    ([{"role": "summary", "content": "итог", "compression_level": 1}] + [{"role": "user", "content": "ага"}] * 7, True),
], ids=["cold-tokens-ceiling", "cold-29-stable", "cold-30-overflow", "warm-b0-overflow"])
def test_raw_window_and_threshold_in_tokens(msgs, needed):
    assert compression.needs_compression(msgs) is needed


def test_summaries_are_not_counted_in_the_raw_window():
    # Несколько коротких сводок B1 + немного сырых не вызывают переполнения B0/B1 и не рвут потолок
    short_summaries = [{"role": "summary", "content": "кратко", "compression_level": 1}] * 2
    assert not compression.needs_compression(short_summaries + [{"role": "user", "content": "ага"}] * 4)
    msgs = [{"role": "summary", "content": "x" * 3300, "compression_level": 1}] + [{"role": "user", "content": "ага"}] * 3
    assert compression.pending_tail(msgs) == (3, 3)
    assert not compression.above_ceiling(msgs)


@pytest.mark.parametrize("text, trivial", [
    ("SKIP", True), (" SKIP ", True), ("skip", True), ("SKIP - ничего нового", True),
    ("Значимых решений и изменений нет.\n\nSKIP", True),
    ("Компоненты перезапускала, нового ничего.\n**SKIP**", True),
    ("SKIP.", True),
    ("", True), ("   ", True), ("\n\n", True),
    ("ВАЖНО: Ирина не пьёт кофе после 18. Сегодня говорили о работе.", False),
    ("Антон попросил включить музыку.", False),
    ("Договорились созвониться в пятницу.", False),
    ("Нельзя делать SKIP по этой задаче, нужно допроверить стенд.", False),
])
def test_trivial_summary_marker(text, trivial):
    assert is_trivial_summary(text) is trivial


async def test_trivial_chunk_is_dropped_without_summary(mongo_db, deps):
    _insert(mongo_db, 30)
    await compression.compress_session_history("s1", LLM, summarizer=_summarizer("SKIP"), **deps)
    assert mongo_db.sessions.count_documents({"is_summary": True}) == 0
    assert mongo_db.sessions.count_documents({}) == 12       # старые 60% (18) ушли из истории
    assert mongo_db.sessions_archive.count_documents({}) == 18  # оригиналы в архиве


# ─── сбой и одно сжатие на сессию ─────────────────────────────────────────────

async def test_failed_summary_leaves_history_and_frees_session(mongo_db, deps, events):
    _insert(mongo_db, 30)

    # Суммаризатор упал: история не помечена сжатой, следующий вызов сжимает
    with pytest.raises(RuntimeError):
        await compression.compress_session_history("s1", LLM, summarizer=_summarizer(RuntimeError("LLM down")),
                                                   **deps)
    assert mongo_db.sessions.count_documents({}) == 30

    # Явное сжатие упало: сессия свободна
    with pytest.raises(RuntimeError):
        await compression.compress_session_exclusive("s1", LLM, summarizer=_summarizer(RuntimeError("down")),
                                                     **deps)
    assert not compression.in_progress("s1")

    # Фоновое упало: событие с первой строкой ошибки, сессия свободна, история цела
    async def _llm():
        return LLM
    assert compression.schedule_background_compression(
        "s1", _llm, summarizer=_summarizer(RuntimeError("LLM down\nTraceback lines")), **deps)
    await _task("s1")
    assert events[-1] == ("compression_error", {"session": "s1", "error": "LLM down"})
    assert not compression.in_progress("s1") and mongo_db.sessions.count_documents({}) == 30

    # Нет LLM для сводки - тоже событие ошибки
    async def _none():
        return None
    # SAM-226: сразу после сбоя сессия на паузе, повтор - когда пауза вышла (здесь 0)
    assert not compression.schedule_background_compression("s1", _none, summarizer=_summarizer(), **deps)
    assert compression.schedule_background_compression("s1", _none, summarizer=_summarizer(), retry_after_s=0,
                                                       **deps)
    await _task("s1")
    assert events[-1] == ("compression_error", {"session": "s1", "error": "нет доступного поставщика LLM для сводки"})

    # После сбоев сжатие проходит
    result = await compression.compress_session_history("s1", LLM, summarizer=_summarizer("Сжато"), **deps)
    assert "уже сжат" not in result
    assert mongo_db.sessions.count_documents({"is_summary": True}) >= 1


async def test_compression_runs_once_per_session(mongo_db, deps):
    _insert(mongo_db, 30)
    await compression.compress_session_history("s1", LLM, summarizer=_summarizer("S"), **deps)
    again = await compression.compress_session_history("s1", LLM, summarizer=_summarizer("S"), **deps)
    assert "уже сжат" in again or "стабильно" in again
    assert mongo_db.sessions.count_documents({"is_summary": True}) >= 1

    # Явное сжатие не идёт поверх фонового той же сессии
    calls = []
    compression._compress_in_progress.add("s1")
    result = await compression.compress_session_exclusive("s1", LLM, summarizer=_summarizer("S", calls),
                                                          force=True, **deps)
    assert "уже идёт" in result and calls == []


# ─── дедуп и куски ────────────────────────────────────────────────────────────

LONG = "расскажи последние новости про искусственный интеллект сегодня"


@pytest.mark.parametrize("msgs, removed_ids", [
    ([_msg("1", LONG), _msg("2", LONG + " пожалуйста")], {"1"}),    # старший уходит, свежий остаётся
    ([_msg("1", "спасибо"), _msg("2", "спасибо")], set()),           # короткие не трогаются
    ([_msg("1", "длинное сообщение пользователя"),
      _msg("2", "длинный ответ ассистента", role="assistant")], set()),   # нет пары одной роли
    ([], set()),
    ([_msg("1", "x")], set()),
], ids=["near-duplicates", "short", "no-pair", "empty", "single"])
def test_near_duplicate_messages_are_removed_and_archived(mongo_db, msgs, removed_ids):
    if msgs:
        mongo_db.sessions.insert_many([dict(m) for m in msgs])
    archive = ArchiveRepo(mongo_db)
    removed = compression.dedupe_recent_messages("s1", msgs, SessionRepo(mongo_db), archive)
    assert removed == len(removed_ids)
    assert {d["_id"] for d in mongo_db.sessions.find({})} == {m["_id"] for m in msgs} - removed_ids
    assert {d["_orig_id"] for d in mongo_db.sessions_archive.find({})} == removed_ids


def _tail(n, tokens_each):
    return [{"role": "user", "content": str(i), "t": tokens_each} for i in range(n)]


@pytest.mark.parametrize("n, tokens_each, min_msgs, sizes", [
    # Хвост после рестарта 10 окт: 312 сообщений по ~45 токенов; по 4 сообщения было 78 вызовов
    (312, 45, compression.COMPRESS_CHUNK, [33] * 9 + [15]),
    (4, 10, compression.COMPRESS_CHUNK, [4]),          # малый хвост - один кусок, как прежде
    (8, 2000, 4, [4, 4]),                              # длинные: кусок не меньше минимума
    (9, 400, 4, [4, 5]),                               # короткий остаток присоединяется к прошлому куску
], ids=["large-tail", "small-tail", "long-keep-minimum", "short-remainder"])
def test_long_tail_is_chunked_by_tokens(n, tokens_each, min_msgs, sizes):
    msgs = _tail(n, tokens_each)
    chunks = compression.chunk_by_tokens(msgs, max_tokens=1500, min_msgs=min_msgs, count=lambda m: m["t"])
    assert [len(c) for c in chunks] == sizes
    assert [m["content"] for c in chunks for m in c] == [m["content"] for m in msgs]   # порядок сохранён


@pytest.mark.parametrize("role", ["summary", "tool_call", "tool"])
def test_dedup_leaves_summaries_and_tool_calls(mongo_db, role):
    """Сводки и вызовы инструментов с почти одинаковым текстом - не повтор реплики: дедуп их не удаляет."""
    msgs = [_msg("1", LONG, role=role), _msg("2", LONG + " пожалуйста", role=role)]
    mongo_db.sessions.insert_many([dict(m) for m in msgs])
    removed = compression.dedupe_recent_messages("s1", msgs, SessionRepo(mongo_db), ArchiveRepo(mongo_db))
    assert removed == 0
    assert mongo_db.sessions.count_documents({}) == 2 and mongo_db.sessions_archive.count_documents({}) == 0


# ─── проход: снимок, архив до удаления, слияние сводок ────────────────────────

async def test_snapshot_is_archived_as_compressed_before_anything_is_deleted(mongo_db, deps):
    """Шаг 4 прохода: на момент первого вызова сводки весь снимок уже в архиве с причиной compressed,
    а в истории ещё ничего не удалено."""
    _insert(mongo_db, 30)
    seen = []

    async def summarizer(messages, llm_config, prior_context):
        archived = list(mongo_db.sessions_archive.find({}))
        seen.append(({d["_orig_id"] for d in archived}, {d["archive_reason"] for d in archived},
                     mongo_db.sessions.count_documents({})))
        return "сводка"
    await compression.compress_session_history("s1", LLM, summarizer=summarizer, **deps)

    assert seen[0] == ({str(i) for i in range(18)}, {"compressed"}, 30)


async def test_records_arriving_during_a_pass_wait_for_the_next(mongo_db, deps):
    """Шаг 2: реплика, записанная пока идёт вызов сводки, не входит в снимок - не удаляется и не архивируется."""
    _insert(mongo_db, 30)
    inserted = False

    async def summarizer(messages, llm_config, prior_context):
        nonlocal inserted
        if not inserted:
            inserted = True
            mongo_db.sessions.insert_one(_msg("fresh", "свежая реплика во время сжатия", minute=100))
        return "сводка"
    result = await compression.compress_session_history("s1", LLM, summarizer=summarizer, **deps)

    assert "Сжато:" in result
    fresh = mongo_db.sessions.find_one({"_id": "fresh"})
    assert fresh["content"] == "свежая реплика во время сжатия" and not fresh.get("is_summary")
    assert mongo_db.sessions_archive.count_documents({"_orig_id": "fresh"}) == 0


def _summaries(db, n, session="s1"):
    """n видимых сводок уровня 1 от прошлых проходов, старше сырых сообщений; отрезок у каждой свой."""
    for i in range(n):
        db.sessions.insert_one(_msg(f"sum-{i}", f"s{i}", role="summary", minute=-100 + i, session=session,
                                    is_summary=True, compression_level=1, time_from=f"10:{i:02d}:00",
                                    time_to=f"10:{i:02d}:59", time_range=f"10:{i:02d} – 10:{i:02d}"))


def _merger(calls=None, skip=()):
    """Склейщик-фальшивка: сводка пары - склейка текстов через «+»; для пар из skip - SKIP (повтор фона)."""
    async def _merge(pair, llm_config, background):
        if calls is not None:
            calls.append((tuple(pair), background))
        joined = "+".join(pair)
        return "SKIP" if joined in skip else joined
    return _merge


def _context(db, session="s1"):
    return [d["content"] for d in SessionRepo(db).active_summaries(session)]


@pytest.mark.parametrize("count, context, merges", [
    pytest.param(4, ["s0", "s1", "s2", "s3"], 0, id="at-ceiling-untouched"),
    pytest.param(5, ["s0+s1", "s2+s3", "s4"], 2, id="five-pairs-from-oldest"),
    pytest.param(6, ["s0+s1", "s2+s3", "s4+s5"], 3, id="six-to-three"),
    pytest.param(9, ["s0+s1+s2+s3", "s4+s5+s6+s7", "s8"], 6, id="cascade-two-passes"),
])
async def test_cascade_keeps_context_under_ceiling(mongo_db, deps, count, context, merges):
    """SAM-224, дизайн «Каскадное попарное слияние»: больше потолка (4) - соседние пары от старых, проход за проходом;
    старшая сводка накапливает раннюю беседу, слитые скрыты из контекста и остаются в истории."""
    _summaries(mongo_db, count)
    calls = []
    assert await compression.fold_summaries("s1", LLM, session_repo=deps["session_repo"], merger=_merger(calls),
                                            is_trivial_summary=is_trivial_summary, ceiling=4) == merges
    assert _context(mongo_db) == context and len(calls) == merges
    hidden = mongo_db.sessions.count_documents({"session_id": "s1", "is_summary": True, "ignore": {"$exists": True}})
    assert hidden == 2 * merges
    assert mongo_db.sessions.count_documents({"session_id": "s1"}) == count + merges


async def test_merged_summary_takes_the_pair_place_level_and_range(mongo_db, deps):
    _summaries(mongo_db, 5)
    await compression.fold_summaries("s1", LLM, session_repo=deps["session_repo"], merger=_merger(),
                                     is_trivial_summary=is_trivial_summary, ceiling=4)
    first = SessionRepo(mongo_db).active_summaries("s1")[0]
    assert (first["content"], first["compression_level"], first["time_range"]) == ("s0+s1", 2, "10:00 – 10:01")
    assert first["timestamp"] == T0 + timedelta(minutes=-100)
    assert mongo_db.sessions.find_one({"_id": "sum-0"})["ignore"] == f"слита в сводку {first['msg_id']}"


async def test_merge_gets_preceding_summaries_as_background(mongo_db, deps):
    """Дизайн «Слияние пары»: вызов получает предшествующие сводки фоном; первая пара - без фона."""
    _summaries(mongo_db, 6)
    calls = []
    await compression.fold_summaries("s1", LLM, session_repo=deps["session_repo"], merger=_merger(calls),
                                     is_trivial_summary=is_trivial_summary, ceiling=4, background=3)
    assert [bg for _, bg in calls] == ["", "s0+s1", "s0+s1" + compression.MERGE_SEP + "s2+s3"]


async def test_pair_repeating_the_background_is_absorbed_by_previous(mongo_db, deps):
    """Повторов нет: пара, которую модель считает повтором фона (SKIP), поглощается предыдущей сводкой."""
    _summaries(mongo_db, 5)
    await compression.fold_summaries("s1", LLM, session_repo=deps["session_repo"], merger=_merger(skip={"s2+s3"}),
                                     is_trivial_summary=is_trivial_summary, ceiling=4)
    active = SessionRepo(mongo_db).active_summaries("s1")
    assert [d["content"] for d in active] == ["s0+s1", "s4"]
    assert active[0]["time_range"] == "10:00 – 10:03"
    assert mongo_db.sessions.find_one({"_id": "sum-2"})["ignore"] == f"повторяет сводку {active[0]['msg_id']}"


async def test_oldest_pair_repeat_is_absorbed_by_its_first(mongo_db, deps):
    """У самой старой пары фона нет: SKIP - вторую поглощает первая, каскад не встаёт."""
    _summaries(mongo_db, 5)
    await compression.fold_summaries("s1", LLM, session_repo=deps["session_repo"], merger=_merger(skip={"s0+s1"}),
                                     is_trivial_summary=is_trivial_summary, ceiling=4)
    active = SessionRepo(mongo_db).active_summaries("s1")
    assert [d["content"] for d in active] == ["s0", "s2+s3", "s4"] and active[0]["time_range"] == "10:00 – 10:01"


async def test_failed_merge_leaves_the_pair_in_context_and_reports_done_merges(mongo_db, deps, events):
    """Сбой слияния на середине - сделанные слияния в базе и в мониторе, пара сбоя остаётся видимой."""
    async def _second_fails(pair, llm_config, background):
        if pair[0] == "s2":
            raise RuntimeError("LLM down")
        return "+".join(pair)
    _summaries(mongo_db, 5)
    with pytest.raises(RuntimeError):
        await compression.fold_summaries("s1", LLM, session_repo=deps["session_repo"], merger=_second_fails,
                                         is_trivial_summary=is_trivial_summary, ceiling=4,
                                         event_emit=deps["event_emit"])
    assert _context(mongo_db) == ["s0+s1", "s2", "s3", "s4"]
    [compressed] = [d for kind, d in events if kind == "context_compressed"]
    assert [(x["agg_id"], x["del_ids"]) for x in compressed["summaries"]] == [("m-sum-0", ["m-sum-1"])]


async def test_monitor_rows_follow_the_cascade(mongo_db, deps, events):
    """Монитор (data-mid строк ленты): после двух проходов сводка стоит в строке самой ранней исходной, строки
    остальных убираются, прогресс знает число вызовов заранее."""
    _summaries(mongo_db, 9)
    await compression.fold_summaries("s1", LLM, session_repo=deps["session_repo"], merger=_merger(),
                                     is_trivial_summary=is_trivial_summary, ceiling=4, event_emit=deps["event_emit"])
    [compressed] = [d for kind, d in events if kind == "context_compressed"]
    assert [(x["agg_id"], sorted(x["del_ids"]), x["content"]) for x in compressed["summaries"]] == [
        ("m-sum-0", ["m-sum-1", "m-sum-2", "m-sum-3"], "s0+s1+s2+s3"),
        ("m-sum-4", ["m-sum-5", "m-sum-6", "m-sum-7"], "s4+s5+s6+s7"),
    ]
    progress = [d for kind, d in events if kind == compression.PROGRESS_EVENT]
    assert [p["call"] for p in progress] == [1, 2, 3, 4, 5, 6] and {p["calls"] for p in progress} == {6}


async def test_pass_folds_summaries_even_with_nothing_to_compress(mongo_db, deps, events):
    """Каскад идёт и без новых сообщений: переполненный B1 (> 12) выталкивает 60% в B2 первым же проходом."""
    _summaries(mongo_db, 13)
    result = await compression.compress_session_history("s1", LLM, summarizer=_summarizer(), merger=_merger(),
                                                        **deps)
    assert "Каскад бакетов:" in result
    b1 = [d for d in SessionRepo(mongo_db).active_summaries("s1") if d.get("compression_level", 1) == 1]
    b2 = [d for d in SessionRepo(mongo_db).active_summaries("s1") if d.get("compression_level") == 2]
    assert len(b1) == 5 and len(b2) == 3
    compressed = [d for kind, d in events if kind == "context_compressed"][-1]
    assert compressed["summaries"] and all(s["level"] == 2 for s in compressed["summaries"])


def test_merge_prompt_forbids_retelling_the_background():
    """Фон без пересказа: промпт слияния даёт фон для линии беседы и запрещает его пересказывать, повтор - SKIP."""
    from gateway.prompts import SUMMARIZE_MERGE_PROMPT
    assert "НЕ пересказывай фон" in SUMMARIZE_MERGE_PROMPT and "SKIP" in SUMMARIZE_MERGE_PROMPT
    assert {"{background}", "{first}", "{second}"} <= set(__import__("re").findall(r"\{\w+\}", SUMMARIZE_MERGE_PROMPT))


async def test_empty_merge_is_a_failure(monkeypatch, fake_llm_response):
    from gateway import agent

    async def fake_call(llm_config, **kwargs):
        return fake_llm_response("")
    monkeypatch.setattr(agent.llm_client, "make_llm_call", fake_call)
    with pytest.raises(RuntimeError, match="пустое слияние"):
        await agent._merge_summaries(["a", "b"], {"model": "m"}, "")


async def test_progress_event_before_each_summary_call(mongo_db, deps, events):
    """SAM-97: перед каждым вызовом сводки - compression_progress с номером вызова и сколько сообщений позади."""
    calls = []
    # 40 сообщений по ~125 токенов (~5000 tok), свои слова у каждого: сжимается в несколько вызовов
    _insert(mongo_db, 40, text=lambda i: " ".join(f"w{i}x{j}" for j in range(60)))
    await compression.compress_session_history("s1", LLM, summarizer=_summarizer("сводка", calls), **deps)

    progress = [d for kind, d in events if kind == compression.PROGRESS_EVENT]
    assert len(progress) == len(calls) >= 2
    chunk_steps = [p for p in progress if p["stage"] == compression.STAGE_CHUNK]
    assert len(chunk_steps) >= 2
    assert [p["call"] for p in progress] == list(range(1, len(calls) + 1))
    assert all(p["session"] == "s1" for p in progress)
    assert chunk_steps[0]["done"] < chunk_steps[-1]["done"] < chunk_steps[-1]["total"]
    assert events[-1][0] == "context_compressed"


async def test_loaded_skill_is_marked_not_summarized(mongo_db, deps):
    # Тело прочитанного скилла не пересказывается: в сводку идёт метка с именем и первой строкой
    mongo_db.sessions.insert_one(_msg("skill", "Скилл radar: где кто\nшаг 1: radar_where(person)\nшаг 2: ...",
                                      role="tool", minute=-1, tool_name="load_skill", linger=True))
    for i in range(4):   # свежие мысли занимают окно мыслей: скилл уходит за окно и сжимается
        mongo_db.sessions.insert_one(_msg(f"fresh-{i}", "<think>" + f"думаю о своём {i} " * 30 + "</think>",
                                          role="assistant", minute=40 + i))
    _insert(mongo_db, 30)
    calls, thoughts = [], []
    await compression.compress_session_history("s1", LLM, summarizer=_summarizer("S", calls),
                                               thought_summarizer=_summarizer("Решила: радар", thoughts), **deps)
    talk = [m["content"] for chunk in calls for m in chunk]
    sent = [m["content"] for chunk in thoughts for m in chunk]
    # SAM-227: прочитанный скилл - канал мыслей, в сводку разговора не идёт
    assert "[прочитан load_skill: Скилл radar: где кто]" in sent and not any("прочитан" in c for c in talk)
    assert not any("radar_where" in c for c in sent)
    thought = mongo_db.sessions.find_one({"summary_channel": "thoughts"})
    assert thought["content"] == "Решила: радар" and thought["is_summary"]


def _thought(_id, minute, text="<think>смотрю</think>"):
    return _msg(_id, text, role="assistant", minute=minute)


def test_channel_of_record():
    """SAM-227: разговор - фраза человека и ответ SAM с речью; мысли - одни неозвученные блоки, вызовы, итоги."""
    assert compression.channel_of({"role": "user", "content": "привет"}) == compression.TALK
    assert compression.channel_of({"role": "assistant", "content": "Привет. <note>x</note>"}) == compression.TALK
    for m in ({"role": "assistant", "content": "<think>жду</think>"}, {"role": "tool_call", "content": ""},
              {"role": "tool", "content": "тело", "linger": True}):
        assert compression.channel_of(m) == "thoughts"


def test_thought_flood_does_not_push_talk_out_of_the_window():
    """SAM-227: долгий поток мыслей после реплик - реплики людей остаются в окне дословно, старые мысли уходят."""
    talk = [_msg(f"t{i}", f"реплика {i}", minute=i) for i in range(6)]
    flood = [_thought(f"h{i}", 10 + i, "<think>" + "жду реплику " * 10 + "</think>") for i in range(30)]
    older, window = compression.split_raw_window(talk + flood)
    assert all(m in window for m in talk)
    assert len([m for m in window if m in flood]) < len(flood) and flood[-1] in window and flood[0] in older


async def test_thought_summaries_cascade_apart_from_talk(mongo_db, deps):
    """SAM-227: при сбросе B1 -> B2 сводки мыслей и разговора сворачиваются раздельно по своим каналам."""
    # 10 разговоров + 4 мыслей = 14 > B1.max_msgs=12 -> старые 60% содержат оба канала
    _summaries(mongo_db, 6)
    for i in range(4):
        mongo_db.sessions.insert_one(_msg(f"th-{i}", f"мысль {i}", role="summary", minute=-50 + i, is_summary=True,
                                          compression_level=1, summary_channel="thoughts",
                                          time_range=f"11:0{i} – 11:0{i}"))
    for i in range(6, 10):
        mongo_db.sessions.insert_one(_msg(f"sum-{i}", f"s{i}", role="summary", minute=-40 + i,
                                          is_summary=True, compression_level=1,
                                          time_range=f"12:0{i} – 12:0{i}"))
    await compression.compress_session_history("s1", LLM, summarizer=_summarizer(), merger=_merger(), **deps)
    repo = SessionRepo(mongo_db)
    b2_talk = [d["content"] for d in repo.active_summaries("s1", "talk") if d.get("compression_level") == 2]
    b2_thoughts = [d["content"] for d in repo.active_summaries("s1", "thoughts") if d.get("compression_level") == 2]
    assert b2_talk and all("мысль" not in txt for txt in b2_talk)
    assert b2_thoughts and all("s" not in txt or txt.startswith("мысль") for txt in b2_thoughts)


# ─── фаза 4: цепочка сводок, кэш, место сводки ────────────────────────────────

async def test_next_chunks_get_the_three_previous_summaries_as_prior(mongo_db, deps):
    """Шаг 5: первый кусок без прошлого (промпт BASE), каждый следующий - до трёх последних сводок (DIFF)."""
    _insert(mongo_db, 25, text=lambda i: " ".join(f"w{i}x{j}" for j in range(190)))
    priors = []
    n = iter(range(100))

    async def summarizer(messages, llm_config, prior_context):
        priors.append(prior_context)
        return f"сводка {next(n)}"
    await compression.compress_session_history("s1", LLM, summarizer=summarizer, force=True, **deps)

    assert priors[0] == "" and len(priors) >= 5
    assert priors[1] == "сводка 0"
    assert priors[2] == "сводка 0\n---\nсводка 1"
    assert priors[3] == "сводка 0\n---\nсводка 1\n---\nсводка 2"
    assert priors[4] == "сводка 1\n---\nсводка 2\n---\nсводка 3"


@pytest.mark.parametrize("prior, head", [
    ("", "SUMMARIZE_BASE_PROMPT"), ("прошлая сводка", "SUMMARIZE_DIFF_PROMPT"),
], ids=["first-base", "next-diff"])
async def test_summary_prompt_is_diff_when_there_is_a_prior(monkeypatch, fake_llm_response, prior, head):
    """Сводка шлюза: с прошлыми сводками - промпт DIFF и прошлое в нём, без них - BASE. Подменён вызов LLM."""
    from gateway import agent, prompts
    sent = []

    async def fake_call(llm_config, **kwargs):
        sent.append(kwargs["messages"][0]["content"])
        return fake_llm_response("ок")
    monkeypatch.setattr(agent.llm_client, "make_llm_call", fake_call)
    await agent._summarize_chunk([{"role": "user", "content": "кусок"}], {"model": "m"}, prior)

    template = getattr(prompts, head)
    assert sent[0].startswith(template.split("{")[0])
    assert prior in sent[0] and "user: кусок" in sent[0]


async def test_pass_drops_the_cached_overall_summary_of_its_session(mongo_db, deps):
    """Шаг 7: после прохода кэш сводной сводки (_sessions_meta) своей сессии сброшен, чужой - на месте."""
    deps["meta_repo"].upsert_summary_cache("s1", "старая сводная", 3)
    deps["meta_repo"].upsert_summary_cache("s2", "чужая сводная", 3)
    _insert(mongo_db, 30)
    await compression.compress_session_history("s1", LLM, summarizer=_summarizer("новая"), **deps)

    assert deps["meta_repo"].get("s1") is None
    assert deps["meta_repo"].get("s2")["summary"] == "чужая сводная"


async def test_summary_takes_the_place_of_its_chunk_with_time_range(mongo_db, deps):
    """Сводка встаёт на хронологическое место внутри треда (inline для KV-кэша), а system остаётся чистым."""
    from gateway import runner
    from tests.fakes_core import runner_deps
    _insert(mongo_db, 30)
    await compression.compress_session_history("s1", LLM, summarizer=_summarizer("говорили о коте"), **deps)

    history = deps["session_repo"].get_recent("s1", 50)
    assert history[0]["_id"] == "0" and history[0]["role"] == "summary"
    assert history[0]["timestamp"] == T0 and history[0]["time_range"] == "2026-10-10 12:00 - 12:02"
    assert history[0]["compression_level"] == 1 and history[0]["source_msgs"] == 3
    msgs = runner.build_messages(runner_deps(), "s1", "привет", history, "", {"prompt_format": "standard"})
    assert "говорили о коте" not in msgs[0]["content"]
    assert "[Сводка B1 | 2026-10-10 12:00 - 12:02 | 3 сообщ.] говорили о коте" in msgs[1]["content"]


# ─── фаза 5: P3 ───────────────────────────────────────────────────────────────

def test_without_scikit_learn_dedup_is_skipped(mongo_db, monkeypatch):
    """compression 8: нет scikit-learn - дедуп пропускается, почти-дубли остаются, проход не падает."""
    monkeypatch.setitem(sys.modules, "sklearn.feature_extraction.text", None)   # import даёт ImportError
    msgs = [_msg("1", LONG), _msg("2", LONG + " пожалуйста")]
    mongo_db.sessions.insert_many([dict(m) for m in msgs])
    assert compression.dedupe_recent_messages("s1", msgs, SessionRepo(mongo_db), ArchiveRepo(mongo_db)) == 0
    assert mongo_db.sessions.count_documents({}) == 2 and mongo_db.sessions_archive.count_documents({}) == 0


@pytest.mark.parametrize("lead", [main_model.LLM, main_model.CLAUDE_CODE])
async def test_summary_model_is_the_service_model_whatever_leads(monkeypatch, lead):
    """compression 19 (SAM-226): сводку пишет служебная модель роутера (локальная или основная роутера), а не ход
    основной модели SAM, при любой основной модели."""
    from gateway import agent, main
    scheduled = []
    monkeypatch.setattr(main, "main_models", main_model.MainModel(
        {main_model.LLM: main_model.llm(), main_model.CLAUDE_CODE: main_model.claude_code(lambda: True, print)},
        [lead]))

    async def service_llm():
        return {"source": "lmstudio", "model": "service"}
    monkeypatch.setattr(agent, "get_service_llm", service_llm)
    monkeypatch.setattr(agent, "_mongo_ok", True)
    monkeypatch.setattr(compression, "schedule_background_compression",
                        lambda session_id, get_llm, **kw: scheduled.append(get_llm) or True)
    assert agent.schedule_background_compression("voice")
    assert await scheduled[0]() == {"source": "lmstudio", "model": "service"}


async def test_summary_prompt_keeps_stable_facts_apart_from_episodes(monkeypatch, fake_llm_response):
    """compression 20: промпт сводки, который уходит модели, отделяет устойчивые факты (только сказанное
    человеком) от эпизодов (их можно забыть); diff-промпт не требует служебных меток."""
    from gateway import agent
    sent = []

    async def fake_call(llm_config, **kwargs):
        sent.append(kwargs["messages"][0]["content"])
        return fake_llm_response("ок")
    monkeypatch.setattr(agent.llm_client, "make_llm_call", fake_call)
    for prior in ("", "прошлая сводка"):
        await agent._summarize_chunk([{"role": "user", "content": "кусок"}], {"model": "m"}, prior)
    base, diff = sent
    assert "Блок «ВАЖНО:» только если во фрагменте реально есть устойчивые факты" in base
    assert "ЧТО МОЖНО ЗАБЫТЬ:\n- Эпизодика без долгосрочного значения" in base
    assert "«НОВОЕ:»" not in diff and "«ИЗМЕНЕНИЕ:»" not in diff
    assert "ЧТО НЕ ВКЛЮЧАТЬ:" in diff and "- Эпизодика" in diff


@pytest.mark.parametrize("reply", ["", "<think>долго думала</think>", "   "], ids=["empty", "only-thinking", "blank"])
async def test_empty_summary_is_a_failure_not_a_raw_chunk(monkeypatch, fake_llm_response, reply):
    """SAM-226: пустая сводка - сбой сжатия, сырой кусок вместо сводки не возвращается (41 из 43 сводок voice 15 окт)."""
    from gateway import agent

    async def fake_call(llm_config, **kwargs):
        return fake_llm_response(reply)
    monkeypatch.setattr(agent.llm_client, "make_llm_call", fake_call)
    with pytest.raises(RuntimeError, match="пустая сводка"):
        await agent._summarize_chunk([{"role": "user", "content": "кусок"}], {"model": "m", "source": "zai"}, "")


async def test_chunk_of_only_tool_calls_gets_no_summary(mongo_db, deps):
    """SAM-219: служебные вызовы без реплик (ночные sync_skills) сводки «разговора не было» не дают."""
    for i in range(24):
        mongo_db.sessions.insert_one(_msg(str(i), "", role="tool_call", minute=i, tool_name="sync_skills"))
    calls = []
    await compression.compress_session_history("s1", LLM, summarizer=_summarizer("Разговора не было", calls),
                                               force=True, **deps)
    assert calls == [] and mongo_db.sessions.count_documents({"is_summary": True}) == 0
    assert mongo_db.sessions_archive.count_documents({}) == 15     # старые 60% ушли в архив


def test_talk_is_a_human_line_or_sam_text_not_a_call():
    assert compression.has_talk([_msg("1", "", role="tool_call"), _msg("2", "привет")])
    assert not compression.has_talk([_msg("1", "", role="tool_call"), _msg("2", "[результат]", role="tool"),
                                     _msg("3", "", role="assistant", tool_calls=[{"function": {"name": "x"}}])])


def test_live_skill_body_stays_in_the_window_beyond_the_thought_budget():
    """Ревью SAM-227: тело скилла с linger держится в окне, пока ход его читает (runner.lingering), даже когда свежие
    мысли заняли бюджет окна мыслей; после LINGER_TURNS реплик человека уходит за окно, как обычная мысль."""
    skill = _msg("skill", "тело скилла " * 200, role="tool", minute=0, tool_name="load_skill", linger=True)
    fresh = [_thought(f"h{i}", 50 + i, "<think>" + "думаю " * 60 + "</think>") for i in range(3)]
    talk = [_msg(f"u{i}", f"реплика {i}", minute=1 + i) for i in range(2)]
    _, window = compression.split_raw_window([skill, *talk, *fresh])
    assert skill in window
    many = [_msg(f"u{i}", f"реплика {i}", minute=1 + i) for i in range(compression.LINGER_TURNS)]
    older, _ = compression.split_raw_window([skill, *many, *fresh])
    assert skill in older


def test_context_summaries_are_taken_per_channel(mongo_db):
    """Ревью SAM-227: свежие сводки мыслей не вытесняют сводки разговора из контекста хода."""
    _summaries(mongo_db, 2)
    for i in range(5):
        mongo_db.sessions.insert_one(_msg(f"th-{i}", f"мысль {i}", role="summary", minute=-10 + i, is_summary=True,
                                          summary_channel="thoughts"))
    got = SessionRepo(mongo_db).get_recent("s1", 5, summaries=4, thought_summaries=2)
    assert [d["content"] for d in got] == ["s0", "s1", "мысль 3", "мысль 4"]


@pytest.mark.parametrize("talk_count, thought_count, expected_window_max, expected_thought_max", [
    # Инцидент 17 дек: 15 talk + 26 tool_call (41 запись) не должны раздувать окно > 20 и < 28
    (15, 26, compression.COMPRESS_KEEP, compression.THOUGHT_KEEP_MAX),
    # 18 talk + 10 tool_call -> talk в приоритете (18), мысли берут только остаток слотов (2)
    (18, 10, compression.COMPRESS_KEEP, 2),
    # Чистый поток коротких вызовов не превышает THOUGHT_KEEP_MAX
    (2, 25, 2 + compression.THOUGHT_KEEP_MAX, compression.THOUGHT_KEEP_MAX),
], ids=["incident-15-talk-26-calls", "talk-priority-remaining-slots", "pure-calls-capped"])
def test_split_raw_window_caps_thoughts_and_total(talk_count, thought_count, expected_window_max, expected_thought_max):
    talk = [_msg(f"u{i}", f"реплика {i}", minute=i) for i in range(talk_count)]
    calls = [_msg(f"c{i}", "", role="tool_call", minute=50 + i, tool_name="spawn_agent",
                  tool_args={"task": f"check_{i}"}) for i in range(thought_count)]
    older, window = compression.split_raw_window(talk + calls)
    assert len(window) <= expected_window_max
    assert all(m in window for m in talk)
    kept_thoughts = [m for m in window if compression.channel_of(m) != compression.TALK]
    assert len(kept_thoughts) <= expected_thought_max
    assert len(older) + len(window) == talk_count + thought_count


async def test_incident_15_talk_26_calls_compresses_below_ceiling(mongo_db, deps):
    """После сжатия пачки 15 talk + 26 tool_call в БД остаётся <= COMPRESS_KEEP несжатых."""
    for i in range(15):
        mongo_db.sessions.insert_one(_msg(f"u{i}", f"реплика {i} про стенд", minute=i))
    for i in range(26):
        mongo_db.sessions.insert_one(_msg(f"c{i}", "", role="tool_call", minute=20 + i,
                                          tool_name="spawn_agent", tool_args={"task": f"t{i}"}))
    await compression.compress_session_history("s1", LLM, summarizer=_summarizer("Разбор"),
                                               thought_summarizer=_summarizer("SKIP"), **deps)
    left_regular = mongo_db.sessions.count_documents({"session_id": "s1", "is_summary": {"$ne": True}})
    assert left_regular <= compression.COMPRESS_KEEP < compression.CEILING_MSGS


async def test_linger_skill_flood_at_ceiling_still_drops_below_ceiling(mongo_db, deps):
    """Даже если 30 живых linger-скиллов сидят в окне, достижение потолка (28) сбрасывает несжатые < 28."""
    for i in range(30):
        mongo_db.sessions.insert_one(_msg(f"sk{i}", f"skill body {i}", role="tool", minute=i,
                                          tool_name="load_skill", linger=True))
    mongo_db.sessions.insert_one(_msg("u1", "привет", minute=40))
    mongo_db.sessions.insert_one(_msg("a1", "Привет!", role="assistant", minute=41))
    await compression.compress_session_history("s1", LLM, summarizer=_summarizer("S"),
                                               thought_summarizer=_summarizer("T"), **deps)
    left_regular = mongo_db.sessions.count_documents({"session_id": "s1", "is_summary": {"$ne": True}})
    assert left_regular < compression.CEILING_MSGS


async def test_second_pass_loads_active_summaries_into_prior_chains(mongo_db, deps):
    """Между отдельными проходами сжатия работает DIFF: второй проход видит сводку первого в prior_context."""
    mongo_db.sessions.insert_one(_msg("sum-talk", "раньше обсудили кота", role="summary", minute=-10,
                                      is_summary=True, compression_level=1, time_range="10:00 – 10:05"))
    mongo_db.sessions.insert_one(_msg("sum-th", "решила проверить MCP", role="summary", minute=-9,
                                      is_summary=True, compression_level=1, summary_channel="thoughts",
                                      time_range="10:01 – 10:05"))
    for i in range(25):
        mongo_db.sessions.insert_one(_msg(f"u{i}", f"сообщение {i} уникальное_{i*7}", minute=i))
    for i in range(10):
        mongo_db.sessions.insert_one(_msg(f"c{i}", "", role="tool_call", minute=30 + i,
                                          tool_name="restart_component", tool_args={"component": "mcp"}))
    talk_priors, thought_priors = [], []

    async def talk_summ(messages, llm_config, prior_context):
        talk_priors.append(prior_context)
        return "новая сводка"

    async def th_summ(messages, llm_config, prior_context):
        thought_priors.append(prior_context)
        return "новое решение"

    await compression.compress_session_history("s1", LLM, summarizer=talk_summ,
                                               thought_summarizer=th_summ, **deps)
    assert talk_priors and "раньше обсудили кота" in talk_priors[0]
    assert thought_priors and "решила проверить MCP" in thought_priors[0]


@pytest.mark.parametrize("msg, expected", [
    ({"role": "tool_call", "tool_name": "quiet", "tool_args": {}}, "[вызов: quiet]"),
    ({"role": "tool_call", "tool_name": "restart_component", "tool_args": {"component": "mcp", "force": False}},
     "[вызов: restart_component(component=mcp, force=False)]"),
    ({"role": "tool_call", "tool_name": "spawn_agent",
      "tool_args": {"description": "очень длинная задача " * 10}},
     "[вызов: spawn_agent(description=" + ("очень длинная задача " * 10)[:compression.TOOL_ARG_BRIEF_CHARS - 13]),
], ids=["empty-args", "priority-args", "truncated-args"])
def test_to_llm_msg_includes_brief_tool_args(msg, expected):
    out = compression._to_llm_msg(msg)["content"]
    if expected.endswith("…"):
        assert out == expected
    elif msg["tool_args"] and len(str(msg["tool_args"])) > compression.TOOL_ARG_BRIEF_CHARS:
        assert out.startswith("[вызов: spawn_agent(description=") and out.endswith("…)]")
    else:
        assert out == expected


# ─── Матрица бакетов, защита швов, блоки и защита от «чёрной дыры» ────────────

@pytest.mark.parametrize("limit", [30, 100, 500, 1000])
def test_build_bucket_matrix_scales_and_caps_b3(limit):
    specs = compression.build_bucket_matrix(limit=limit, raw_spec="")
    assert [s.level for s in specs] == [0, 1, 2, 3]
    assert sum(s.max_msgs for s in specs) == limit
    assert specs[-1].max_msgs == compression.B3_MAX_MSGS
    assert specs[0].max_msgs >= compression.KEEP_MIN


def test_parse_bucket_matrix_accepts_custom_and_rejects_invalid():
    specs = compression.parse_bucket_matrix("6:1200,12:1980:65,5:2500")
    assert len(specs) == 3
    assert (specs[0].max_msgs, specs[0].max_tokens, specs[0].evict_pct) == (6, 1200, compression.EVICT_PCT)
    assert (specs[1].max_msgs, specs[1].max_tokens, specs[1].evict_pct) == (12, 1980, 65)
    for bad in ("", "6:1200", "0:500,5:500", "6:10,5:500", "6:1200:5,5:500", "bad"):
        with pytest.raises(ValueError):
            compression.parse_bucket_matrix(bad)


@pytest.mark.parametrize("role_a, role_b", [
    ("user", "assistant"),
    ("tool_call", "tool"),
], ids=["user-assistant-seam", "tool-call-result-seam"])
def test_split_evict_slice_snaps_paired_seam(role_a, role_b):
    # 5 одинаковых записей: 60% = 3, на границе индекса 2-3 лежит неразрывная пара (role_a, role_b)
    items = [
        {"_id": "0", "role": "user", "content": "a" * 330},
        {"_id": "1", "role": "assistant", "content": "b" * 330},
        {"_id": "2", "role": role_a, "content": "c" * 330},
        {"_id": "3", "role": role_b, "content": "d" * 330},
        {"_id": "4", "role": "user", "content": "e" * 330},
    ]
    evicted, kept = compression.split_evict_slice(items, evict_pct=60, keep_min=1)
    assert len(evicted) == 4 and len(kept) == 1
    assert evicted[-1]["_id"] == "3" and kept[0]["_id"] == "4"


@pytest.mark.parametrize("drop, expected_fragments, deleted_all", [
    ([1], ["Блок 0", compression.BLOCK_OMITTED_ONE, "Блок 2"], False),
    ([0, 1], [compression.BLOCK_OMITTED_MANY.format(n=2), "Блок 2"], False),
    ([0, 2], [compression.BLOCK_OMITTED_ONE, "Блок 1"], False),
    ([0, 1, 2], [], True),
], ids=["single-block", "adjacent-blocks", "disjoint-blocks", "all-blocks-dropped"])
def test_strip_ignored_blocks_places_placeholder_or_drops(drop, expected_fragments, deleted_all):
    doc = {"_id": "m1", "role": "user", "content": "Блок 0\n\nБлок 1\n\nБлок 2"}
    res = compression.strip_ignored_blocks(doc, drop, max_lines=5, max_chars=40)
    if deleted_all:
        assert res is None
    else:
        assert res is not None
        for frag in expected_fragments:
            assert frag in res["content"]


def test_validate_local_compact_plan_blocks_black_hole_and_allows_same_channel():
    spec = compression.BucketSpec(level=1, max_msgs=6, max_tokens=900)
    cap = compression.local_slot_cap(spec)  # (900 // 6) * 2 = 300
    items = [
        {"_id": "0", "role": "summary", "content": "w" * 200},
        {"_id": "1", "role": "summary", "content": "x" * 700},  # ~212 tok
        {"_id": "2", "role": "summary", "content": "y" * 700},  # ~212 tok -> сумма ~424 > cap=300
        {"_id": "3", "role": "summary", "content": "z" * 150},
        {"_id": "4", "role": "summary", "content": "k" * 150},
    ]
    assert compression.validate_local_compact_plan({"ignore": [], "groups": [[1, 2]]}, items, spec, cap) is None
    # Смешивание разных каналов тоже запрещено
    mixed = [dict(items[3], summary_channel="talk"), dict(items[4], summary_channel="thoughts")]
    assert compression.validate_local_compact_plan({"ignore": [], "groups": [[0, 1]]}, mixed, spec, cap) is None
    plan = compression.validate_local_compact_plan({"ignore": [], "groups": [[3, 4]]}, items, spec, cap)
    assert plan is not None and plan.groups == [[3, 4]]


def test_validate_ai_plan_normalizes_dotted_block_ids():
    # Модель может указать {"1": "1.1"} или {"1": ["1.0", "1.2"]} вместо индексов после точки
    p1 = compression.validate_ai_plan(
        {"ignore": [], "ignore_blocks": {"1": "1.1"}, "defer": [], "groups": [[0, 1, 2]]},
        3,
        block_counts=[1, 3, 1],
    )
    assert p1 is not None and p1.ignore_blocks == {1: [1]}

    p2 = compression.validate_ai_plan(
        {"ignore": [], "ignore_blocks": {"1": ["1.0", "1.2"]}, "defer": [], "groups": [[0, 1, 2]]},
        3,
        block_counts=[1, 4, 1],
    )
    assert p2 is not None and p2.ignore_blocks == {1: [0, 2]}


async def test_cold_start_converges_all_buckets_inside_quota(mongo_db, deps):
    # После сжатия при холодном старте все бакеты матрицы B0..B3 в квоте (повторное сжатие не требуется)
    _insert(mongo_db, 30)
    await compression.compress_session_history("s1", LLM, summarizer=_summarizer("сводка"), **deps)
    remaining = SessionRepo(mongo_db).get_all_for_compression("s1")
    assert not any(compression.bucket_overflow(remaining).values())
    assert len(remaining) <= compression.HISTORY_LIMIT


def _seed_avalanche_full(db):
    for i in range(3):
        db.sessions.insert_one(_msg(f"b2-{i}", f"старый B2 {i}", role="summary", minute=-60 + i,
                                    is_summary=True, compression_level=2, time_range=f"10:0{i} - 10:0{i}"))
    for i in range(4):
        db.sessions.insert_one(_msg(f"b1-{i}", f"средний B1 {i}", role="summary", minute=-30 + i,
                                    is_summary=True, compression_level=1, time_range=f"11:0{i} - 11:0{i}"))
    for i in range(4):
        db.sessions.insert_one(_msg(f"b0-{i}", f"свежий raw {i}", minute=i))


def _seed_avalanche_empty_b0(db):
    for i in range(4):
        db.sessions.insert_one(_msg(f"b1-{i}", f"сводка B1 {i}", role="summary", minute=-20 + i,
                                    is_summary=True, compression_level=1, time_range=f"11:0{i} - 11:0{i}"))


def _seed_avalanche_b3_overflow(db):
    for i in range(4):
        db.sessions.insert_one(_msg(f"b3-{i}", f"эпоха B3 {i}", role="summary", minute=-90 + i,
                                    is_summary=True, compression_level=3, time_range=f"09:0{i} - 09:0{i}"))
    for i in range(9):
        db.sessions.insert_one(_msg(f"b2-{i}", f"средний B2 {i}", role="summary", minute=-50 + i,
                                    is_summary=True, compression_level=2, time_range=f"10:0{i} - 10:0{i}"))


@pytest.mark.parametrize("seed_fn, min_b0, max_b0, expected_levels_present, planner_factory", [
    (_seed_avalanche_full, 1, 2, {1, 2, 3}, None),
    (
        lambda db: [db.sessions.insert_one(_msg(f"r-{i}", f"реплика {i}", minute=i)) for i in range(2)],
        0,
        0,
        {1},
        None,
    ),
    (
        lambda db: [db.sessions.insert_one(_msg(f"b3-{i}", f"эпоха {i}", role="summary", minute=-10 + i,
                                                is_summary=True, compression_level=3, time_range=f"10:0{i} - 10:0{i}")) for i in range(2)],
        0,
        0,
        {3},
        None,
    ),
    (
        lambda db: [
            db.sessions.insert_one(_msg(f"r-{i}", txt, minute=i))
            for i, txt in enumerate(("кофеварка эспрессо", "роутер wireguard", "диск nvme", "авторизация ssh"))
        ],
        1,
        1,
        {1},
        lambda: (lambda items, src, dst, cfg: {"ignore": [], "defer": [2], "groups": [[0, 1]]} if len(items) == 3 else None),
    ),
    (_seed_avalanche_empty_b0, 0, 0, {2}, None),
    (_seed_avalanche_b3_overflow, 0, 0, {3}, None),
], ids=["full-avalanche", "two-items-b0", "two-items-b3", "force-clears-defer", "empty-b0-promotes-upper", "b3-overflow-capped"])
async def test_force_triggers_upward_avalanche_across_buckets(
    mongo_db, deps, seed_fn, min_b0, max_b0, expected_levels_present, planner_factory,
):
    """force=True поднимает старую порцию n (60%, min 2; при 2 — обе) вверх B2->B3, B1->B2, B0->B1 и держит B3 <= 5."""
    seed_fn(mongo_db)
    custom_planner = planner_factory() if planner_factory else None

    async def merger(texts, cfg, prior):
        return "слитая: " + " + ".join(t.split(":")[0] for t in texts)

    async def planner(items, src, dst, cfg):
        if custom_planner and src == 0:
            return custom_planner(items, src, dst, cfg)
        return None

    await compression.compress_session_history(
        "s1", LLM, summarizer=_summarizer("сводка B0"), merger=merger,
        planner=planner if custom_planner else None, force=True, **deps,
    )
    remaining = SessionRepo(mongo_db).get_all_for_compression("s1")
    parts = compression.partition_buckets(remaining)
    assert min_b0 <= len(parts[0]) <= max_b0
    assert not any(compression.bucket_overflow(remaining).values())
    assert len(parts[3]) <= compression.B3_MAX_MSGS
    present = {lvl for lvl in (1, 2, 3) if parts[lvl]}
    assert expected_levels_present.issubset(present)
    # Хронология сверху вниз сохранена: B3 старше B2 старше B1 старше B0
    for hi, lo in ((3, 2), (2, 1), (1, 0)):
        if parts[hi] and parts[lo]:
            assert max(m["timestamp"] for m in parts[hi]) <= min(m["timestamp"] for m in parts[lo])
    if expected_levels_present == {1, 2, 3}:
        assert all("старый B2" in d["content"] for d in parts[3])
        assert any("средний B1" in d["content"] for d in parts[2])


@pytest.mark.parametrize("tool_name, expect_thoughts", [
    ("remember", False),
    ("restart_component", True),
], ids=["remember-deduped", "real-tool-kept"])
async def test_redundant_remember_tool_call_with_talk_does_not_spawn_duplicate_thought_summary(
    mongo_db, deps, tool_name, expect_thoughts,
):
    """Рутинный remember рядом с репликами разговора не плодит дубль thoughts-сводки, а реальные tool_calls сохраняют thoughts-сводку; аргументы >= 120 симв. не обрезаются."""
    assert compression.TOOL_ARG_BRIEF_CHARS >= 160
    long_fact = "Используем SQLite WAL со значением synchronous=NORMAL и таймаутом busy_timeout=5000ms для стабильной записи истории"
    brief = compression._brief_tool_args({"text": long_fact})
    assert "synchronous=NORMAL" in brief and not brief.endswith("…")

    docs = [
        _msg("u1", "Переводим базу на SQLite WAL с нормальной синхронизацией", role="user", minute=0),
        {
            **_msg("tc1", "", role="tool_call", minute=1, tool_name=tool_name),
            "tool_args": {"text": long_fact} if tool_name == "remember" else {"component": "gateway"},
        },
        _msg("t1", "ok", role="tool", minute=2),
        _msg("a1", "Зафиксировала настройку SQLite WAL.", role="assistant", minute=3),
    ]
    for d in docs:
        mongo_db.sessions.insert_one(d)

    thought_calls = []

    async def thought_sum(msgs, cfg, prior):
        thought_calls.append(msgs)
        return f"Мысль про {tool_name}"

    async def planner(items, src, dst, cfg):
        return {"ignore": [], "ignore_blocks": {}, "defer": [], "groups": [list(range(len(items)))]}

    await compression.compress_session_history(
        "s1", LLM,
        summarizer=_summarizer("Сводка разговора про SQLite"),
        thought_summarizer=thought_sum,
        planner=planner,
        force=True,
        **deps,
    )
    remaining = SessionRepo(mongo_db).get_all_for_compression("s1")
    th_summaries = [d for d in remaining if d.get("is_summary") and d.get(compression.SUMMARY_CHANNEL) == compression.THOUGHTS_CHANNEL]
    talk_summaries = [d for d in remaining if d.get("is_summary") and d.get(compression.SUMMARY_CHANNEL) != compression.THOUGHTS_CHANNEL]
    assert len(talk_summaries) == 1
    if expect_thoughts:
        assert len(thought_calls) == 1 and len(th_summaries) == 1
    else:
        assert len(thought_calls) == 0 and len(th_summaries) == 0
        archived = list(mongo_db.sessions_archive.find({"session_id": "s1"}))
        assert any(d.get("msg_id") == "m-tc1" for d in archived)


@pytest.mark.parametrize("tail, expect_alive", [
    ([{"role": "summary", "content": "talk", "source_msgs": 4}] * 3, False),
    ([{"role": "summary", "content": "talk", "source_msgs": 12}], False),
    ([{"role": "summary", "content": "thought", "summary_channel": "thoughts", "source_msgs": 10},
      {"role": "user", "content": "привет"}], True),
    ([{"role": "tool", "tool_name": "load_skill", "content": "# self-recovery\nтело 2", "linger": True}], False),
], ids=["talk-summaries-expire", "single-big-talk-summary-expires", "thoughts-summary-does-not-expire", "newer-duplicate-expires-old"])
def test_linger_alive_counts_talk_summaries_and_dedups_skills(tail, expect_alive):
    skill = {"_id": "sk0", "role": "tool", "tool_name": "load_skill", "content": "# self-recovery\nтело 1", "linger": True}
    msgs = [skill, *tail]
    assert compression._linger_alive(msgs, 0) is expect_alive


def test_select_b0_eviction_expires_linger_across_summaries_and_drains_warm_overflow():
    spec = compression.BucketSpec(level=0, max_msgs=6, max_tokens=1200)
    old_skill = {"_id": "sk0", "role": "tool", "tool_name": "load_skill", "content": "# self-recovery\nинструкция", "linger": True}
    old_sum = [
        {"_id": f"sum-{i}", "role": "summary", "content": "ранее", "compression_level": 1, "source_msgs": 4}
        for i in range(3)
    ]
    # В B0 лишь 1 user после скилла, но в all_msgs после скилла ещё 3 talk-сводки -> скилл должен уйти
    b0_with_expired_skill = [
        old_skill,
        {"_id": "u0", "role": "user", "content": "проверь стенд"},
        {"_id": "a0", "role": "assistant", "content": "проверяю"},
        {"_id": "u1", "role": "user", "content": "дальше"},
        {"_id": "a1", "role": "assistant", "content": "готово"},
    ]
    all_msgs = [b0_with_expired_skill[0], *old_sum, *b0_with_expired_skill[1:]]
    ev = compression._select_b0_eviction(b0_with_expired_skill, spec, total_msgs=8, total_limit=30, force=False, all_msgs=all_msgs)
    assert any(m["_id"] == "sk0" for m in ev)

    # Тёплый B0 15/6 с жирным первым сообщением сбрасывает >= 9 записей за один проход и возвращает B0 <= 6
    fat_first = {"_id": "fat", "role": "user", "content": "большой текст " * 400}
    warm_b0 = [fat_first] + [{"_id": f"m{i}", "role": "user" if i % 2 == 0 else "assistant", "content": f"ход {i}"} for i in range(14)]
    ev_warm = compression._select_b0_eviction(
        warm_b0, spec, total_msgs=18, total_limit=30, force=False, all_msgs=[*old_sum, *warm_b0],
    )
    assert len(ev_warm) >= 9 and len(warm_b0) - len(ev_warm) <= spec.max_msgs


@pytest.mark.parametrize("text, duplicate, expect_rescued", [
    ("Оффтоп_2 ага, просто мимо прохожу", False, False),
    ("ага", False, False),
    ("повтори ещё раз ровно это", True, False),
    ("Не тупи а делай нормально блять .. размышлаяя", False, True),
    ("Почему?", False, True),
    ("чинить тут http://localhost:8000/apps?lang=en", False, True),
], ids=["short-offtopic-allowed", "filler-allowed", "literal-dup-allowed", "critique-rescued", "question-rescued", "url-rescued"])
async def test_plan_slice_rescues_protected_user_messages_from_ignore(text, duplicate, expect_rescued):
    items = [
        {"role": "user", "content": text},
        {"role": "assistant", "content": "принято"},
        {"role": "user", "content": text if duplicate else "другой вопрос по делу"},
    ]

    async def bad_planner(batch, src, dst, cfg):
        return {"ignore": [0], "ignore_blocks": {}, "defer": [], "groups": [[1, 2]]}

    plan = await compression._plan_slice(items, 0, 1, LLM, bad_planner, session_id="s1")
    if expect_rescued:
        assert 0 not in plan.ignore and any(0 in g for g in plan.groups)
        assert all(compression.GROUP_MIN <= len(g) <= compression.GROUP_MAX for g in plan.groups)
    else:
        assert 0 in plan.ignore


async def test_unforced_compress_passes_all_msgs_to_expire_linger_and_drain_warm_b0(mongo_db, deps):
    # Реальный сбой из 100/3 прогона: основной цикл compress_session_history (force=False) обязан
    # передавать all_msgs в _evict_b0_to_b1, чтобы протухший из-за B1-сводок linger-скилл уходил из B0.
    mongo_db.sessions.insert_one({
        **_msg("sk-old", "# self-recovery\nинструкция", role="tool", minute=0),
        "tool_name": "load_skill",
        "linger": True,
    })
    for i in range(3):
        mongo_db.sessions.insert_one(_msg(
            f"b1-{i}", f"Разговорный блок {i}", role="summary", minute=10 + i,
            is_summary=True, compression_level=1, source_msgs=4, time_range=f"10:0{i} - 10:0{i}",
        ))
    topics = [
        ("Настрой nginx для прокси на порт 8080", "Прокси nginx настроен на порт 8080."),
        ("Проверь размер базы данных SQLite на диске", "База занимает 12 мегабайт."),
        ("Добавь ротацию логов шлюза по 5 мегабайт", "Ротация логов настроена успешно."),
        ("Какая температура процессора под нагрузкой?", "Температура держится на уровне 58 градусов."),
    ]
    for i in range(8):
        text = topics[i // 2][i % 2]
        mongo_db.sessions.insert_one(_msg(
            f"r-{i}", text, role="user" if i % 2 == 0 else "assistant", minute=20 + i,
        ))

    async def merger(texts, cfg, prior):
        return "слитая B2: " + "; ".join(texts)

    async def thought_sum(msgs, cfg, prior):
        return "Мысль: прочитан скилл self-recovery"

    await compression.compress_session_history(
        "s1", LLM, summarizer=_summarizer("сводка"), merger=merger,
        thought_summarizer=thought_sum, force=False, **deps,
    )
    remaining = SessionRepo(mongo_db).get_all_for_compression("s1")
    parts = compression.partition_buckets(remaining)
    assert not any(m.get("linger") for m in parts[0])
    assert len(parts[0]) <= compression.build_bucket_matrix()[0].max_msgs
    assert not any(
        d.get("role") == "summary" and any(k in d for k in ("linger", "tool_name", "tool_args", "tool_calls"))
        for d in remaining
    )
