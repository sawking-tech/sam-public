"""Сквозной интеграционный тест сжатия истории со всеми событиями, флоу и идеальным моком LM.

Реальные компоненты:
- SQLite хранилище (`create_sqlite_bundle`);
- шина событий (`EventBus` + подписка истории + слушатели событий);
- наблюдатель и ворота простоя (`CompressionWatch` + `IdleGate`);
- планировщик, каскад и сборка контекста (`compression`, `agent._plan_*`, `agent._summarize_*`, `agent._merge_*`);
- модельная сборка треда (`runner.build_messages`) и CLI (`gateway.compression_cli`).

Подменена только граница сети (`agent.llm_client.make_llm_call`) через `IdealLLMResponder`,
который парсит реальный промпт, сохраняет журнал вызовов и возвращает идеальный ответ модели.
"""
from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from common.cli_base import EXIT_OK
from gateway import agent, compression, compression_cli, runner
from gateway.compression_watch import CompressionWatch
from gateway.event_bus import EventBus
from gateway.idle_gate import IdleGate
from gateway.storage import create_sqlite_bundle
from tests.fakes_core import runner_deps

_ITEM_RE = re.compile(r"^\[(\d+)\](?:\s+id=\S+)?\s+\([^)]+\)\s*(.*)$")
_SUBBLOCK_RE = re.compile(r"^\s+\[(\d+)\.(\d+)\]\s+\([^)]+\)\s*(.*)$")
_ORIG_BUILD_BUCKET_MATRIX = compression.build_bucket_matrix


@pytest.fixture(autouse=True)
def pin_legacy_matrix_30(monkeypatch):
    """Фиксирует матрицу L=30, B3=5 для сквозных сценариев, рассчитанных на 30 сообщений."""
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
    def __init__(self, start: float = 100.0):
        self.t = start

    def __call__(self) -> float:
        return self.t

    async def sleep(self, seconds: float) -> None:
        self.t += seconds
        await asyncio.sleep(0)


def _fake_resp(text: str):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=text))],
        usage=None,
    )


class IdealLLMResponder:
    """Умный мок LM: классифицирует реальный промпт SAM и возвращает идеальный детерминированный ответ."""

    def __init__(self, *, local_mode: str = "compact"):
        self.local_mode = local_mode
        self.calls: list[dict[str, str]] = []

    @staticmethod
    def classify(prompt: str) -> str:
        if "пересекает границу в бакет B" in prompt:
            return "buffer_plan"
        if "локально снизу вверх" in prompt:
            return "local_compact"
        if "соседние сводки одного разговора" in prompt:
            return "merge"
        if "мои мысли, вызовы инструментов" in prompt:
            return "thoughts"
        if "ПРЕДЫДУЩЕЕ РЕЗЮМЕ:" in prompt:
            return "diff"
        return "base"

    @staticmethod
    def _parse_items(prompt: str) -> list[dict]:
        items: dict[int, dict] = {}
        cur: int | None = None
        for line in prompt.splitlines():
            m = _ITEM_RE.match(line)
            if m:
                idx = int(m.group(1))
                cur = idx
                items[idx] = {"idx": idx, "line": line, "text": m.group(2), "subblocks": []}
                continue
            sm = _SUBBLOCK_RE.match(line)
            if sm and cur is not None:
                items[cur]["subblocks"].append((int(sm.group(2)), sm.group(3)))
        return [items[k] for k in sorted(items)]

    def _reply_buffer_plan(self, prompt: str) -> str:
        items = self._parse_items(prompt)
        n = len(items)
        ignore: list[int] = []
        ignore_blocks: dict[str, list[int]] = {}
        defer: list[int] = []

        for it in items:
            idx = it["idx"]
            low_text = it["text"].lower()
            if "оффтоп" in low_text or "ага, просто мимо" in low_text:
                ignore.append(idx)
                continue
            noisy_subs = [j for j, txt in it["subblocks"] if "шумный_блок" in txt.lower()]
            if noisy_subs and len(noisy_subs) < len(it["subblocks"]):
                ignore_blocks[str(idx)] = noisy_subs

        if n >= 4 and "НОВАЯ_ТЕМА_ШОВ" in items[-1]["line"] + items[-1]["text"] and (n - 1) not in ignore:
            active_without_last = [i for i in range(n - 1) if i not in ignore]
            if len(active_without_last) >= 2:
                defer = [n - 1]

        skip = set(ignore) | set(defer)
        active = [it["idx"] for it in items if it["idx"] not in skip]
        groups: list[list[int]] = []
        cur: list[int] = []
        for idx in active:
            cur.append(idx)
            if len(cur) == 3:
                groups.append(cur)
                cur = []
        if cur:
            if groups and len(cur) == 1 and len(groups[-1]) < 4:
                groups[-1].extend(cur)
            else:
                groups.append(cur)

        plan = {"ignore": ignore, "ignore_blocks": ignore_blocks, "defer": defer, "groups": groups}
        return f"<think>Размечаю срез: ignore={ignore}, blocks={ignore_blocks}, defer={defer}</think>\n{json.dumps(plan, ensure_ascii=False)}"

    def _reply_local_compact(self, prompt: str) -> str:
        items = self._parse_items(prompt)
        if self.local_mode == "refuse":
            return json.dumps({"ignore": [], "ignore_blocks": {}, "groups": []})
        if self.local_mode == "black_hole" and len(items) >= 2:
            plan = {"ignore": [], "ignore_blocks": {}, "groups": [[len(items) - 2, len(items) - 1]]}
            return json.dumps(plan)

        ignore: list[int] = []
        ignore_blocks: dict[str, list[int]] = {}
        for it in items:
            idx = it["idx"]
            if "оффтоп_локальный" in it["text"].lower():
                ignore.append(idx)
            noisy = [j for j, txt in it["subblocks"] if "шумный_блок" in txt.lower()]
            if noisy and len(noisy) < len(it["subblocks"]):
                ignore_blocks[str(idx)] = noisy

        groups: list[list[int]] = []
        tail = [it["idx"] for it in items[-2:] if it["idx"] not in ignore and str(it["idx"]) not in ignore_blocks]
        if len(tail) == 2 and tail[1] == tail[0] + 1:
            groups.append(tail)

        plan = {"ignore": ignore, "ignore_blocks": ignore_blocks, "groups": groups}
        return f"<think>Локально разгружаю низ бакета</think>\n{json.dumps(plan, ensure_ascii=False)}"

    def _reply(self, kind: str, prompt: str) -> str:
        if kind == "buffer_plan":
            return self._reply_buffer_plan(prompt)
        if kind == "local_compact":
            return self._reply_local_compact(prompt)
        if kind == "merge":
            body = prompt.split("ПЕРВАЯ СВОДКА ПАРЫ:", 1)[-1].strip()
            snippet = " ".join(body.replace("\n", " ").split())[:90]
            return f"Укрупнённо: {snippet}"
        if kind == "thoughts":
            return "Решила: зафиксированы служебные вызовы и проверка стенда."
        # BASE / DIFF
        frag_marker = "НОВЫЙ ФРАГМЕНТ:" if kind == "diff" else "ФРАГМЕНТ ДЛЯ РЕЗЮМИРОВАНИЯ:"
        fragment = prompt.split(frag_marker, 1)[-1].strip()
        kept_note = " | сохранена суть с плейсхолдером" if "опущено как неважное" in fragment else ""
        prefix = "ВАЖНО: " if kind == "base" else ""
        return f"{prefix}зафиксирована тема фрагмента{kept_note}."

    async def __call__(self, llm_config: dict, **kwargs):
        prompt = kwargs["messages"][0]["content"]
        kind = self.classify(prompt)
        response = self._reply(kind, prompt)
        self.calls.append({"kind": kind, "prompt": prompt, "response": response})
        return _fake_resp(response)


@pytest.fixture(autouse=True)
def _clean_compression_state():
    compression._compress_hashes.clear()
    compression._compress_in_progress.clear()
    compression._failed_at.clear()
    yield
    compression._compress_hashes.clear()
    compression._compress_in_progress.clear()
    compression._failed_at.clear()


def _wire_stand(tmp_path, monkeypatch, responder: IdealLLMResponder, *, gate_idle_s: float = 0.0, min_gap_s: float = 0.0):
    bundle = create_sqlite_bundle(tmp_path / "sam.db")
    clock = _Clock()
    gate = IdleGate(idle_s=gate_idle_s, clock=clock, poll_s=0.01, sleep=clock.sleep, timer=clock)
    events: list[tuple[str, dict]] = []

    monkeypatch.setattr(agent.llm_client, "make_llm_call", responder)

    async def _get_llm():
        return {"model": "ideal-test-lm", "source": "mock"}

    bus = EventBus()
    bus.add_listener(lambda kind, data: events.append((kind, data)))
    bus.set_db(bundle.sqlite_store)

    def _schedule(sid: str, urgent: bool) -> bool:
        return compression.schedule_background_compression(
            sid,
            _get_llm,
            session_repo=bundle.session_repo,
            archive_repo=bundle.archive_repo,
            meta_repo=bundle.meta_repo,
            summarizer=agent._summarize_chunk,
            thought_summarizer=agent._summarize_thoughts,
            merger=agent._merge_summaries,
            planner=agent._plan_buffer_split,
            local_planner=agent._plan_bucket_local_compact,
            is_trivial_summary=agent._is_trivial_summary,
            event_emit=bus.emit,
            gate=gate if gate_idle_s > 0 else None,
            urgent=urgent,
            idle_max_s=10.0,
            status=watch,
        )

    watch = CompressionWatch(
        bundle.session_repo.get_all_for_compression,
        bundle.archive_repo.last_compressed_at,
        _schedule,
        clock=clock,
        min_gap_s=min_gap_s,
    )
    bus.set_history_listener(watch.on_history_write)
    return bundle, bus, watch, gate, clock, events


async def _wait_compress(session_id: str) -> None:
    task = next((t for t in asyncio.all_tasks() if t.get_name() == f"compress:{session_id}"), None)
    if task is not None:
        await task


async def test_e2e_cold_start_events_b0_to_b1_blocks_defer_and_cache(tmp_path, monkeypatch):
    responder = IdealLLMResponder()
    bundle, bus, watch, _, _, events = _wire_stand(tmp_path, monkeypatch, responder)
    sid = "e2e-cold"
    try:
        # 29 разнообразных записей через EventBus: холодный старт не сжимается и LM не зовётся
        for i in range(29):
            if i == 2:
                bus.emit("user_message", {"session": sid, "content": "Оффтоп_2 ага, просто мимо прохожу"})
            elif i == 5:
                text = (
                    "ШУМНЫЙ_БЛОК 0: длинное вступление ни о чём про погоду вчера\n\n"
                    "ШУМНЫЙ_БЛОК 1: повтор про настройки старого монитора\n\n"
                    "ВАЖНЫЙ_БЛОК 2: порог кеша ставим 95 процентов на постоянку"
                )
                bus.emit("user_message", {"session": sid, "content": text})
            elif i == 8:
                bus.emit("tool_call", {"session": sid, "name": "radar_where", "args": {"person": "Ирина"}})
            elif i == 9:
                bus.emit("tool_result", {"session": sid, "name": "radar_where", "content": "кабинет", "linger": True})
            elif i == 25:
                bus.emit("user_message", {"session": sid, "content": "НОВАЯ_ТЕМА_ШОВ стартуем деплой на стенд"})
            elif i % 2 == 0:
                bus.emit("user_message", {"session": sid, "content": f"Вопрос номер {i} по архитектуре шины {i * 17}"})
            else:
                bus.emit("assistant_reply", {"session": sid, "content": f"Ответ номер {i}: проверено для шага {i * 13}"})

        assert responder.calls == []
        assert not watch.status()["sessions"][sid]["above_ceiling"]

        # 30-е сообщение пересекает холодный потолок L=30 -> urgent сжатие в фоне
        bus.emit("assistant_reply", {"session": sid, "content": "Финальная реплика 29 завершает срез"})
        await asyncio.sleep(0)
        await _wait_compress(sid)

        # 1) Проверяем журнал вызовов LM: реально вызваны планировщик, BASE и DIFF
        kinds = [c["kind"] for c in responder.calls]
        assert "buffer_plan" in kinds
        assert "base" in kinds
        assert "diff" in kinds

        plan_prompts = [c["prompt"] for c in responder.calls if c["kind"] == "buffer_plan"]
        assert any(
            re.search(
                r"\[(\d+)\.0\].*ШУМНЫЙ_БЛОК 0.*\[\1\.1\].*ШУМНЫЙ_БЛОК 1.*\[\1\.2\].*ВАЖНЫЙ_БЛОК 2",
                p,
                re.DOTALL,
            )
            for p in plan_prompts
        )

        # 2) Проверяем, что в суммаризатор пришёл плейсхолдер вместо вырезанных блоков, без шумных кусков
        summ_prompts = [c["prompt"] for c in responder.calls if c["kind"] in ("base", "diff")]
        assert any("опущено как неважное (2 бл.); оригинал в архиве" in p for p in summ_prompts)
        assert any("порог кеша ставим 95 процентов" in p for p in summ_prompts)
        assert not any("ШУМНЫЙ_БЛОК 0" in p or "Оффтоп_2" in p for p in summ_prompts)

        # 3) Проверяем БД: оффтоп скрыт, defer ("НОВАЯ_ТЕМА_ШОВ") остался дословно в B0 и не в архиве
        visible = bundle.session_repo.get_all_for_compression(sid)
        assert any("НОВАЯ_ТЕМА_ШОВ" in (m.get("content") or "") and m["role"] != "summary" for m in visible)
        archived_rows = bundle.sqlite_store.fetchall(
            "SELECT content FROM sessions_archive WHERE session_id = ?", (sid,)
        )
        assert not any("НОВАЯ_ТЕМА_ШОВ" in (r["content"] or "") for r in archived_rows)
        ignored_rows = bundle.sqlite_store.fetchall(
            "SELECT json_extract(doc, '$.content') AS content, "
            "json_extract(doc, '$.ignore') AS ignore_reason "
            "FROM sessions WHERE session_id = ? AND ignored = 1",
            (sid,),
        )
        assert any("Оффтоп_2" in (r["content"] or "") and r["ignore_reason"] == compression.IGNORED_OFFTOPIC for r in ignored_rows)

        # 4) События на шине и /health-статус
        ev_types = [k for k, _ in events]
        assert compression.PROGRESS_EVENT in ev_types
        assert "context_compressed" in ev_types
        assert "compression_error" not in ev_types
        st = watch.status()["sessions"][sid]
        assert st["above_ceiling"] is False and st["last_error"] is None and len(st["buckets"]) == 4

        # 5) System-промпт статичен, сводки инлайн в треде, CLI видит те же бакеты
        history = bundle.session_repo.get_recent(sid, 50)
        built = runner.build_messages(runner_deps(), sid, "что дальше?", history, "", {"prompt_format": "standard"})
        assert "зафиксирована тема" not in built[0]["content"]
        assert any("[Сводка B1 |" in m["content"] for m in built[1:])

        import io
        out = io.StringIO()
        assert compression_cli.main(["status", "--session", sid, "--json"], repos=bundle, stdout=out) == EXIT_OK
        cli_status = json.loads(out.getvalue())
        assert cli_status["total_msgs"] == len(visible)
    finally:
        bundle.close()


async def test_e2e_step_a_local_compact_via_idle_gate_preserves_kv_prefix(tmp_path, monkeypatch):
    responder = IdealLLMResponder(local_mode="compact")
    bundle, bus, watch, gate, _, events = _wire_stand(tmp_path, monkeypatch, responder, gate_idle_s=60.0)
    sid = "e2e-step-a"
    t0 = datetime(2026, 12, 10, 10, 0)
    try:
        # Засеваем 13 сводок B1 (> B1.max_msgs=12): верх [0..8] кэширован, внизу оффтоп, шумный блок и пара
        for i in range(13):
            if i == 9:
                txt = "Оффтоп_локальный: просто тест паузы"
            elif i == 10:
                txt = "ШУМНЫЙ_БЛОК 0: длинный лог старта\n\nВАЖНЫЙ_БЛОК 1: прод на 8000 поднят"
            elif i == 11:
                txt = "Обсудили кэш префикса часть 1"
            elif i == 12:
                txt = "Обсудили кэш префикса часть 2"
            else:
                txt = f"Закэшированная ранняя сводка B1 #{i}"
            bundle.session_repo.insert_summary({
                "session_id": sid,
                "msg_id": f"b1-{i:02d}",
                "timestamp": t0 + timedelta(minutes=i * 10),
                "role": "summary",
                "is_summary": True,
                "content": txt,
                "compression_level": 1,
                "time_from": f"10:{i:02d}",
                "time_to": f"10:{i + 1:02d}",
                "time_range": f"2026-12-10 10:{i:02d} - 10:{i + 1:02d}",
                "ts_from": (t0 + timedelta(minutes=i * 10)).isoformat(timespec="seconds"),
                "ts_to": (t0 + timedelta(minutes=i * 10 + 5)).isoformat(timespec="seconds"),
                "source_msgs": 3,
            })

        before_history = bundle.session_repo.get_recent(sid, 50)
        before_msgs = runner.build_messages(runner_deps(), sid, "проверка", before_history, "", {"prompt_format": "standard"})

        # Событие записи одной свежей реплики -> gate закрыт -> ставит ожидание, потом открываем ворота
        gate.touch()
        bus.emit("user_message", {"session": sid, "content": "Свежая реплика в B0"})
        await asyncio.sleep(0)
        assert watch.status()["sessions"][sid]["waiting_s"] is not None

        gate._clock.t += 61.0  # имитируем наступление тишины > idle_s
        await _wait_compress(sid)

        kinds = [c["kind"] for c in responder.calls]
        assert kinds == ["local_compact", "merge"]
        assert "buffer_plan" not in kinds  # Шаг B не запускался

        local_prompt = responder.calls[0]["prompt"]
        assert "13/12" in local_prompt and "[10.0]" in local_prompt and "[10.1]" in local_prompt

        # Ни одной сводки уровня 2 (KV-префикс верха B1 не переписан)
        after_visible = bundle.session_repo.get_all_for_compression(sid)
        b2 = [m for m in after_visible if m.get("role") == "summary" and m.get("compression_level") == 2]
        assert b2 == []
        assert len([m for m in after_visible if m.get("role") == "summary"]) <= 12

        # Оригинал записи с вырезанным подблоком заархивирован с reason='block_ignored'
        block_arch = bundle.sqlite_store.fetchall(
            "SELECT archive_reason, content FROM sessions_archive WHERE session_id = ? AND archive_reason = 'block_ignored'",
            (sid,),
        )
        assert len(block_arch) == 1 and "ШУМНЫЙ_БЛОК 0" in block_arch[0]["content"]

        # Верхний KV-префикс [0] + верхние сводки B1 (индексы 1..9) побайтно не изменились
        after_history = bundle.session_repo.get_recent(sid, 50)
        after_msgs = runner.build_messages(runner_deps(), sid, "проверка", after_history, "", {"prompt_format": "standard"})
        assert before_msgs[0] == after_msgs[0]
        assert before_msgs[1:10] == after_msgs[1:10]
    finally:
        bundle.close()


async def test_e2e_step_b_cascade_b1_to_b2_to_b3_and_b3_hard_cap(tmp_path, monkeypatch):
    # black_hole -> локальное слияние 2 огромных записей > slot_cap отклоняется, включается Шаг B до B3
    responder = IdealLLMResponder(local_mode="black_hole")
    bundle, bus, watch, _, _, events = _wire_stand(tmp_path, monkeypatch, responder)
    sid = "e2e-cascade"
    t0 = datetime(2026, 12, 1, 9, 0)
    try:
        # 13 сводок B1 + 7 B2 + 6 B3 (переполнены все три верхних бакета)
        idx = 0
        for lvl, count, src in ((3, 6, 10), (2, 7, 4), (1, 13, 2)):
            for j in range(count):
                idx += 1
                ts = t0 + timedelta(hours=idx)
                content = f"Сводка B{lvl} #{j}: " + ("длинный контекст недели " * (35 if j >= count - 2 and lvl == 1 else 6))
                bundle.session_repo.insert_summary({
                    "session_id": sid,
                    "msg_id": f"b{lvl}-{j}",
                    "timestamp": ts,
                    "role": "summary",
                    "is_summary": True,
                    "content": content,
                    "compression_level": lvl,
                    "time_from": ts.strftime("%H:%M"),
                    "time_to": (ts + timedelta(minutes=30)).strftime("%H:%M"),
                    "time_range": f"{ts.strftime('%Y-%m-%d %H:%M')} - {(ts + timedelta(minutes=30)).strftime('%H:%M')}",
                    "ts_from": ts.isoformat(timespec="seconds"),
                    "ts_to": (ts + timedelta(minutes=30)).isoformat(timespec="seconds"),
                    "source_msgs": src,
                })

        bus.emit("user_message", {"session": sid, "content": "Запускаем проверку каскада"})
        await asyncio.sleep(0)
        await _wait_compress(sid)

        kinds = [c["kind"] for c in responder.calls]
        assert "local_compact" in kinds
        assert "buffer_plan" in kinds
        assert "merge" in kinds

        visible = bundle.session_repo.get_all_for_compression(sid)
        b3 = [m for m in visible if m.get("role") == "summary" and m.get("compression_level") == 3]
        assert 1 <= len(b3) <= compression.B3_MAX_MSGS
        assert sum(m.get("source_msgs") or 1 for m in visible) >= 6 * 10 + 7 * 4 + 13 * 2
        assert len(visible) <= compression.HISTORY_LIMIT
        assert any(k == compression.PROGRESS_EVENT and d.get("stage") == compression.STAGE_MERGE for k, d in events)
        assert any(k == "context_compressed" for k, _ in events)
        assert not any(k == "compression_error" for k, _ in events)
    finally:
        bundle.close()
