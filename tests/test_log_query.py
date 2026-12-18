"""Тесты DuckDB-движка запросов по логам (`common/log_query.py`) и тулбокса Cortex."""
from __future__ import annotations

import asyncio
import json
from datetime import datetime
from pathlib import Path

import pytest

from common import log_query
from cortex.core.log_tools import LogQueryToolbox


@pytest.mark.parametrize(
    "pattern, should_pass",
    [
        (r"(?i)\bERROR\b", True),
        (r'"?status"?\s*[:=]\s*5\d\d\b', True),
        (r"foo(?=bar)", False),
        (r"(?<=foo)bar", False),
        (r"(a)\1", False),
        (r"[unclosed", False),
    ],
)
def test_validate_re2_pattern(pattern: str, should_pass: bool) -> None:
    if should_pass:
        log_query.validate_re2_pattern(pattern)
    else:
        with pytest.raises(ValueError):
            log_query.validate_re2_pattern(pattern)


def test_parse_time_bound_formats() -> None:
    now_ts = datetime(2026, 12, 18, 6, 50, 0).timestamp()
    assert log_query.parse_time_bound("now", now_ts=now_ts) == now_ts
    assert log_query.parse_time_bound("15m", now_ts=now_ts) == pytest.approx(now_ts - 900.0)
    assert log_query.parse_time_bound("-2h", now_ts=now_ts) == pytest.approx(now_ts - 7200.0)
    assert log_query.parse_time_bound("06:35:00", now_ts=now_ts) == pytest.approx(now_ts - 900.0)
    assert log_query.parse_time_bound("2026-12-18 06:35:00", now_ts=now_ts) == pytest.approx(now_ts - 900.0)
    with pytest.raises(ValueError):
        log_query.parse_time_bound("not-a-time", now_ts=now_ts)


def test_query_logs_ranges_filters_and_cross_service_join(tmp_path: Path) -> None:
    now_ts = datetime(2026, 12, 18, 6, 50, 0).timestamp()

    gw_rows = [
        {
            "ts": "2026-12-18 06:30:00",
            "level": "INFO",
            "service": "gateway",
            "message": "request start",
            "correlation_id": "req-99",
            "path": "/chat",
        },
        {
            "ts": "2026-12-18 06:42:00",
            "level": "ERROR",
            "service": "gateway",
            "message": "upstream 502 token=sk-secret-value-1234567890",
            "correlation_id": "req-99",
            "status": 502,
            "repeat_count": 4,
            "repeat_first_ts": "06:41:50",
            "repeat_last_ts": "06:42:00",
            "repeat_rate_s": 0.4,
        },
        {
            "ts": "2026-12-18 06:48:00",
            "level": "WARNING",
            "service": "gateway",
            "message": "slow reply",
            "correlation_id": "req-100",
        },
    ]
    sup_rows = [
        '2026-12-18 06:42:01 [WARNING] [supervisor] ping mcp correlation_id=req-99 [повтор · 06:41:55-06:42:01 · ×3]',
        '2026-12-18 06:49:00 [INFO] [supervisor] tick ok',
    ]

    (tmp_path / "gateway.log").write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in gw_rows) + "\n",
        encoding="utf-8",
    )
    (tmp_path / "supervisor.log").write_text("\n".join(sup_rows) + "\n", encoding="utf-8")

    # Произвольный диапазон времени + фильтрация уровня
    ranged = log_query.query_logs(
        tmp_path,
        since="2026-12-18 06:40:00",
        until="2026-12-18 06:45:00",
        levels=["ERROR", "WARNING"],
        now_ts=now_ts,
    )
    assert ranged["ok"] is True
    assert ranged["matched_rows"] == 2
    assert ranged["total_events"] == 7  # 4 из gateway + 3 из supervisor

    # Проверка маскировки секрета
    joined_text = json.dumps(ranged, ensure_ascii=False)
    assert "sk-secret-value-1234567890" not in joined_text
    assert "[секрет]" in joined_text

    # Сквозная трасса по correlation_id (в хронологическом порядке ASC)
    trace = log_query.query_logs(tmp_path, correlation_id="req-99", now_ts=now_ts)
    assert trace["count"] == 3
    assert [row["service"] for row in trace["rows"]] == ["gateway", "gateway", "supervisor"]

    # Кросс-сервисный JOIN по correlation_id прямо в DuckDB SQL
    sql_res = log_query.query_logs(
        tmp_path,
        sql="""
            SELECT g.correlation_id, g.service AS gw_svc, s.service AS sup_svc,
                   g.repeat_count AS gw_cnt, s.repeat_count AS sup_cnt
            FROM logs g
            JOIN logs s ON g.correlation_id = s.correlation_id
            WHERE g.service = 'gateway' AND s.service = 'supervisor'
        """,
        now_ts=now_ts,
    )
    assert sql_res["ok"] is True
    assert sql_res["count"] == 2
    assert sql_res["rows"][0]["correlation_id"] == "req-99"
    assert sql_res["rows"][0]["sup_cnt"] == 3

    # Группировка по сервису
    grp = log_query.query_logs(tmp_path, group_by="service", now_ts=now_ts)
    by_svc = {r["service"]: r["total_events"] for r in grp["rows"]}
    assert by_svc["gateway"] == 6
    assert by_svc["supervisor"] == 4

    # Поиск через KQL `q`
    kql_res = log_query.query_logs(
        tmp_path,
        q="level:ERROR AND status:500..599 AND correlation_id:*",
        now_ts=now_ts,
    )
    assert kql_res["ok"] is True
    assert kql_res["matched_rows"] == 1
    assert kql_res["total_events"] == 4
    assert kql_res["rows"][0]["correlation_id"] == "req-99"


@pytest.mark.parametrize(
    "bad_sql",
    [
        "DROP TABLE logs",
        "DELETE FROM logs",
        "COPY logs TO 'out.csv'",
        "SELECT 1; DROP TABLE logs",
        "SELECT * FROM read_csv('data/sam.db')",
        "PRAGMA version",
    ],
)
def test_query_logs_blocks_mutating_or_external_sql(tmp_path: Path, bad_sql: str) -> None:
    (tmp_path / "gateway.log").write_text(
        json.dumps({"ts": "2026-12-18 06:50:00", "level": "INFO", "service": "gateway", "message": "ok"}) + "\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError):
        log_query.query_logs(tmp_path, sql=bad_sql)


def test_cortex_log_query_toolbox_contract(tmp_path: Path) -> None:
    (tmp_path / "mcp.log").write_text(
        json.dumps({"ts": "2026-12-18 06:50:00", "level": "ERROR", "service": "mcp", "message": "tool down"}) + "\n",
        encoding="utf-8",
    )
    tb = LogQueryToolbox(tmp_path)
    assert tb.names == ["query_logs"]
    assert tb.destructive() == set()
    assert len(tb.schemas(tb.names)) == 1
    assert "query_logs" in tb.descriptions()
    assert "query_logs" in tb.registry()
    assert tb.only([]).names == []

    raw = asyncio.run(tb.call("query_logs", {"services": ["mcp"], "levels": ["ERROR"]}))
    data = json.loads(raw)
    assert data["ok"] is True
    assert data["count"] == 1
    assert data["rows"][0]["message"] == "tool down"

    raw_q = asyncio.run(tb.call("query_logs", {"q": "level:ERROR AND tool"}))
    data_q = json.loads(raw_q)
    assert data_q["ok"] is True
    assert data_q["count"] == 1
    assert data_q["rows"][0]["service"] == "mcp"


def test_cortex_agent_mounts_log_query_toolbox_only_with_repo_root(tmp_path: Path) -> None:
    from cortex.acp.agent import CortexAgent
    from cortex.acp.config import CortexConfig
    from tests.fakes_agents import FakeLLMClient, FakeMcp

    async def _noop_connect(*_a, **_kw):
        return FakeMcp({})

    async def _pick_llm(*_a, **_kw):
        return None

    agent_with_repo = CortexAgent(CortexConfig(), _pick_llm, connect_tools=_noop_connect, llm=FakeLLMClient([]), repo_root=tmp_path)
    agent_no_repo = CortexAgent(CortexConfig(), _pick_llm, connect_tools=_noop_connect, llm=FakeLLMClient([]), repo_root=None)
    assert agent_with_repo._log_tools is not None
    assert agent_with_repo._log_tools.names == ["query_logs"]
    assert agent_no_repo._log_tools is None


def test_gateway_exposes_query_logs_to_main_worker_and_capabilities(tmp_path: Path) -> None:
    import gateway.agent as gw_agent
    from gateway.tools.log_query import log_query_impl

    assert "query_logs" in gw_agent.MAIN_TOOL_NAMES
    assert "query_logs" in gw_agent.WORKER_TOOL_NAMES
    assert "query_logs" in gw_agent.TOOL_IMPL
    assert "query_logs" in gw_agent.TOOL_REGISTRY

    schema_names = {entry["function"]["name"] for entry in gw_agent._build_tools_schema(gw_agent.MAIN_TOOL_NAMES)}
    assert "query_logs" in schema_names

    caps_text = gw_agent._impl_list_capabilities({})
    assert "query_logs" in caps_text

    groups_text = gw_agent.capabilities_brief()
    assert "query_logs" in groups_text and "log_alert" in groups_text
    for line in groups_text.splitlines():
        if "прочее" in line:
            assert "query_logs" not in line and "log_alert" not in line

    (tmp_path / "gateway.log").write_text(
        json.dumps({"ts": "2026-12-18 07:00:00", "level": "INFO", "service": "gateway", "message": "boot"}) + "\n",
        encoding="utf-8",
    )
    res = json.loads(log_query_impl({"sql": "SELECT COUNT(*) AS n FROM logs"}, logs_dir=tmp_path))
    assert res["ok"] is True
    assert res["rows"][0]["n"] == 1


def test_log_query_cli_compact_json_and_error(tmp_path: Path) -> None:
    import io
    from common import cli_base

    (tmp_path / "gateway.log").write_text(
        "\n".join([
            json.dumps({"ts": "2026-12-18 07:00:00", "level": "INFO", "service": "gateway", "message": "boot"}),
            json.dumps({"ts": "2026-12-18 07:01:00", "level": "ERROR", "service": "gateway", "message": "boom", "repeat_count": 3}),
        ]) + "\n",
        encoding="utf-8",
    )

    out_json, err_json = io.StringIO(), io.StringIO()
    code_json = log_query.main(
        ["--logs-dir", str(tmp_path), "--q", "level:ERROR", "--json", "--node", "workpc"],
        stdout=out_json,
        stderr=err_json,
    )
    assert code_json == cli_base.EXIT_OK
    payload = json.loads(out_json.getvalue())
    assert payload["ok"] is True and payload["node"] == "workpc" and payload["count"] == 1
    assert payload["rows"][0]["repeat_count"] == 3

    out_cmp, err_cmp = io.StringIO(), io.StringIO()
    code_cmp = log_query.main(
        ["--logs-dir", str(tmp_path), "--q", "level:ERROR", "--compact"],
        stdout=out_cmp,
        stderr=err_cmp,
    )
    assert code_cmp == cli_base.EXIT_OK
    assert "[ERROR] [gateway] boom (×3)" in out_cmp.getvalue()

    out_sql, err_sql = io.StringIO(), io.StringIO()
    code_sql = log_query.main(
        ["--logs-dir", str(tmp_path), "--sql", "SELECT level, COUNT(*) AS n FROM logs GROUP BY level ORDER BY level"],
        stdout=out_sql,
        stderr=err_sql,
    )
    assert code_sql == cli_base.EXIT_OK
    assert "ERROR | 1" in out_sql.getvalue()

    out_bad, err_bad = io.StringIO(), io.StringIO()
    code_bad = log_query.main(
        ["--logs-dir", str(tmp_path), "--sql", "DROP TABLE logs", "--json"],
        stdout=out_bad,
        stderr=err_bad,
    )
    assert code_bad == cli_base.EXIT_USAGE
    assert json.loads(err_bad.getvalue())["ok"] is False
