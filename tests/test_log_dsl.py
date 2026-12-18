"""Тесты компилятора KQL (`common/log_dsl.py`) с проверкой SQL и выполнением на DuckDB."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from common import log_dsl, log_query


def _sample_logs_dir(tmp_path: Path) -> Path:
    rows = [
        {
            "ts": "2026-12-18 06:40:00",
            "level": "INFO",
            "service": "gateway",
            "message": "request ok id=1",
            "correlation_id": "req-1",
            "status": 200,
            "url": "https://example.com/api",
        },
        {
            "ts": "2026-12-18 06:40:05",
            "level": "ERROR",
            "service": "gateway",
            "message": "upstream timeout after 5s",
            "correlation_id": "req-2",
            "status": 502,
            "repeat_count": 6,
            "repeat_rate_s": 2.5,
        },
        {
            "ts": "2026-12-18 06:40:10",
            "level": "WARNING",
            "service": "mcp",
            "message": "Ошибка соединения: literal foo*bar and range 1..2 and NOT ready",
            "status": 429,
            "repeat_count": 1,
            "repeat_rate_s": 0.5,
        },
        {
            "ts": "2026-12-18 06:40:15",
            "level": "CRITICAL",
            "service": "mygateway",
            "message": "foobar without star",
            "correlation_id": "",
            "status": 599,
            "repeat_count": 10,
            "repeat_rate_s": 3.0,
        },
    ]
    (tmp_path / "gateway.log").write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in rows[:2]) + "\n",
        encoding="utf-8",
    )
    (tmp_path / "mcp.log").write_text(
        json.dumps(rows[2], ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    (tmp_path / "mygateway.log").write_text(
        json.dumps(rows[3], ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return tmp_path


def _matched_services(tmp_path: Path, query: str) -> list[str]:
    con = log_query.open_logs_db(tmp_path)
    try:
        where_sql, params = log_dsl.compile_kql(query)
        rows = con.execute(
            f"SELECT service FROM logs WHERE ({where_sql}) ORDER BY ts_epoch ASC, service ASC",
            params,
        ).fetchall()
        return [r[0] for r in rows]
    finally:
        con.close()


@pytest.mark.parametrize(
    "query, expected_services",
    [
        ("", ["gateway", "gateway", "mcp", "mygateway"]),
        ("   ", ["gateway", "gateway", "mcp", "mygateway"]),
        ("ошибка", ["mcp"]),
        ('"upstream timeout"', ["gateway"]),
        ("level:ERROR AND service:gateway", ["gateway"]),
        ("level:ERROR service:gateway", ["gateway"]),
        # Приоритет NOT > AND > OR: A OR B AND C == A OR (B AND C)
        ("service:mcp OR service:gateway AND level:ERROR", ["gateway", "mcp"]),
        ("-service:gateway -service:mygateway", ["mcp"]),
        ("NOT (service:gateway OR service:mcp)", ["mygateway"]),
        # 1) Проверка наличия field:* vs NULL / ''
        ("correlation_id:*", ["gateway", "gateway"]),
        ("NOT correlation_id:*", ["mcp", "mygateway"]),
        # 2) Wildcards: substring на message/raw и якорь на точных полях + '?'
        ("message:timeout*", ["gateway"]),
        ("timeout*", ["gateway"]),
        ("service:gate*", ["gateway", "gateway"]),
        ("status:5??", ["gateway", "mygateway"]),
        # 3) Кавычки отключают wildcard и диапазон
        ('message:"foo*"', ["mcp"]),
        ('message:"1..2"', ["mcp"]),
        # 4) Экранированные/закавыченные ключевые слова
        ('message:"NOT"', ["mcp"]),
        (r"message:\NOT", ["mcp"]),
        # 5) Backslash-экранирование вне кавычек
        (r"url:https\://example.com/api", ["gateway"]),
        (r"url:https\://example.com*", ["gateway"]),
        (r"message:foo\*bar", ["mcp"]),
        # 6) Группы с операторами сравнения внутри field:(...)
        ("level:(ERROR OR CRITICAL)", ["gateway", "mygateway"]),
        ("status:(>=500 AND <550)", ["gateway"]),
        ("status:(>=500 OR 429)", ["gateway", "mcp", "mygateway"]),
        ("status:(>=500 <600)", ["gateway", "mygateway"]),
        # 7) Алиасы уровней
        ("level:WARN", ["mcp"]),
        ("level:ERR", ["gateway"]),
        ("level:FATAL", ["mygateway"]),
        # 8) Числа и диапазоны + RE2 + операторы в стиле AIP-160 (=, !=, =~, !~)
        ("status:500..599", ["gateway", "mygateway"]),
        ("repeat_count>=6 AND rate>2.0", ["gateway", "mygateway"]),
        (r'raw:~"upstream\s+timeout"', ["gateway"]),
        ("service=mcp", ["mcp"]),
        ("service!=gateway AND service!=mygateway", ["mcp"]),
        (r'message=~"Ошибка\s+соединения"', ["mcp"]),
        (r'service=gateway AND raw!~"request ok"', ["gateway"]),
    ],
)
def test_kql_compile_and_execute_duckdb(tmp_path: Path, query: str, expected_services: list[str]) -> None:
    logs_dir = _sample_logs_dir(tmp_path)
    assert _matched_services(logs_dir, query) == expected_services


def test_kql_sql_injection_is_safely_bound_and_never_executed(tmp_path: Path) -> None:
    logs_dir = _sample_logs_dir(tmp_path)
    assert _matched_services(logs_dir, 'message:"\' OR 1=1 --"') == []
    assert _matched_services(logs_dir, 'message:"x\'; DROP TABLE logs; --"') == []
    assert len(_matched_services(logs_dir, "")) == 4


@pytest.mark.parametrize(
    "bad_query",
    [
        "level: AND service:gateway",
        "message: NOT",
        "(level:ERROR",
        "level:ERROR)",
        "()",
        "level:()",
        'message:"unclosed',
        "message:x';DROP_TABLE",
        "1bad:foo",
        "a;DROP:foo",
        "status:600..500",
        "status>=abc",
        "repeat_count:abc",
        r'raw:~"foo(?=bar)"',
        r"raw:~[unclosed",
        "level:ERROR AND",
        "OR level:ERROR",
        "(" * 40 + "error" + ")" * 40,
        "a " * 2500,
    ],
)
def test_kql_rejects_invalid_or_unsafe_queries(bad_query: str) -> None:
    with pytest.raises(ValueError):
        log_dsl.validate_kql(bad_query)
