"""Аналитика вызовов LLM и KV-кэша для модуля «Монитор» (#73).

Чистые функции без зависимости от FastAPI и БД: фильтрация по периоду/роли/модели,
группировка по `(model, role)` с p50/p95 задержки, бакеты для SVG-тренда и пагинация.
"""
from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from typing import Iterable

PERIOD_DAYS = {
    "today": 1,
    "24h": 1,
    "7d": 7,
    "30d": 30,
}
DEFAULT_PERIOD = "7d"
DEFAULT_PAGE_SIZE = 15
MAX_PAGE_SIZE = 100
TREND_BUCKETS = 12


def _parse_ts(raw) -> datetime | None:
    if isinstance(raw, datetime):
        return raw.astimezone(timezone.utc) if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
    if not raw:
        return None
    text = str(raw).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
        return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def period_since(period: str, now: datetime | None = None) -> tuple[str, datetime]:
    """Вернуть канонический ключ периода и UTC-границу `since`."""
    key = (period or DEFAULT_PERIOD).strip().lower()
    if key not in PERIOD_DAYS:
        key = DEFAULT_PERIOD
    ref = now or datetime.now(timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    if key == "today":
        return key, ref.replace(hour=0, minute=0, second=0, microsecond=0)
    if key == "24h":
        return key, ref - timedelta(hours=24)
    return key, ref - timedelta(days=PERIOD_DAYS[key])


def percentile(values: list[int], q: float) -> int:
    """Процентиль (q в 0..100) по отсортированному или произвольному списку целых."""
    if not values:
        return 0
    ordered = sorted(values)
    idx = (len(ordered) - 1) * (q / 100.0)
    lo = math.floor(idx)
    hi = math.ceil(idx)
    if lo == hi:
        return int(ordered[lo])
    return int(round(ordered[lo] + (ordered[hi] - ordered[lo]) * (idx - lo)))


def _normalize_row(d: dict) -> dict:
    dt = _parse_ts(d.get("timestamp") or d.get("ts"))
    return {
        "_dt": dt,
        "ts": dt.isoformat() if dt else str(d.get("timestamp") or d.get("ts") or ""),
        "session": str(d.get("session_id") or d.get("session") or ""),
        "role": str(d.get("role") or ""),
        "source": str(d.get("source") or ""),
        "model": str(d.get("model") or ""),
        "input_tokens": int(d.get("input_tokens") or 0),
        "cached_input_tokens": int(d.get("cached_input_tokens") or 0),
        "output_tokens": int(d.get("output_tokens") or 0),
        "latency_ms": int(d.get("latency_ms") or 0),
    }


def _build_trend(rows: list[dict], since: datetime, now: datetime, buckets: int = TREND_BUCKETS) -> list[dict]:
    """Разбить выборку на `buckets` ровных временных интервалов для SVG-графика."""
    if buckets <= 0:
        return []
    span_s = max(60.0, (now - since).total_seconds())
    step_s = span_s / buckets
    out = []
    for i in range(buckets):
        b_start = since + timedelta(seconds=i * step_s)
        label = b_start.strftime("%H:%M") if span_s <= 86400 * 1.5 else b_start.strftime("%d.%m")
        out.append({"label": label, "calls": 0, "input_tokens": 0, "cached_input_tokens": 0})
    for r in rows:
        dt = r["_dt"]
        if dt is None:
            continue
        idx = int((dt - since).total_seconds() // step_s)
        idx = max(0, min(buckets - 1, idx))
        slot = out[idx]
        slot["calls"] += 1
        slot["input_tokens"] += r["input_tokens"]
        slot["cached_input_tokens"] += r["cached_input_tokens"]
    return out


def summarize(
    docs: Iterable[dict],
    *,
    period: str = DEFAULT_PERIOD,
    role: str = "",
    model: str = "",
    page: int = 1,
    page_size: int = DEFAULT_PAGE_SIZE,
    now: datetime | None = None,
) -> dict:
    """Собрать сводку, группировку по `(model, role)`, тренд и одну страницу вызовов."""
    ref = now or datetime.now(timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    period_key, since = period_since(period, ref)

    all_rows = [_normalize_row(d) for d in docs]
    in_period = [r for r in all_rows if r["_dt"] is None or r["_dt"] >= since]
    facets = {
        "roles": sorted({r["role"] for r in in_period if r["role"]}),
        "models": sorted({r["model"] for r in in_period if r["model"]}),
    }

    role_f = (role or "").strip()
    model_f = (model or "").strip()
    filtered = [
        r for r in in_period
        if (not role_f or r["role"] == role_f) and (not model_f or r["model"] == model_f)
    ]
    filtered.sort(key=lambda r: r["ts"], reverse=True)

    tot_in = sum(r["input_tokens"] for r in filtered)
    tot_cached = sum(r["cached_input_tokens"] for r in filtered)
    tot_out = sum(r["output_tokens"] for r in filtered)
    lats = [r["latency_ms"] for r in filtered]
    avg_lat = int(round(sum(lats) / len(lats))) if lats else 0
    cache_pct = round((tot_cached / tot_in) * 100.0, 1) if tot_in else 0.0

    grouped: dict[tuple[str, str], list[dict]] = {}
    for r in filtered:
        grouped.setdefault((r["model"] or "—", r["role"] or "—"), []).append(r)

    by_group = []
    for (m_name, r_name), items in sorted(grouped.items(), key=lambda kv: (-len(kv[1]), kv[0])):
        g_in = sum(x["input_tokens"] for x in items)
        g_cached = sum(x["cached_input_tokens"] for x in items)
        g_out = sum(x["output_tokens"] for x in items)
        g_lats = [x["latency_ms"] for x in items]
        by_group.append({
            "model": m_name,
            "role": r_name,
            "calls": len(items),
            "input_tokens": g_in,
            "cached_input_tokens": g_cached,
            "output_tokens": g_out,
            "avg_input_tokens": int(round(g_in / len(items))) if items else 0,
            "cache_pct": round((g_cached / g_in) * 100.0, 1) if g_in else 0.0,
            "p50_latency_ms": percentile(g_lats, 50),
            "p95_latency_ms": percentile(g_lats, 95),
        })

    size = max(1, min(int(page_size or DEFAULT_PAGE_SIZE), MAX_PAGE_SIZE))
    total_rows = len(filtered)
    total_pages = max(1, math.ceil(total_rows / size))
    cur_page = max(1, min(int(page or 1), total_pages))
    start = (cur_page - 1) * size
    page_rows = [{k: v for k, v in r.items() if k != "_dt"} for r in filtered[start:start + size]]

    return {
        "ok": True,
        "period": period_key,
        "filters": {"role": role_f, "model": model_f},
        "facets": facets,
        "summary": {
            "calls": total_rows,
            "input_tokens": tot_in,
            "cached_input_tokens": tot_cached,
            "output_tokens": tot_out,
            "cache_pct": cache_pct,
            "avg_latency_ms": avg_lat,
            "p50_latency_ms": percentile(lats, 50),
            "p95_latency_ms": percentile(lats, 95),
        },
        "by_group": by_group,
        "trend": _build_trend(filtered, since, ref),
        "pagination": {
            "page": cur_page,
            "page_size": size,
            "total_rows": total_rows,
            "total_pages": total_pages,
        },
        "rows": page_rows,
    }
