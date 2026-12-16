# Состояние и сбои

`GET /health` отдаёт одной строкой, кто ведёт ход и что с блоками. Каждая проверка идёт не дольше
`SAM_HEALTH_PROBE_TIMEOUT_S` (1 с). Для борды, кастомных приложений и внешней Grafana доступны также
`GET /sam/stand/logs`, `GET /sam/stand/logs/{name}?lines=80` (с маскировкой секретов) и
`GET /sam/stand/recovery` (`schema_version: 1`, состояние FSM, владение сервисами, хэш-аудит).

| Поле `/health` | Что значит |
|---|---|
| `main_model` | кто ведёт ход сейчас |
| `components` | `sqlite` (или `mongo`), `qdrant`, `mcp`, `cortex`: `ok`, `down: причина` или `timeout` |
| `compression` | сжатие истории по сессиям |
| `workflows` | загруженные workflow и точки решения |
| `stand_watch` | когда надзор последний раз отбился, возраст в секундах |

Действия при отказе:

| Отказ | Признак | Действие |
|---|---|---|
| блок стенда | строка `components`, `GET /sam/stand/logs/<имя>` | надзор `scripts/stand_watch.py` (до `N` ретраев), затем `helpless` + эскалация в `cortex` |
| шлюз целиком | `/health` не отвечает | `scripts/stand_watch.py` и автономный `python -m cortex.supervisor` (`self-recovery`, порядок `P0 -> P3`) |
| надзор молчит | `stand_watch`, `stand_watch.health`, `logs/stand_watch.log` | `stand-silence` или `cortex.supervisor` (при зелёном шлюзе перезапускает `stand_watch`) |
| тотальная тишина (> 1 ч) | нет пингов в шине и `/health` не подтверждён | внутренний пульс `python -m cortex.supervisor --deadman` (`workflows/cortex-deadman.yml`) |
| саботаж периметра | `HALTED` в `/sam/stand/recovery` и `recovery-audit.jsonl` | права `BreakGlassLease` не выдаются; после проверки человеком — `python -m cortex.supervisor --reset-halt` |
| модель не отвечает | `main_model`, лог шлюза | `POST /sam/main-model`, `switch_main_model` |

Кто что поднимает, как устроены надзор и базовый восстановительный харнес — [stand](../architecture/stand/stand.md)
и [ADR-030](../adr/030-autonomous-recovery-supervisor-and-cortex.md).
