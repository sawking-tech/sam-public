# ADR-SUP-001: Разделение внешнего Супервизора и фоновой починки силами Cortex

**Статус:** принято

## Контекст

Предыдущая попытка встроить автономное восстановление в подпакет `cortex/supervisor/` смешала две несовместимые роли:
- в `cortex/` (чистой агентной платформе) появились знание конкретных служб стенда, бесконечный polling `/health` и жёсткая привязка к структуре каталогов;
- конечный автомат уходил в липкий глобальный статус `HALTED` с ручным сбросом и арендой `BreakGlassLease`, из-за чего после трёх сбоев LLM-воркера `RecoveryAgent` весь стенд блокировался.

## Решение

Роли разделены строго по ответственности (детали эксплуатации — в [health.md](../../operations/health.md) и [stand.md](../../architecture/stand/stand.md)):

### 1. Внешний детерминированный Супервизор (`supervisor/` + `scripts/stand_watch.py`, 0 LLM)
- Работает по единому плагинному конвейеру (`CheckPlugin` в `supervisor/plugins.py`):
  - **Встроенные базовые службы (`BUILTIN_SERVICE_NAMES`)**: `docker:sam-mongo`, `docker:sam-qdrant`, `gateway`, `cortex`, `embedder`, `mcp`, `tts`, `voice`, `bridge`, `radar`. Их нельзя снять или переопределить пользовательским плагином (`unregister` / `config/supervisor.d/` отклоняются с ошибкой); опциональные базовые службы отключаются только через фича-флаги `config/features.json` (`requires`: `dep:*`, `feature:*`, `env:*`, `env_local_url:*`).
  - **Автообнаружение приложений**: Docker-контейнеры живых приложений (`data/apps/*/app.json` с `wanted=running`).
  - **Drop-in плагины (`config/supervisor.d/*.json`) и саморегистрация SAM**: новые БД, MCP-серверы и микросервисы добавляются через JSON, REST `/sam/stand/supervisor/plugins` или инструмент SAM `supervisor_plugin`.
- **Гибкая нормализация контракта пробы (`supervisor/probes.py`)**: один движок выполняет `http`, `pulse`, `process`, `docker`, `tcp`, `command`, `gateway_component`, `composite` и на лету приводит произвольный ответ (JSON dot-path `extract_json_path`, `status_map`, `expect_in`/`expect_value`/`expect_contains`/`expect_regex`, HTTP-методы/коды, CLI exit-коды, поля пульсов `ts_field` в Unix/ISO-8601 и `status_field`) к общему статусу (`up` / `unhealthy` / `down`).
- **Персистентность, рестарты и полный лог**: ведёт ротируемый лог `logs/supervisor.log` с маскировкой секретов (`supervisor/logger.py`), сохраняет счётчики сбоев, таймеры и отметки `helpless` в `data/voice/bus/supervisor-state.json` (`supervisor/state_store.py`), переживая собственный рестарт без потери контекста и без обнуления серий.
- Исчерпав попытки по конкретному сервису `X` (`EscalationPolicy`: до `max_retries = 3`), переводит `X` в состояние `helpless` (`supervisor/ownership.py` -> `data/voice/bus/supervisor-ownership.json`), прекращает его рестартить и пишет событие `service_helpless` (с маскированным хвостом лога из `common/log_tail.py`) в шину `data/voice/bus/supervisor-events.jsonl`. Остальные сервисы Супервизор продолжает обслуживать штатно.
- Проверяет свободное место на диске и защитный периметр (`CRITICAL_SECURITY_PATHS`, `tool_policy.json`, `features.json`, `privilege.key`), публикуя событие `perimeter_anomaly`.

### 2. Автоматическое снятие `helpless`
- Как только healthcheck сервиса `X` возвращается зелёным `GREEN_STREAK_AUTO_CLEAR = 2` раза подряд, Супервизор самостоятельно удаляет запись `helpless` для `X` (`record_health`) и публикует событие `service_recovered`. Ручной возврат владения не требуется.

### 3. Реактивное восстановление через чистый Cortex
- Пока `X` остаётся в `helpless`, Супервизор не только ждёт его починки, но и периодически раз в `ping_interval_s` (300 с) публикует `service_helpless_ping` и шлёт `POST /sam/stand/recovery/ping` (если шлюз доступен). Сценарий `workflows/self-recovery.yml` (или прямое событие `service_helpless` / `perimeter_anomaly`) будит обычный `cortex` с инструкцией из скилла `self-recovery` и repo-инструментами (`docs/adr/cortex/003-self-edit-safety-and-repo-tools.md`). Починив конфигурацию или код, агент перезапускает `X`, Супервизор фиксирует зелёный healthcheck и снимает `helpless`.

## Рассмотренные варианты

**Мониторинг, `HALTED`, `BreakGlassLease` и выделенный `RecoveryAgent` внутри `cortex/supervisor/`.** Отклонён: замусоривал агентскую платформу инфраструктурной логикой, дублировал цикл `agent_loop` и создавал глобальную блокировку стенда при сбоях. Запись этого решения фиксирует удаление прежнего подпакета `cortex/supervisor`, deadman-workflow и `RecoveryAgent`.

## Риски и что с ними делаем

| Риск | Что происходит | Чем закрыт |
|---|---|---|
| Бесконечная цикличная перезагрузка битого сервиса | Нагрузка CPU и спам логами | Переход в `helpless` после 3 неудачных рестартов останавливает цикл до починки |
| Ложное снятие `helpless` при случайном «мигании» healthcheck | Супервизор начнёт рестартить нестабильный сервис слишком рано | Порог автоснятия требует `green_streak >= 2` последовательных зелёных проверок |
| Срыв границ модулей со временем | Возврат импортов `cortex` <-> `supervisor` | AST-тест `test_cortex_and_supervisor_are_mutually_independent` в `tests/test_module_boundaries.py` |

## Последствия

| Обязывает | Что даёт |
|---|---|
| `supervisor/` не использует LLM и не импортирует `cortex/`, `gateway/`, органы | Детерминированный Супервизор работает всегда и не падает от сбоев API моделей |
| Любая починка сломанного сервиса после `helpless` идёт через чистый `cortex` | Нет второго клона агентного харнеса; правки сразу тестируются в одном контуре |

| Запрещает или ограничивает | Чем платим |
|---|---|
| Заводить липкие глобальные состояния типа `HALTED`, ручные флаги возврата владения или код супервизора в `cortex/` | Ответственность за интерпретацию причин поломки полностью на Cortex после получения события `service_helpless` |
