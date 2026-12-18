"""Инструмент DuckDB-запросов к логам (`query_logs`) для Cortex и RecoveryAgent.

Реализует тот же контракт провайдера, что и `RepoToolbox`, и работает
исключительно в read-only режиме через `common.log_query.query_logs`.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, Iterable

from common.log_query import DEFAULT_QUERY_LIMIT, query_logs
from common.log_tail import LOGS_DIR


def _schema_query_logs() -> dict:
    return {
        "type": "function",
        "function": {
            "name": "query_logs",
            "description": (
                "Поиск, произвольный диапазон времени, агрегация и read-only DuckDB SQL/JOIN "
                "по логам всех сервисов (`logs` таблица: ts, ts_epoch, level, service, message, "
                "correlation_id, repeat_count, repeat_first_ts, repeat_last_ts, repeat_rate_s, fields_json)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "services": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Фильтр по сервисам (например ['gateway','mcp']); пусто или ['*'] - все",
                    },
                    "levels": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Фильтр по уровням: INFO, WARNING, ERROR, CRITICAL",
                    },
                    "since": {
                        "type": "string",
                        "description": "Нижняя граница времени ('15m', '2h', '06:30:00' или ISO timestamp)",
                    },
                    "until": {
                        "type": "string",
                        "description": "Верхняя граница времени ('now', '5m', '06:45:00' или ISO timestamp)",
                    },
                    "q": {
                        "type": "string",
                        "description": 'KQL-фильтр: level:(ERROR OR CRITICAL) AND status:500..599, service!=voice, field:*, NOT, -term, raw:~"regex"',
                    },
                    "contains": {
                        "type": "string",
                        "description": "Подстрока без учёта регистра",
                    },
                    "regex": {
                        "type": "string",
                        "description": "RE2-регулярка по строке лога",
                    },
                    "correlation_id": {
                        "type": "string",
                        "description": "Сквозной correlation_id для сборки трассы по всем сервисам",
                    },
                    "group_by": {
                        "type": "string",
                        "description": "Группировка: service | level | correlation_id | minute | message",
                    },
                    "sql": {
                        "type": "string",
                        "description": "Read-only DuckDB SELECT/WITH запрос к таблице logs (включая SELF JOIN по correlation_id)",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Максимум строк в ответе (по умолчанию 100, до 500)",
                    },
                    "offset": {
                        "type": "integer",
                        "description": "Смещение для постраничного просмотра (по умолчанию 0)",
                    },
                },
                "required": [],
            },
        },
    }


def _call_query_logs_sync(logs_dir: Path, params: dict[str, Any]) -> str:
    try:
        res = query_logs(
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
            limit=int(params.get("limit", DEFAULT_QUERY_LIMIT)),
            offset=int(params.get("offset", 0)),
        )
        return json.dumps(res, ensure_ascii=False)
    except (ValueError, TypeError, OSError) as exc:
        return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)


class LogQueryToolbox:
    """Read-only DuckDB-тулбокс просмотра произвольного диапазона логов и JOIN-корреляции."""

    def __init__(
        self,
        logs_dir: Path = LOGS_DIR,
        *,
        allowed_names: Iterable[str] | None = None,
    ) -> None:
        self._logs_dir = Path(logs_dir)
        keep = {"query_logs"} if allowed_names is None else set(allowed_names)
        self._names = [n for n in ("query_logs",) if n in keep]

    @property
    def names(self) -> list[str]:
        return list(self._names)

    def only(self, names: Iterable[str]) -> "LogQueryToolbox":
        keep = set(names)
        return LogQueryToolbox(self._logs_dir, allowed_names=[n for n in self._names if n in keep])

    def schemas(self, names: Iterable[str]) -> list[dict]:
        return [_schema_query_logs() for n in names if n in self._names]

    def descriptions(self) -> dict[str, str]:
        schema = _schema_query_logs()["function"]
        return {n: schema["description"] for n in self._names}

    def registry(self) -> dict[str, list[dict]]:
        props = _schema_query_logs()["function"]["parameters"]["properties"]
        return {
            n: [
                {"name": k, "type": str(v.get("type", "string")), "required": False}
                for k, v in props.items()
            ]
            for n in self._names
        }

    def destructive(self) -> set[str]:
        return set()

    async def call(self, name: str, args: dict[str, Any] | None) -> str:
        if name not in self._names:
            return f"Ошибка: инструмент {name} недоступен"
        params = args if isinstance(args, dict) else {}
        return await asyncio.to_thread(_call_query_logs_sync, self._logs_dir, params)
