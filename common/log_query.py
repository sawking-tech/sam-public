"""DuckDB-движок запросов, корреляции и интервального алертинга по логам SAM.

Чистый leaf-модуль (`common/`): читает JSONL и legacy-текстовые файлы `logs/*.log`
в единую in-memory таблицу DuckDB `logs`, вычисляет окна алертов с учётом
агрегированных повторов и даёт безопасный read-only SQL/структурированный поиск
для Cortex и SAM (`SET enable_external_access = false`).
"""
from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

import duckdb

from common import cli_base
from common.log_dsl import compile_kql, validate_kql, validate_re2_pattern
from common.log_tail import LOGS_DIR, list_logs, sanitize_log_name, scrub_log_text
from common.logging import normalize_level, normalize_service

DEFAULT_QUERY_LIMIT = 100
MAX_QUERY_LIMIT = 500

_REL_DURATION_RE = re.compile(r"^-?(?P<num>\d+(?:\.\d+)?)(?P<unit>[smhd])$", re.IGNORECASE)
_TIME_ONLY_RE = re.compile(r"^(?P<h>\d{2}):(?P<m>\d{2})(?::(?P<s>\d{2}))?$")
_DURATION_MULT = {"s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}

_ALLOWED_GROUP_BY: dict[str, str] = {
    "service": "service",
    "level": "level",
    "correlation_id": "correlation_id",
    "minute": "strftime(ts, '%Y-%m-%d %H:%M')",
    "message": "message",
}

_SQL_FORBIDDEN_RE = re.compile(
    r"\b(?:INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|REPLACE|TRUNCATE|ATTACH|DETACH|"
    r"COPY|PRAGMA|SET|CALL|EXPORT|IMPORT|INSTALL|LOAD|VACUUM|CHECKPOINT|"
    r"READ_CSV|READ_CSV_AUTO|READ_PARQUET|READ_JSON|READ_JSON_AUTO|READ_JSON_OBJECTS|"
    r"READ_NDJSON|READ_NDJSON_AUTO|READ_TEXT|READ_BLOB|GLOB|PARSE_FILENAME)\b",
    re.IGNORECASE,
)


def _local_tz_offset_s(ref_ts: float) -> float:
    """Смещение локального времени относительно UTC в секундах для `ref_ts`."""
    dt_local = datetime.fromtimestamp(ref_ts).replace(tzinfo=None)
    dt_utc = datetime.fromtimestamp(ref_ts, tz=timezone.utc).replace(tzinfo=None)
    return (dt_local - dt_utc).total_seconds()


def _scrub_row_value(val: Any) -> Any:
    if isinstance(val, str):
        return scrub_log_text(val)
    if isinstance(val, (datetime,)):
        return val.strftime("%Y-%m-%d %H:%M:%S")
    return val


def parse_time_bound(value: str | float | int | None, *, now_ts: float | None = None) -> float | None:
    """Разобрать границу времени: `'15m'`, `'-2h'`, `'06:40:00'`, ISO-дату или epoch."""
    if value is None:
        return None
    ref_now = time.time() if now_ts is None else float(now_ts)
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return None
    if text.lower() == "now":
        return ref_now

    m_rel = _REL_DURATION_RE.match(text)
    if m_rel:
        mult = _DURATION_MULT[m_rel.group("unit").lower()]
        return ref_now - float(m_rel.group("num")) * mult

    try:
        return float(text)
    except ValueError:
        pass

    m_time = _TIME_ONLY_RE.match(text)
    if m_time:
        base = datetime.fromtimestamp(ref_now)
        dt = base.replace(
            hour=int(m_time.group("h")),
            minute=int(m_time.group("m")),
            second=int(m_time.group("s") or 0),
            microsecond=0,
        )
        epoch = dt.timestamp()
        if epoch > ref_now + 3600.0:
            epoch -= 86400.0
        return epoch

    norm_iso = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        dt = datetime.fromisoformat(norm_iso)
    except ValueError as exc:
        raise ValueError(f"некорректный формат времени {value!r} (ожидается ISO, HH:MM:SS, 15m/2h/1d или epoch)") from exc
    return dt.timestamp()


def _read_file_lines(path: Path, *, max_bytes: int | None = None) -> list[str]:
    if not path.is_file():
        return []
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            truncated = False
            if max_bytes is not None and max_bytes > 0 and size > max_bytes:
                fh.seek(-max_bytes, os.SEEK_END)
                truncated = True
            raw = fh.read()
    except OSError:
        return []
    text = raw.decode("utf-8", errors="replace")
    if truncated:
        nl = text.find("\n")
        if nl != -1:
            text = text[nl + 1 :]
    return [ln for ln in text.splitlines() if ln.strip()]


def _resolve_target_services(
    logs_dir: Path,
    services: Iterable[str] | str | None,
) -> list[str]:
    available = list_logs(logs_dir)
    if services is None:
        return available
    raw_list = [services] if isinstance(services, str) else list(services)
    cleaned: list[str] = []
    for item in raw_list:
        s = str(item or "").strip()
        if not s:
            continue
        if s == "*":
            return available
        try:
            name = sanitize_log_name(s)
        except ValueError:
            name = normalize_service(s)
        if name in available and name not in cleaned:
            cleaned.append(name)
    return cleaned


_CREATE_EMPTY_LOGS_SQL = """
CREATE TABLE logs (
    ts TIMESTAMP,
    ts_epoch DOUBLE,
    level VARCHAR,
    service VARCHAR,
    file_service VARCHAR,
    message VARCHAR,
    correlation_id VARCHAR,
    repeat_count INTEGER,
    repeat_first_ts VARCHAR,
    repeat_last_ts VARCHAR,
    repeat_rate_s DOUBLE,
    fields_json VARCHAR,
    raw_line VARCHAR
)
"""

_MATERIALIZE_LOGS_SQL = r"""
CREATE TABLE logs AS
WITH src AS (
    SELECT
        file_service,
        raw_line,
        (LTRIM(raw_line) LIKE '{%' AND json_valid(LTRIM(raw_line))) AS is_json
    FROM raw_lines
),
parsed_parts AS (
    SELECT
        file_service,
        raw_line,
        is_json,
        CASE WHEN is_json THEN LTRIM(raw_line) ELSE NULL END AS j,
        regexp_extract(raw_line, '^\[?(?:(\d{4}-\d{2}-\d{2})[ T])?(\d{2}:\d{2}:\d{2})(?:\.\d+)?\]?\s+', 1) AS txt_date,
        regexp_extract(raw_line, '^\[?(?:(\d{4}-\d{2}-\d{2})[ T])?(\d{2}:\d{2}:\d{2})(?:\.\d+)?\]?\s+', 2) AS txt_time,
        regexp_extract(raw_line, '^\S+(?:\s+\S+)?\s+\[([A-Za-z]+)\]\s+\[([a-z0-9_-]+)\]\s+(.*)$', 1) AS txt_lvl,
        regexp_extract(raw_line, '^\S+(?:\s+\S+)?\s+\[([A-Za-z]+)\]\s+\[([a-z0-9_-]+)\]\s+(.*)$', 2) AS txt_svc,
        regexp_extract(raw_line, '^\S+(?:\s+\S+)?\s+\[([A-Za-z]+)\]\s+\[([a-z0-9_-]+)\]\s+(.*)$', 3) AS txt_rest,
        regexp_extract(raw_line, '\s+\[(?:(?:повтор|блок\s+\d+\s+стр\.)\s+·\s+)?(?:(\d{2}:\d{2}:\d{2})-(\d{2}:\d{2}:\d{2})\s+·\s+)?×(\d+)(?:\s+·\s+([\d.]+)\/([sm]))?\]$', 1) AS badge_t1,
        regexp_extract(raw_line, '\s+\[(?:(?:повтор|блок\s+\d+\s+стр\.)\s+·\s+)?(?:(\d{2}:\d{2}:\d{2})-(\d{2}:\d{2}:\d{2})\s+·\s+)?×(\d+)(?:\s+·\s+([\d.]+)\/([sm]))?\]$', 2) AS badge_t2,
        regexp_extract(raw_line, '\s+\[(?:(?:повтор|блок\s+\d+\s+стр\.)\s+·\s+)?(?:(\d{2}:\d{2}:\d{2})-(\d{2}:\d{2}:\d{2})\s+·\s+)?×(\d+)(?:\s+·\s+([\d.]+)\/([sm]))?\]$', 3) AS badge_n,
        regexp_extract(raw_line, '\s+\[(?:(?:повтор|блок\s+\d+\s+стр\.)\s+·\s+)?(?:(\d{2}:\d{2}:\d{2})-(\d{2}:\d{2}:\d{2})\s+·\s+)?×(\d+)(?:\s+·\s+([\d.]+)\/([sm]))?\]$', 4) AS badge_rate,
        regexp_extract(raw_line, '\s+\[(?:(?:повтор|блок\s+\d+\s+стр\.)\s+·\s+)?(?:(\d{2}:\d{2}:\d{2})-(\d{2}:\d{2}:\d{2})\s+·\s+)?×(\d+)(?:\s+·\s+([\d.]+)\/([sm]))?\]$', 5) AS badge_unit
    FROM src
),
typed AS (
    SELECT
        *,
        CASE
            WHEN is_json THEN NULLIF(TRIM(json_extract_string(j, '$.ts')), '')
            WHEN NULLIF(txt_time, '') IS NOT NULL THEN
                COALESCE(NULLIF(txt_date, ''), ?) || ' ' || txt_time
            ELSE NULL
        END AS raw_ts_str,
        (
            is_json
            AND regexp_matches(COALESCE(json_extract_string(j, '$.ts'), ''), '(?:Z|[+-]\d{2}:\d{2})$')
        ) AS has_tz_suffix,
        CASE
            WHEN NOT is_json AND NULLIF(txt_date, '') IS NULL AND NULLIF(txt_time, '') IS NOT NULL THEN TRUE
            ELSE FALSE
        END AS time_only_txt
    FROM parsed_parts
),
with_ts AS (
    SELECT
        *,
        CASE
            WHEN has_tz_suffix THEN CAST(TRY_CAST(raw_ts_str AS TIMESTAMPTZ) AS TIMESTAMP)
            ELSE TRY_CAST(REPLACE(raw_ts_str, 'T', ' ') AS TIMESTAMP)
        END AS parsed_ts,
        CASE
            WHEN has_tz_suffix THEN epoch(TRY_CAST(raw_ts_str AS TIMESTAMPTZ))
            WHEN TRY_CAST(REPLACE(raw_ts_str, 'T', ' ') AS TIMESTAMP) IS NOT NULL THEN
                epoch(TRY_CAST(REPLACE(raw_ts_str, 'T', ' ') AS TIMESTAMP)) - ?
            ELSE NULL
        END AS base_epoch
    FROM typed
)
SELECT
    parsed_ts AS ts,
    CASE
        WHEN base_epoch IS NULL THEN NULL
        WHEN time_only_txt AND base_epoch > (? + 3600.0) THEN base_epoch - 86400.0
        ELSE base_epoch
    END AS ts_epoch,
    UPPER(CASE
        WHEN is_json THEN COALESCE(NULLIF(json_extract_string(j, '$.level'), ''), 'INFO')
        WHEN NULLIF(txt_lvl, '') IS NOT NULL THEN
            CASE UPPER(txt_lvl)
                WHEN 'WARN' THEN 'WARNING'
                WHEN 'ERR' THEN 'ERROR'
                WHEN 'FATAL' THEN 'CRITICAL'
                ELSE UPPER(txt_lvl)
            END
        WHEN regexp_matches(raw_line, '(?i)\b(?:CRITICAL|FATAL)\b|\[(?:CRIT|CRITICAL|FATAL)\]') THEN 'CRITICAL'
        WHEN regexp_matches(raw_line, '(?i)\bERROR\b|\[(?:ERR|ERROR)\]|traceback') THEN 'ERROR'
        WHEN regexp_matches(raw_line, '(?i)\bWARN(?:ING)?\b|\[(?:WRN|WARN|WARNING)\]') THEN 'WARNING'
        ELSE 'INFO'
    END) AS level,
    LOWER(CASE
        WHEN is_json THEN COALESCE(NULLIF(json_extract_string(j, '$.service'), ''), file_service)
        ELSE COALESCE(NULLIF(txt_svc, ''), file_service)
    END) AS service,
    LOWER(file_service) AS file_service,
    CASE
        WHEN is_json THEN COALESCE(
            NULLIF(json_extract_string(j, '$.message'), ''),
            NULLIF(json_extract_string(j, '$.msg'), ''),
            raw_line
        )
        WHEN NULLIF(txt_rest, '') IS NOT NULL THEN
            regexp_replace(txt_rest, '\s+\[(?:(?:повтор|блок\s+\d+\s+стр\.)\s+·\s+)?(?:\d{2}:\d{2}:\d{2}-\d{2}:\d{2}:\d{2}\s+·\s+)?×\d+(?:\s+·\s+[\d.]+\/[sm])?\]$', '')
        ELSE regexp_replace(raw_line, '^\[?(?:(\d{4}-\d{2}-\d{2})[ T])?(\d{2}:\d{2}:\d{2})(?:\.\d+)?\]?\s+', '')
    END AS message,
    CASE
        WHEN is_json THEN NULLIF(COALESCE(
            json_extract_string(j, '$.correlation_id'),
            json_extract_string(j, '$.trace_id'),
            json_extract_string(j, '$.task_id'),
            json_extract_string(j, '$.request_id')
        ), '')
        ELSE NULLIF(regexp_extract(raw_line, '(?:^|\s)correlation_id="?([A-Za-z0-9_.:-]+)"?', 1), '')
    END AS correlation_id,
    COALESCE(
        CASE WHEN is_json THEN TRY_CAST(json_extract_string(j, '$.repeat_count') AS INTEGER) ELSE TRY_CAST(NULLIF(badge_n, '') AS INTEGER) END,
        1
    ) AS repeat_count,
    CASE
        WHEN is_json THEN NULLIF(json_extract_string(j, '$.repeat_first_ts'), '')
        ELSE NULLIF(badge_t1, '')
    END AS repeat_first_ts,
    CASE
        WHEN is_json THEN NULLIF(json_extract_string(j, '$.repeat_last_ts'), '')
        ELSE NULLIF(badge_t2, '')
    END AS repeat_last_ts,
    CASE
        WHEN is_json THEN TRY_CAST(json_extract_string(j, '$.repeat_rate_s') AS DOUBLE)
        WHEN NULLIF(badge_rate, '') IS NOT NULL THEN
            CASE WHEN badge_unit = 'm' THEN TRY_CAST(badge_rate AS DOUBLE) / 60.0 ELSE TRY_CAST(badge_rate AS DOUBLE) END
        ELSE NULL
    END AS repeat_rate_s,
    CASE WHEN is_json THEN j ELSE '{}' END AS fields_json,
    raw_line
FROM with_ts
"""


def open_logs_db(
    logs_dir: Path = LOGS_DIR,
    *,
    services: Iterable[str] | str | None = None,
    max_bytes_per_file: int | None = None,
    now_ts: float | None = None,
    lock_external_access: bool = True,
) -> duckdb.DuckDBPyConnection:
    """Открыть in-memory DuckDB с таблицей `logs` по выбранным файлам `logs/*.log`."""
    ts_now = time.time() if now_ts is None else float(now_ts)
    tz_offset_s = _local_tz_offset_s(ts_now)
    local_date_str = datetime.fromtimestamp(ts_now).strftime("%Y-%m-%d")
    targets = _resolve_target_services(logs_dir, services)

    rows: list[tuple[str, str]] = []
    for svc in targets:
        p = logs_dir / f"{svc}.log"
        for ln in _read_file_lines(p, max_bytes=max_bytes_per_file):
            rows.append((svc, ln))

    con = duckdb.connect(":memory:")
    if not rows:
        con.execute(_CREATE_EMPTY_LOGS_SQL)
    else:
        con.execute("CREATE TEMP TABLE raw_lines (file_service VARCHAR, raw_line VARCHAR)")
        con.executemany("INSERT INTO raw_lines VALUES (?, ?)", rows)
        con.execute(_MATERIALIZE_LOGS_SQL, [local_date_str, tz_offset_s, ts_now])
        con.execute("DROP TABLE raw_lines")

    if lock_external_access:
        con.execute("SET enable_external_access = false")
    return con


def evaluate_rule_hits_duckdb(
    con: duckdb.DuckDBPyConnection,
    *,
    services: Iterable[str],
    query: str = "",
    cutoff_epoch: float,
    now_ts: float,
) -> tuple[int, list[str], str]:
    """Посчитать взвешенные попадания правила алерта (KQL) в DuckDB с учётом интервала повтора."""
    svc_list = [normalize_service(s) for s in services if s != "*"]
    all_services = "*" in services or not svc_list

    tz_offset_s = _local_tz_offset_s(now_ts)
    local_date_str = datetime.fromtimestamp(now_ts).strftime("%Y-%m-%d")

    where_clauses: list[str] = ["(ts_epoch IS NULL OR ts_epoch >= ?)"]
    params: list[Any] = [cutoff_epoch]

    if not all_services:
        placeholders = ", ".join("?" for _ in svc_list)
        where_clauses.append(f"(file_service IN ({placeholders}) OR service IN ({placeholders}))")
        params.extend(svc_list)
        params.extend(svc_list)

    if query and query.strip():
        kql_sql, kql_params = compile_kql(query)
        where_clauses.append(f"({kql_sql})")
        params.extend(kql_params)

    where_sql = " AND ".join(where_clauses)
    sql = f"""
    WITH matched AS (
        SELECT
            service,
            raw_line,
            ts_epoch,
            GREATEST(1, COALESCE(repeat_count, 1)) AS base_count,
            COALESCE(strftime(ts, '%Y-%m-%d'), ?) AS anchor_date,
            repeat_first_ts,
            repeat_last_ts
        FROM logs
        WHERE {where_sql}
    ),
    anchored AS (
        SELECT
            *,
            CASE
                WHEN repeat_first_ts IS NOT NULL AND repeat_last_ts IS NOT NULL THEN
                    COALESCE(
                        epoch(TRY_CAST(REPLACE(repeat_first_ts, 'T', ' ') AS TIMESTAMP)) - ?,
                        epoch(TRY_CAST(anchor_date || ' ' || repeat_first_ts AS TIMESTAMP)) - ?
                    )
                ELSE NULL
            END AS raw_first_e,
            CASE
                WHEN repeat_first_ts IS NOT NULL AND repeat_last_ts IS NOT NULL THEN
                    COALESCE(
                        epoch(TRY_CAST(REPLACE(repeat_last_ts, 'T', ' ') AS TIMESTAMP)) - ?,
                        epoch(TRY_CAST(anchor_date || ' ' || repeat_last_ts AS TIMESTAMP)) - ?
                    )
                ELSE NULL
            END AS raw_last_e
        FROM matched
    ),
    adjusted AS (
        SELECT
            service,
            raw_line,
            base_count,
            CASE
                WHEN raw_first_e IS NULL OR raw_last_e IS NULL THEN NULL
                WHEN raw_last_e > (? + 3600.0) THEN
                    (CASE WHEN raw_first_e > raw_last_e THEN raw_first_e - 86400.0 ELSE raw_first_e END) - 86400.0
                WHEN raw_first_e > raw_last_e THEN raw_first_e - 86400.0
                ELSE raw_first_e
            END AS first_e,
            CASE
                WHEN raw_first_e IS NULL OR raw_last_e IS NULL THEN NULL
                WHEN raw_last_e > (? + 3600.0) THEN raw_last_e - 86400.0
                ELSE raw_last_e
            END AS last_e
        FROM anchored
    ),
    weighted AS (
        SELECT
            service,
            raw_line,
            CASE
                WHEN first_e IS NOT NULL AND last_e IS NOT NULL AND base_count > 1 THEN
                    CASE
                        WHEN last_e < ? THEN 0
                        WHEN first_e >= ? OR last_e <= first_e THEN base_count
                        ELSE GREATEST(1, CAST(ROUND(base_count * (last_e - ?) / (last_e - first_e)) AS BIGINT))
                    END
                ELSE base_count
            END AS weight
        FROM adjusted
    )
    SELECT
        service,
        CAST(SUM(weight) AS BIGINT) AS hits,
        LAST(raw_line) AS sample_line
    FROM weighted
    WHERE weight > 0
    GROUP BY service
    ORDER BY service ASC
    """
    exec_params = [
        local_date_str,
        *params,
        tz_offset_s,
        tz_offset_s,
        tz_offset_s,
        tz_offset_s,
        now_ts,
        now_ts,
        cutoff_epoch,
        cutoff_epoch,
        cutoff_epoch,
    ]
    rows = con.execute(sql, exec_params).fetchall()
    total_matches = 0
    matched_services: list[str] = []
    sample = ""
    for svc, hits, sample_line in rows:
        cnt = int(hits or 0)
        if cnt <= 0:
            continue
        total_matches += cnt
        matched_services.append(f"{svc}:{cnt}")
        if sample_line:
            sample = str(sample_line)
    return total_matches, matched_services, sample


def _strip_sql_comments(sql: str) -> str:
    no_block = re.sub(r"/\*.*?\*/", " ", sql, flags=re.DOTALL)
    no_line = re.sub(r"--[^\r\n]*", " ", no_block)
    return no_line.strip()


def _validate_readonly_sql(sql: str) -> str:
    cleaned = _strip_sql_comments(sql)
    if not cleaned:
        raise ValueError("пустой SQL-запрос")
    if cleaned.endswith(";"):
        cleaned = cleaned[:-1].strip()
    # Запрещаем множественные стейтменты (точка с запятой вне строковых литералов)
    without_literals = re.sub(r"'(?:''|[^'])*'", "''", cleaned)
    if ";" in without_literals:
        raise ValueError("допускается только один read-only SELECT/WITH запрос без ';'")
    head = without_literals.lstrip().split(None, 1)[0].upper()
    if head not in ("SELECT", "WITH"):
        raise ValueError("разрешены только read-only SELECT/WITH SQL-запросы к таблице logs")
    m_forb = _SQL_FORBIDDEN_RE.search(without_literals)
    if m_forb:
        raise ValueError(f"оператор/функция {m_forb.group(0)!r} запрещена в read-only запросах к логам")
    return cleaned


def query_logs(
    logs_dir: Path = LOGS_DIR,
    *,
    services: Iterable[str] | str | None = None,
    levels: Iterable[str] | str | None = None,
    since: str | float | int | None = None,
    until: str | float | int | None = None,
    q: str | None = None,
    contains: str | None = None,
    regex: str | None = None,
    correlation_id: str | None = None,
    group_by: str | None = None,
    sql: str | None = None,
    limit: int = DEFAULT_QUERY_LIMIT,
    offset: int = 0,
    desc: bool | None = None,
    now_ts: float | None = None,
    max_bytes_per_file: int | None = None,
) -> dict[str, Any]:
    """Поиск, фильтрация по диапазону времени и SQL/JOIN-аналитика по логам через DuckDB."""
    ts_now = time.time() if now_ts is None else float(now_ts)
    clamped_limit = max(1, min(int(limit), MAX_QUERY_LIMIT))
    clamped_offset = max(0, int(offset))

    con = open_logs_db(
        logs_dir,
        services=services,
        max_bytes_per_file=max_bytes_per_file,
        now_ts=ts_now,
        lock_external_access=True,
    )
    try:
        if sql is not None and str(sql).strip():
            safe_sql = _validate_readonly_sql(str(sql))
            cur = con.execute(safe_sql)
            cols = [d[0] for d in (cur.description or ())]
            raw_rows = cur.fetchmany(clamped_limit)
            rows_out = [
                {col: _scrub_row_value(val) for col, val in zip(cols, row)}
                for row in raw_rows
            ]
            return {
                "ok": True,
                "mode": "sql",
                "columns": cols,
                "count": len(rows_out),
                "rows": rows_out,
            }

        where: list[str] = []
        params: list[Any] = []

        if levels is not None:
            lvl_raw = [levels] if isinstance(levels, str) else list(levels)
            lvl_list = [normalize_level(x) for x in lvl_raw if str(x or "").strip()]
            if lvl_list:
                placeholders = ", ".join("?" for _ in lvl_list)
                where.append(f"level IN ({placeholders})")
                params.extend(lvl_list)

        since_epoch = parse_time_bound(since, now_ts=ts_now)
        until_epoch = parse_time_bound(until, now_ts=ts_now)
        if since_epoch is not None:
            where.append("ts_epoch >= ?")
            params.append(since_epoch)
        if until_epoch is not None:
            where.append("ts_epoch <= ?")
            params.append(until_epoch)

        if q is not None and str(q).strip():
            kql_sql, kql_params = compile_kql(str(q))
            where.append(f"({kql_sql})")
            params.extend(kql_params)

        if contains is not None and str(contains).strip():
            where.append("CONTAINS(LOWER(raw_line), LOWER(?))")
            params.append(str(contains).strip())

        if regex is not None and str(regex).strip():
            pat = str(regex).strip()
            validate_re2_pattern(pat)
            where.append("regexp_matches(raw_line, ?)")
            params.append(pat)

        if correlation_id is not None and str(correlation_id).strip():
            where.append("correlation_id = ?")
            params.append(str(correlation_id).strip())

        where_sql = ("WHERE " + " AND ".join(where)) if where else ""

        if group_by is not None and str(group_by).strip():
            gb_key = str(group_by).strip().lower()
            if gb_key not in _ALLOWED_GROUP_BY:
                allowed_keys = ", ".join(sorted(_ALLOWED_GROUP_BY))
                raise ValueError(f"недопустимый group_by={group_by!r}; доступно: {allowed_keys}")
            gb_expr = _ALLOWED_GROUP_BY[gb_key]
            agg_sql = f"""
                SELECT
                    {gb_expr} AS {gb_key},
                    CAST(SUM(repeat_count) AS BIGINT) AS total_events,
                    COUNT(*) AS rows,
                    MAX(strftime(ts, '%Y-%m-%d %H:%M:%S')) AS last_ts
                FROM logs
                {where_sql}
                GROUP BY {gb_expr}
                ORDER BY total_events DESC, rows DESC
                LIMIT ? OFFSET ?
            """
            cur = con.execute(agg_sql, [*params, clamped_limit, clamped_offset])
            cols = [d[0] for d in (cur.description or ())]
            raw_rows = cur.fetchall()
            rows_out = [
                {col: _scrub_row_value(val) for col, val in zip(cols, row)}
                for row in raw_rows
            ]
            return {
                "ok": True,
                "mode": "group",
                "group_by": gb_key,
                "count": len(rows_out),
                "rows": rows_out,
            }

        if desc is None:
            order_dir = "ASC" if (correlation_id and str(correlation_id).strip()) else "DESC"
        else:
            order_dir = "DESC" if desc else "ASC"
        select_sql = f"""
            SELECT
                strftime(ts, '%Y-%m-%d %H:%M:%S') AS ts,
                ts_epoch,
                level,
                service,
                message,
                correlation_id,
                repeat_count,
                repeat_first_ts,
                repeat_last_ts,
                repeat_rate_s,
                fields_json
            FROM logs
            {where_sql}
            ORDER BY ts_epoch {order_dir} NULLS LAST
            LIMIT ? OFFSET ?
        """
        cur = con.execute(select_sql, [*params, clamped_limit, clamped_offset])
        cols = [d[0] for d in (cur.description or ())]
        raw_rows = cur.fetchall()
        rows_out = [
            {col: _scrub_row_value(val) for col, val in zip(cols, row)}
            for row in raw_rows
        ]
        total_events_row = con.execute(
            f"SELECT COUNT(*), COALESCE(CAST(SUM(repeat_count) AS BIGINT), 0) FROM logs {where_sql}",
            params,
        ).fetchone()
        return {
            "ok": True,
            "mode": "rows",
            "matched_rows": int(total_events_row[0]) if total_events_row else 0,
            "total_events": int(total_events_row[1]) if total_events_row else 0,
            "count": len(rows_out),
            "rows": rows_out,
        }
    finally:
        con.close()


def _format_query_compact(res: Mapping[str, Any]) -> str:
    mode = str(res.get("mode") or "rows")
    rows = res.get("rows") or []
    if not rows:
        return "0 rows"
    if mode in ("sql", "group"):
        cols = list(res.get("columns") or (rows[0].keys() if isinstance(rows[0], Mapping) else ()))
        lines = [" | ".join(str(c) for c in cols)] if cols else []
        for row in rows:
            if isinstance(row, Mapping):
                lines.append(" | ".join("" if row.get(c) is None else str(row.get(c)) for c in cols))
            else:
                lines.append(" | ".join("" if v is None else str(v) for v in row))
        return "\n".join(lines)
    lines: list[str] = []
    for row in rows:
        ts = str(row.get("ts") or "")
        lvl = str(row.get("level") or "")
        svc = str(row.get("service") or "")
        msg = str(row.get("message") or "")
        rc = int(row.get("repeat_count") or 1)
        suffix = f" (×{rc})" if rc > 1 else ""
        lines.append(f"{ts} [{lvl}] [{svc}] {msg}{suffix}")
    return "\n".join(lines)


def _build_cli_parser() -> cli_base.SamArgumentParser:
    parser = cli_base.make_parser(
        "python -m common.log_query",
        "Поиск и read-only SQL/KQL-запросы по логам SAM в DuckDB (CLI-first).",
    )
    parser.add_argument("--logs-dir", default=str(LOGS_DIR), help="Каталог логов (по умолчанию data/logs)")
    parser.add_argument("--service", action="append", default=None, help="Фильтр сервиса (повторяемый флаг)")
    parser.add_argument("--level", action="append", default=None, help="Уровень лога: INFO/WARNING/ERROR/CRITICAL")
    parser.add_argument("--since", default=None, help="Нижняя граница: '15m', '2h', '06:30:00', ISO")
    parser.add_argument("--until", default=None, help="Верхняя граница: 'now', '5m', '06:45:00', ISO")
    parser.add_argument("-q", "--q", default=None, help="KQL-фильтр (level:ERROR AND status>=500)")
    parser.add_argument("--contains", default=None, help="Подстрока в message/fields без учёта регистра")
    parser.add_argument("--regex", default=None, help="RE2-регулярка по message/fields")
    parser.add_argument("--correlation-id", default=None, help="Сквозной correlation_id")
    parser.add_argument("--group-by", default=None, help="service | level | correlation_id | minute | message")
    parser.add_argument("--sql", default=None, help="Read-only SELECT/WITH SQL к таблице logs (или '-' из stdin)")
    parser.add_argument("--limit", type=int, default=DEFAULT_QUERY_LIMIT, help="Лимит строк (по умолчанию 100)")
    parser.add_argument("--offset", type=int, default=0, help="Смещение строк (по умолчанию 0)")
    parser.add_argument("--asc", action="store_true", help="Сортировка по возрастанию времени (по умолчанию DESC)")
    return parser


def main(
    argv: list[str] | None = None,
    *,
    stdout: Any = None,
    stderr: Any = None,
    stdin: Any = None,
) -> int:
    """Точка входа CLI-first для запросов по логам SAM (`--json` / `--compact` / `--node`)."""
    parser = _build_cli_parser()

    def _handle(args: Any, ctx: cli_base.CliContext) -> int:
        sql_arg = cli_base.read_text_arg(args.sql, stdin=stdin) if args.sql is not None else None
        try:
            res = query_logs(
                Path(args.logs_dir),
                services=args.service,
                levels=args.level,
                since=args.since,
                until=args.until,
                q=args.q,
                contains=args.contains,
                regex=args.regex,
                correlation_id=args.correlation_id,
                group_by=args.group_by,
                sql=sql_arg,
                limit=args.limit,
                offset=args.offset,
                desc=(False if args.asc else None),
            )
        except (ValueError, TypeError, OSError) as exc:
            raise cli_base.CliError(str(exc), code=cli_base.EXIT_USAGE) from exc
        cli_base.emit_output(ctx, compact=_format_query_compact(res), data=res, stdout=stdout)
        return cli_base.EXIT_OK

    return cli_base.run_cli(parser, argv, _handle, stderr=stderr)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
