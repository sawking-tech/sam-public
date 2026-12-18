"""Тесты единого DI-корня логирования SAM (`common/logging.py`) и интеграции с сервисами."""
from __future__ import annotations

import io
import json
import logging
from pathlib import Path

import pytest

from common.logging import (
    CORE_FIELDS,
    DEFAULT_BACKUP_COUNT,
    DEFAULT_FILE_FORMAT,
    DEFAULT_FORMAT,
    DEFAULT_MAX_BYTES,
    DeduplicatingHandler,
    FingerprintLogDeduplicator,
    LogConfig,
    SamLogFormatter,
    SamLogger,
    TailRollupBuffer,
    TailRollupFileHandler,
    configure_logging,
    correlation_context,
    format_repeat_rate,
    get_correlation_id,
    get_logger,
    parse_log_line,
)
from radar import presence_log
from supervisor.logger import setup_supervisor_logger


@pytest.mark.parametrize("fmt", ["text", "json"])
def test_formatter_and_parse_roundtrip_with_core_and_extra_fields(fmt: str) -> None:
    buf = io.StringIO()
    cfg = LogConfig(service="Gateway", level="INFO", fmt=fmt, stream=True, logger_name=f"test.fmt.{fmt}")
    logger = configure_logging(cfg, stream_target=buf)
    sam_log = SamLogger(logger, service=cfg.service).bind(session="workpc", retries=2)

    sam_log.warning("turn slow", duration_ms=420, ok=False)
    raw_line = buf.getvalue().strip()

    parsed = parse_log_line(raw_line)
    assert parsed is not None
    assert set(CORE_FIELDS) <= set(parsed)
    assert parsed["level"] == "WARNING"
    assert parsed["service"] == "gateway"
    assert parsed["message"] == "turn slow"
    assert parsed["fields"]["session"] == "workpc"
    assert str(parsed["fields"]["duration_ms"]) == "420"
    assert parsed["fields"]["retries"] in (2, "2")
    assert parsed["fields"]["ok"] is False

    if fmt == "json":
        doc = json.loads(raw_line)
        assert doc["service"] == "gateway"
        assert doc["level"] == "WARNING"


def test_formatter_scrubs_secrets_in_message_and_fields() -> None:
    buf = io.StringIO()
    cfg = LogConfig(service="mcp", level="INFO", fmt="text", stream=True, logger_name="test.scrub")
    logger = configure_logging(cfg, stream_target=buf)
    sam_log = SamLogger(logger, service="mcp")

    sam_log.error("auth failed token=sk-secret-value-1234567890", api_key="sk-secret-other-9876543210")
    out = buf.getvalue()
    assert "sk-secret-value-1234567890" not in out
    assert "sk-secret-other-9876543210" not in out
    assert "[секрет]" in out


@pytest.mark.parametrize(
    "environ, explicit_level, expected_level, expected_fmt",
    [
        ({}, None, "INFO", "text"),
        ({"SAM_LOG_LEVEL": "warning", "SAM_LOG_FORMAT": "json"}, None, "WARNING", "json"),
        ({"SAM_LOG_LEVEL": "error", "SAM_LOG_LEVEL_GATEWAY": "debug"}, None, "DEBUG", "text"),
        ({"SAM_LOG_LEVEL_GATEWAY": "error", "SAM_LOG_FORMAT": "bogus"}, "info", "INFO", "text"),
    ],
    ids=["defaults", "global-env", "per-service-override", "explicit-and-fallback-fmt"],
)
def test_log_config_from_env_precedence(
    environ: dict[str, str],
    explicit_level: str | None,
    expected_level: str,
    expected_fmt: str,
) -> None:
    cfg = LogConfig.from_env("Gateway", environ=environ, level=explicit_level)
    assert cfg.service == "gateway"
    assert cfg.level == expected_level
    assert cfg.fmt == expected_fmt
    assert cfg.file_fmt == (expected_fmt if "SAM_LOG_FORMAT" in environ else DEFAULT_FILE_FORMAT)
    assert cfg.max_bytes == DEFAULT_MAX_BYTES
    assert cfg.backup_count == DEFAULT_BACKUP_COUNT
    assert cfg.dedup is True


def test_sam_logger_bind_does_not_mutate_parent_and_configure_is_idempotent() -> None:
    buf1 = io.StringIO()
    buf2 = io.StringIO()
    name = "test.sam.idempotent"
    cap_name = "test.sam.captured"

    class _KeepOnlyFlag(logging.Filter):
        def filter(self, record: logging.LogRecord) -> bool:
            return "drop" not in record.getMessage()

    cap_logger = logging.getLogger(cap_name)
    cap_logger.filters.clear()
    cap_logger.addFilter(_KeepOnlyFlag())

    configure_logging(LogConfig(service="gateway", fmt="text", logger_name=name), stream_target=buf1, capture_loggers=(cap_name,))
    configure_logging(LogConfig(service="gateway", fmt="text", logger_name=name), stream_target=buf2, capture_loggers=(cap_name,))

    base = get_logger("gateway", name=name)
    child = base.bind(req_id="abc")
    child.info("child msg")
    base.info("base msg")

    cap_logger.info("drop this line")
    cap_logger.info("keep this line")

    assert buf1.getvalue() == ""  # старый поток отцеплен при повторной настройке
    lines = buf2.getvalue().splitlines()
    assert len(lines) == 3
    assert "req_id=abc" in lines[0]
    assert "req_id=" not in lines[1]
    assert "keep this line" in lines[2]


def test_supervisor_and_radar_emit_unified_canonical_format(tmp_path: Path) -> None:
    sup_file = tmp_path / "sup.log"
    sup = setup_supervisor_logger(sup_file, stream=False, name="test.uni.sup")
    sup.info("started")

    radar_file = tmp_path / "radar.log"
    radar = presence_log.setup({
        presence_log.FILE_ENV: str(radar_file),
        presence_log.LEVEL_ENV: "INFO",
    })
    radar.warning("slow tick")

    # Повторный setup радара не плодит обработчики
    handlers_before = len(radar.handlers)
    presence_log.setup({presence_log.FILE_ENV: str(radar_file)})
    assert len(radar.handlers) == handlers_before

    sup_parsed = parse_log_line(sup_file.read_text(encoding="utf-8").splitlines()[-1])
    radar_parsed = parse_log_line(radar_file.read_text(encoding="utf-8").splitlines()[-1])

    assert sup_parsed is not None and sup_parsed["service"] == "supervisor" and sup_parsed["level"] == "INFO"
    assert radar_parsed is not None and radar_parsed["service"] == "radar" and radar_parsed["level"] == "WARNING"
    for h in list(sup.handlers) + list(radar.handlers):
        h.close()
    radar.handlers.clear()


def _make_record(msg: str, ts: float, *, level: int = logging.INFO, fields: dict | None = None) -> logging.LogRecord:
    rec = logging.LogRecord("test.dedup", level, __file__, 1, msg, (), None)
    rec.created = ts
    rec.msecs = (ts - int(ts)) * 1000.0
    if fields is not None:
        rec.sam_fields = dict(fields)
    return rec


@pytest.mark.parametrize(
    "count, duration_s, expected",
    [
        (5, 0.4, ""),
        (0, 5.0, ""),
        (120, 10.0, "12/s"),
        (15, 10.0, "1.5/s"),
        (3, 10.0, "18.0/m"),
    ],
)
def test_format_repeat_rate_variants(count: int, duration_s: float, expected: str) -> None:
    assert format_repeat_rate(count, duration_s) == expected


def test_fingerprint_deduplicator_handles_cycles_and_irregular_interleaving() -> None:
    dedup = FingerprintLogDeduplicator(service="gateway", max_keys=4, flush_s=10.0, idle_s=2.0)
    t0 = 1_797_550_000.0
    emitted: list[logging.LogRecord] = []

    # Нерегулярное чередование A A A B A A B A A B (7x A и 3x B)
    seq = ["A", "A", "A", "B", "A", "A", "B", "A", "A", "B"]
    for idx, msg in enumerate(seq):
        emitted.extend(dedup.ingest(_make_record(msg, t0 + idx * 0.2), ts_now=t0 + idx * 0.2))
    emitted.extend(dedup.flush_ready(t0 + 5.0))

    fmt = SamLogFormatter("gateway", fmt="text")
    rendered = [fmt.format(r) for r in emitted]
    assert len(rendered) == 4  # 1x A, 1x B, summary A (×6), summary B (×2)
    a_sum = next(r for r in emitted if r.getMessage() == "A" and getattr(r, "sam_fields", {}).get("repeat_count"))
    b_sum = next(r for r in emitted if r.getMessage() == "B" and getattr(r, "sam_fields", {}).get("repeat_count"))
    assert a_sum.sam_fields["repeat_count"] == 6
    assert b_sum.sam_fields["repeat_count"] == 2
    assert "×6" in getattr(a_sum, "sam_repeat_badge", "")
    assert "repeat_count=" not in fmt.format(a_sum)


def test_fingerprint_deduplicator_abc_cycle_single_suppression_storm_and_lru() -> None:
    dedup = FingerprintLogDeduplicator(service="mcp", max_keys=2, flush_s=10.0, idle_s=2.0)
    t0 = 1_797_550_100.0
    out: list[logging.LogRecord] = []

    # Цикл A B C x3 -> 3 мгновенных + по одному summary ×2 (max_keys=3 проверяем отдельным вызовом)
    dedup3 = FingerprintLogDeduplicator(service="mcp", max_keys=8, flush_s=10.0, idle_s=2.0)
    for step in range(9):
        msg = ("A", "B", "C")[step % 3]
        out.extend(dedup3.ingest(_make_record(f"{msg} restart={step}", t0 + step * 0.5), ts_now=t0 + step * 0.5))
    out.extend(dedup3.flush_all())
    assert len(out) == 6
    assert all(r.sam_fields["repeat_count"] == 2 for r in out[3:])

    # Единственный повтор (suppressed == 1) отдаётся чисто без ×1
    dedup_one = FingerprintLogDeduplicator(service="mcp", flush_s=10.0, idle_s=2.0)
    r1 = dedup_one.ingest(_make_record("ping", t0, fields={"status": 200}), ts_now=t0)
    r2 = dedup_one.ingest(_make_record("ping", t0 + 0.5, fields={"status": 200}), ts_now=t0 + 0.5)
    r3 = dedup_one.ingest(_make_record("ping", t0 + 1.0, fields={"status": 502}), ts_now=t0 + 1.0)
    flushed = dedup_one.flush_all()
    assert len(r1) == 1 and len(r2) == 0 and len(r3) == 1  # status=200 и status=502 не склеиваются
    assert len(flushed) == 1
    assert getattr(flushed[0], "sam_repeat_badge", "") == ""

    # Непрерывный шторм на 25с даёт промежуточные 10с бакеты со скоростью
    storm_dedup = FingerprintLogDeduplicator(service="gateway", flush_s=10.0, idle_s=2.0)
    storm_out: list[logging.LogRecord] = []
    for sec in range(25):
        storm_out.extend(storm_dedup.ingest(_make_record("timeout", t0 + sec), ts_now=t0 + sec))
    storm_out.extend(storm_dedup.flush_all())
    badges = [getattr(r, "sam_repeat_badge", "") for r in storm_out if getattr(r, "sam_repeat_badge", "")]
    assert len(badges) >= 2
    assert any("/s" in b or "/m" in b for b in badges)

    # LRU eviction сохраняет счётчик подавленного ключа при вытеснении третьим
    lru_out = []
    lru_out.extend(dedup.ingest(_make_record("K1", t0), ts_now=t0))
    lru_out.extend(dedup.ingest(_make_record("K1", t0 + 0.1), ts_now=t0 + 0.1))
    lru_out.extend(dedup.ingest(_make_record("K1", t0 + 0.2), ts_now=t0 + 0.2))
    lru_out.extend(dedup.ingest(_make_record("K2", t0 + 0.3), ts_now=t0 + 0.3))
    evicted = dedup.ingest(_make_record("K3", t0 + 0.4), ts_now=t0 + 0.4)
    assert any(r.getMessage() == "K1" and r.sam_fields.get("repeat_count") == 2 for r in evicted)


def test_correlation_context_jsonl_file_vs_text_stdout_and_handler_close(tmp_path: Path) -> None:
    buf = io.StringIO()
    log_file = tmp_path / "gw.log"
    cfg = LogConfig.from_env(
        "gateway",
        environ={},
        log_file=log_file,
        stream=True,
        logger_name="test.corr.dedup",
        dedup=True,
        dedup_flush_s=10.0,
        dedup_idle_s=5.0,
    )
    assert cfg.fmt == DEFAULT_FORMAT
    assert cfg.file_fmt == DEFAULT_FILE_FORMAT

    logger = configure_logging(cfg, stream_target=buf)
    sam_log = SamLogger(logger, service="gateway")
    assert get_correlation_id() is None

    with correlation_context("corr-42"):
        assert get_correlation_id() == "corr-42"
        for _ in range(4):
            sam_log.warning("upstream slow", status=502)
    assert get_correlation_id() is None

    for h in list(logger.handlers):
        h.flush()
        h.close()
        logger.removeHandler(h)

    text_lines = [ln for ln in buf.getvalue().splitlines() if ln.strip()]
    json_lines = [ln for ln in log_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(text_lines) == 2 and len(json_lines) == 1
    assert "status=502" in text_lines[1] and text_lines[1].endswith("]")
    assert "correlation_id=corr-42" in text_lines[0]
    assert "repeat_count=" not in text_lines[1]

    doc = json.loads(json_lines[0])
    assert doc["correlation_id"] == "corr-42"
    assert doc["message"] == "upstream slow"
    assert doc["repeat_count"] == 4
    assert doc["status"] == 502


def test_tail_rollup_buffer_and_file_handler_semantics(tmp_path: Path) -> None:
    now = 1_797_560_000.0

    def clock() -> float:
        return now

    log_file = tmp_path / "rollup.log"
    fmt = SamLogFormatter("gateway", fmt="json")
    handler = TailRollupFileHandler(
        log_file,
        formatter=fmt,
        service="gateway",
        tail_entries=16,
        info_bucket_s=3600.0,
        warn_bucket_s=60.0,
        sync_interval_s=0.0,
        clock=clock,
    )
    logger = logging.getLogger("test.rollup.disk")
    logger.handlers.clear()
    logger.setLevel(logging.INFO)
    logger.propagate = False
    logger.addHandler(handler)

    try:
        # 1. Редкие INFO heartbeat раз в 5 мин (в пределах 1ч окна) схлопываются в 1 строку на диске
        for step in range(3):
            ts = now + step * 300.0
            rec = _make_record("heartbeat: up=4/4", ts, level=logging.INFO)
            handler.emit(rec)
        lines = [json.loads(ln) for ln in log_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert len(lines) == 1
        assert lines[0]["repeat_count"] == 3
        assert "repeat_first_ts" in lines[0] and "repeat_last_ts" in lines[0]
        assert lines[0]["repeat_rate_s"] == pytest.approx(3 / 600.0, rel=1e-2)

        # 2. Разные эфемерные порты клиента тоже схлопываются на диске, а status 200 vs 502 - нет
        now += 700.0
        handler.emit(_make_record('127.0.0.1:56282 - "GET /logs" 200', now, fields={"status": 200}))
        handler.emit(_make_record('127.0.0.1:65473 - "GET /logs" 200', now + 5.0, fields={"status": 200}))
        handler.emit(_make_record('127.0.0.1:65473 - "GET /logs" 502', now + 6.0, fields={"status": 502}))
        lines2 = [json.loads(ln) for ln in log_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert len(lines2) == 3
        ok_doc = next(d for d in lines2 if d.get("status") == 200)
        assert ok_doc["repeat_count"] == 2
        assert any(d.get("status") == 502 and d.get("repeat_count") is None for d in lines2)

        # 3. Цикл A B C x3 -> ровно 3 строки на диске (по ×3), нерегулярный шум X X X Y X Y X -> 2 строки
        sub_file = tmp_path / "cycle.log"
        sub_h = TailRollupFileHandler(sub_file, formatter=SamLogFormatter("mcp", fmt="json"), service="mcp", sync_interval_s=0.0)
        t_c = 1_797_562_000.0
        for step in range(9):
            sub_h.emit(_make_record(("A", "B", "C")[step % 3], t_c + step))
        cycle_docs = [json.loads(ln) for ln in sub_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert len(cycle_docs) == 3
        assert [d["repeat_count"] for d in cycle_docs] == [3, 3, 3]
        assert [d["message"] for d in cycle_docs] == ["A", "B", "C"]
        sub_h.close()

        irr_file = tmp_path / "irr.log"
        irr_h = TailRollupFileHandler(irr_file, formatter=SamLogFormatter("mcp", fmt="json"), service="mcp", sync_interval_s=0.0)
        for idx, msg in enumerate(["X", "X", "X", "Y", "X", "Y", "X"]):
            irr_h.emit(_make_record(msg, t_c + idx))
        irr_docs = [json.loads(ln) for ln in irr_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert len(irr_docs) == 2
        by_msg = {d["message"]: d["repeat_count"] for d in irr_docs}
        assert by_msg == {"Y": 2, "X": 5}
        irr_h.close()

        # 4. WARNING/ERROR режется окном warn_bucket_s=60s, в отличие от 1ч окна INFO
        err_file = tmp_path / "err_win.log"
        err_h = TailRollupFileHandler(
            err_file, formatter=SamLogFormatter("gw", fmt="json"), service="gw",
            info_bucket_s=3600.0, warn_bucket_s=60.0, sync_interval_s=0.0,
        )
        err_h.emit(_make_record("boom", t_c, level=logging.ERROR))
        err_h.emit(_make_record("boom", t_c + 30.0, level=logging.ERROR))
        err_h.emit(_make_record("boom", t_c + 70.0, level=logging.ERROR))
        err_docs = [json.loads(ln) for ln in err_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert len(err_docs) == 2
        assert err_docs[0]["repeat_count"] == 2
        assert err_docs[1].get("repeat_count") is None
        err_h.close()
    finally:
        handler.close()
        logger.handlers.clear()


def test_tail_rollup_restart_hydration_and_external_file_safety(tmp_path: Path) -> None:
    log_file = tmp_path / "supervisor.log"
    t0 = 1_797_565_000.0

    h1 = TailRollupFileHandler(
        log_file, formatter=SamLogFormatter("supervisor", fmt="json"),
        service="supervisor", info_bucket_s=3600.0, sync_interval_s=0.0,
    )
    h1.emit(_make_record("heartbeat: up=4/4", t0))
    h1.emit(_make_record("heartbeat: up=4/4", t0 + 300.0))
    h1.emit(_make_record("heartbeat: up=4/4", t0 + 600.0))
    h1.close()
    assert len(log_file.read_text(encoding="utf-8").splitlines()) == 1

    # Рестарт процесса: новый handler гидратирует хвост и продолжает 4-й heartbeat в ту же строку
    h2 = TailRollupFileHandler(
        log_file, formatter=SamLogFormatter("supervisor", fmt="json"),
        service="supervisor", info_bucket_s=3600.0, sync_interval_s=0.0,
    )
    h2.emit(_make_record("heartbeat: up=4/4", t0 + 900.0))
    docs = [json.loads(ln) for ln in log_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(docs) == 1
    assert docs[0]["repeat_count"] == 4

    # Внешняя дописка/усечение не затирается следующими записями handler'а
    with open(log_file, "ab") as fh:
        fh.write((json.dumps({"ts": "2026-12-18 10:00:00", "level": "INFO", "service": "supervisor", "message": "ext"}) + "\n").encode("utf-8"))
    h2.emit(_make_record("heartbeat: up=4/4", t0 + 910.0))
    after_ext = [json.loads(ln) for ln in log_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert any(d["message"] == "ext" for d in after_ext)

    log_file.write_bytes(b"")
    h2.emit(_make_record("after-trunc", t0 + 920.0))
    after_trunc = [json.loads(ln) for ln in log_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(after_trunc) == 1 and after_trunc[0]["message"] == "after-trunc"
    h2.close()

    # Проверка чистой буферной гидрации без диска
    buf = TailRollupBuffer(service="supervisor", info_bucket_s=3600.0)
    raw = [
        (json.dumps({"ts": "2026-12-18 07:49:05", "level": "INFO", "service": "supervisor", "message": "heartbeat: ok"}) + "\n").encode("utf-8"),
        (json.dumps({"ts": "2026-12-18 07:54:07", "level": "INFO", "service": "supervisor", "message": "heartbeat: ok"}) + "\n").encode("utf-8"),
    ]
    consumed, dirty = buf.hydrate(raw)
    assert consumed == sum(len(r) for r in raw)
    assert dirty is True
    assert len(buf.entries) == 1 and buf.entries[0].count == 2


def test_tail_rollup_rewrite_overflow_preserves_frozen_prefix(tmp_path: Path) -> None:
    fmt = SamLogFormatter("gw", fmt="json")
    t0 = 1_797_566_000.0
    base_a = len((fmt.format(_make_record("A-", t0)) + "\n").encode("utf-8"))
    base_b = len((fmt.format(_make_record("B-", t0 + 1.0)) + "\n").encode("utf-8"))
    pad = max(1, (500 - base_a - base_b) // 2)
    msg_a = "A-" + ("x" * pad)
    msg_b = "B-" + ("y" * pad)
    len_a = len((fmt.format(_make_record(msg_a, t0)) + "\n").encode("utf-8"))
    len_b = len((fmt.format(_make_record(msg_b, t0 + 1.0)) + "\n").encode("utf-8"))
    assert len_a + len_b <= 512

    log_file = tmp_path / "overflow_rewrite.log"
    handler = TailRollupFileHandler(
        log_file,
        formatter=fmt,
        service="gw",
        max_tail_bytes=512,
        sync_interval_s=0.0,
    )
    try:
        handler.emit(_make_record(msg_a, t0))
        handler.emit(_make_record(msg_b, t0 + 1.0))
        handler.emit(_make_record(msg_a, t0 + 2.0))
        docs = [json.loads(ln) for ln in log_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert len(docs) == 2
        assert docs[0]["message"] == msg_b
        assert docs[0].get("repeat_count") is None
        assert docs[1]["message"] == msg_a
        assert docs[1]["repeat_count"] == 2

        handler.emit(_make_record("C-clean", t0 + 3.0))
        docs_after = [json.loads(ln) for ln in log_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert len(docs_after) == 3
        assert docs_after[0]["message"] == msg_b and docs_after[0].get("repeat_count") is None
        assert docs_after[1]["message"] == msg_a and docs_after[1]["repeat_count"] == 2
        assert docs_after[2]["message"] == "C-clean"
    finally:
        handler.close()
