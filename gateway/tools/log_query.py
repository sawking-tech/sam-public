"""Инструмент SAM для произвольного поиска, фильтрации и JOIN-анализа логов в DuckDB."""
from __future__ import annotations

import json
from pathlib import Path

from common import log_query, log_tail


def log_query_impl(params: dict, *, logs_dir: Path = log_tail.LOGS_DIR) -> str:
    """Выполнить структурированный или read-only SQL/JOIN-запрос по логам через DuckDB."""
    try:
        res = log_query.query_logs(
            logs_dir,
            services=params.get("services"),
            levels=params.get("levels"),
            since=params.get("since"),
            until=params.get("until"),
            q=params.get("q"),
            contains=params.get("contains"),
            regex=params.get("regex"),
            correlation_id=params.get("correlation_id"),
            group_by=params.get("group_by"),
            sql=params.get("sql"),
            limit=int(params.get("limit", log_query.DEFAULT_QUERY_LIMIT)),
            offset=int(params.get("offset", 0)),
        )
        return json.dumps(res, ensure_ascii=False)
    except (ValueError, TypeError, OSError) as exc:
        return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)
