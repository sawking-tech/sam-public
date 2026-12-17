"""Unit-тесты аналитики токенов (gateway/token_analytics.py) и дедупа/ротации логов (common/log_tail.py, #73)."""
from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

import pytest

from common import log_tail
from gateway import token_analytics as ta

NOW = datetime(2026, 12, 17, 6, 0, 0, tzinfo=timezone.utc)


def _doc(minutes_ago: int, *, model: str = "glm-5.3", role: str = "main",
         inp: int = 10000, cached: int = 8000, out: int = 100, lat: int = 1000) -> dict:
    return {
        "timestamp": NOW - timedelta(minutes=minutes_ago),
        "session_id": "voice",
        "role": role,
        "source": "zai",
        "model": model,
        "input_tokens": inp,
        "cached_input_tokens": cached,
        "output_tokens": out,
        "latency_ms": lat,
    }


@pytest.mark.parametrize("values,q,expected", [
    ([], 50, 0),
    ([100], 95, 100),
    ([100, 200, 300, 400, 500], 50, 300),
    ([100, 200, 300, 400, 500], 95, 480),
])
def test_percentile_boundaries(values, q, expected):
    assert ta.percentile(values, q) == expected


@pytest.mark.parametrize("period,role,model,expected_calls", [
    ("24h", "", "", 4),
    ("24h", "main", "", 2),
    ("24h", "", "glm-5.3-flash", 1),
    ("7d", "", "", 5),
])
def test_summarize_filters_groups_and_paginates(period, role, model, expected_calls):
    docs = [
        _doc(10, model="glm-5.3", role="main", inp=10000, cached=9000, lat=1000),
        _doc(20, model="glm-5.3", role="main", inp=10000, cached=7000, lat=2000),
        _doc(30, model="glm-5.3", role="judge", inp=1000, cached=500, lat=3000),
        _doc(40, model="glm-5.3-flash", role="workflow", inp=2000, cached=0, lat=500),
        _doc(60 * 48, model="glm-5.3", role="main", inp=5000, cached=4000, lat=1500),  # 2 дня назад
    ]
    res = ta.summarize(docs, period=period, role=role, model=model, page=1, page_size=2, now=NOW)
    assert res["summary"]["calls"] == expected_calls
    assert len(res["rows"]) == min(2, expected_calls)
    assert res["pagination"]["total_rows"] == expected_calls
    assert len(res["trend"]) == ta.TREND_BUCKETS
    if not role and not model and period == "24h":
        assert {(g["model"], g["role"]) for g in res["by_group"]} == {
            ("glm-5.3", "main"), ("glm-5.3", "judge"), ("glm-5.3-flash", "workflow"),
        }


@pytest.mark.parametrize("lines,expected", [
    (["[мост] нет связи"] * 4, ["[мост] нет связи  [×4]"]),
    (
        ["05:31:10 [мост] нет связи", "05:31:12 [мост] нет связи", "05:31:14 [мост] нет связи"],
        ["05:31:10 [мост] нет связи  [05:31:10-05:31:14 · ×3]"],
    ),
    (["ERROR: real bug", "ping", "ping", "ping"], ["ERROR: real bug", "ping  [×3]"]),
])
def test_collapse_repeated_lines(lines, expected):
    assert log_tail.collapse_repeated_lines(lines) == expected


def test_read_log_tail_preserves_error_above_repeats(tmp_path):
    log_file = tmp_path / "bridge.log"
    content = ["05:30:00 ERROR: root cause"] + [f"05:31:{i:02d} [мост] retry" for i in range(40)]
    log_file.write_text("\n".join(content), encoding="utf-8")

    collapsed = log_tail.read_log_tail("bridge", logs_dir=tmp_path, lines=5, collapse_repeats=True)
    assert "ERROR: root cause" in collapsed
    assert "×40" in collapsed

    raw = log_tail.read_log_tail("bridge", logs_dir=tmp_path, lines=5, collapse_repeats=False)
    assert "ERROR: root cause" not in raw
    assert len(raw.splitlines()) == 5


def test_sweep_logs_rotates_oversized_and_removes_stale_backup(tmp_path):
    big = tmp_path / "gateway.log"
    big.write_bytes(b"x" * 2048)
    stale = tmp_path / "old.log.1"
    stale.write_text("old", encoding="utf-8")
    old_mtime = NOW.timestamp() - 10 * 86400
    os.utime(stale, (old_mtime, old_mtime))

    res = log_tail.sweep_logs(tmp_path, max_bytes=1024, stale_days=7, now=NOW.timestamp())
    assert "gateway.log" in res["rotated"]
    assert "old.log.1" in res["removed"]
    assert not stale.exists()
    assert (tmp_path / "gateway.log.1").is_file()
