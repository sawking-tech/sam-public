# Состояние и сбои

`GET /health` отдаёт одной строкой, кто ведёт ход и что с блоками. Каждая проверка идёт не дольше
`SAM_HEALTH_PROBE_TIMEOUT_S` (1 с). Для борды, кастомных приложений и внешней Grafana доступны также
`GET /sam/stand/logs`, `GET /sam/stand/logs/{name}?lines=80` (с маскировкой секретов),
`GET /sam/stand/recovery` (`schema_version: 2`, состояние `green`/`degraded`, наблюдаемые службы, `helpless`, события шины и аномалии периметра) и
`GET/POST/DELETE /sam/stand/supervisor/plugins` (управление пользовательскими плагинами Супервизора в `config/supervisor.d/` с защитой базовых служб `BUILTIN_SERVICE_NAMES`).

| Поле `/health` | Что значит |
|---|---|
| `main_model` | кто ведёт ход сейчас |
| `components` | `sqlite` (или `mongo`), `qdrant`, `mcp`, `cortex`: `ok`, `down: причина` или `timeout` |
| `compression` | сжатие истории по сессиям |
| `workflows` | загруженные workflow и точки решения |
| `stand_watch` | когда супервизор последний раз отбился, возраст в секундах |

Действия при отказе:

| Отказ | Признак | Действие |
|---|---|---|
| блок стенда | строка `components`, `GET /sam/stand/logs/<имя>` | внешний супервизор `python -m supervisor` (до 3 ретраев с состоянием в `supervisor-state.json` и логом `logs/supervisor.log`), затем `helpless` + периодический пинг `service_helpless_ping` (`workflows/self-recovery.yml`) для `cortex` |
| новая служба / MCP / БД | надо поставить под наблюдение без правок ядра | drop-in плагин `config/supervisor.d/*.json` или инструмент SAM `supervisor_plugin` (с гибкой нормализацией контракта пробы); базовые службы снять нельзя |
| шлюз целиком | `/health` не отвечает | `python -m supervisor` поднимает холодный старт (`gateway/restart.py`); при повторе сбоя - чинка в `cortex` по `self-recovery` |
| супервизор молчит | `stand_watch`, `supervisor.health`, `logs/supervisor.log` | `stand-silence` в workflow шлюза (перезапуск `python -m supervisor` через `supervisor.keeper`) |
| аномалия периметра | `perimeter_anomaly` в `/sam/stand/recovery` и `supervisor-events.jsonl` | проверка изменений в `CRITICAL_SECURITY_PATHS`, `tool_policy.json`, `features.json`, `privilege.key` |
| модель не отвечает | `main_model`, лог шлюза | `POST /sam/main-model`, `switch_main_model` |

Кто что поднимает, как устроены внешний Супервизор и починка в Cortex — [stand](../architecture/stand/stand.md),
[system-map](system-map.md) и [ADR-SUP-001](../adr/supervisor/001-external-supervisor-and-cortex-recovery.md).
