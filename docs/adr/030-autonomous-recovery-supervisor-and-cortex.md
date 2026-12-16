# ADR-030: Самовосстановление через разделение надзора и автономного Cortex (эскалация и break-glass)

**Статус:** принято (`#27`)

## Контекст

Надзор стенда (`gateway/stand_checks.py`, `gateway/stand_watch_keeper.py`, `scripts/stand_watch.py`) и доменное ядро
агента (`cortex`) изначально жили вперемешку с HTTP-шлюзом (`gateway/`). При поломке `gateway` или зацикленном
падении службы детерминированный перезапуск не справляется, а агент-восстановитель не мог подняться автономно из-за
зависимости от `gateway/`.

## Решение

Разделить мониторинг и агентское восстановление на две роли с трёхуровневой эскалацией:

1. **Уровень 1 — Надзор (`supervisor`, без LLM):** детерминированный оркестратор и мониторинг. Проверяет живость
   служб (`gateway`, `voice`, `bridge`, `mcp`, `tts`, `embedder`, `radar`, `cortex`) и перезапускает упавшее по
   простым правилам с лимитом попыток.
2. **Уровень 2 — Эскалация, взаимная проактивность и детекция аномалий (`supervisor <-> cortex`):**
   - если служба не поднимается после `N` рестартов, надзор переводит **конкретный** сервис в беспомощный режим
     (`helpless` в `BUS_DIR/control-ownership.json` — команды надзора по нему уходят в блэкхол) и эскалирует
     инцидент с `incident_id` и срезом хвоста логов (`common/log_tail.py`) в единую шину `BUS_DIR/supervisor-events.jsonl`;
   - надзор не выходит из `helpless` сам — обратно его явно взводит только `cortex` после подтверждённого
     восстановления (`release_to_supervisor`). Если надзор не отвечает или буянит, `cortex` сам ставит
     `cortex_override` (на компонент или `override_all`);
   - `cortex` проактивно следит за живостью надзора (`stand_watch.health`), свободным местом на диске и целостностью
     контура безопасности (`gateway/tool_policy.json`, `config/features.json`, `common/access.py`, `privilege.key`,
     `cortex/supervisor/*`, `cortex/SYSTEM_MAP.md`, `scripts/stand_watch.py`). При саботаже/повреждении файлов
     безопасности `BreakGlassLease` **не выдаётся** — автомат сразу переходит в липкий `HALTED` с алертом человеку.
   Рядом с `cortex` (`cortex/SYSTEM_MAP.md`) лежит компактная карта системы, а порядок восстановления задан
   декларативным реестром `cortex/supervisor/topology.py` (`P0` логи/шина/хранилище -> `P1` надзор/шлюз/cortex ->
   `P2` embedder/mcp -> `P3` органы).
3. **Уровень 3 — Полный крах и конечный автомат (`cortex/supervisor/fsm.py` + `runner.py`):**
   - `python -m cortex.supervisor` (и `--once` для крона ослепшего Cortex, `--reset-halt` для явного сброса `HALTED`)
     работает по fail-closed инварианту `proof-of-life`: любой исход, кроме доказанно зелёного критического контура
     (`P0`/`P1`), ведёт в единый сценарий `RECOVERING` с одноразовым `BreakGlassLease` (TTL + лимит миссий + backoff).
   - Состояния FSM: `STOPPED`, `GREEN`, `DEGRADED_SUPERVISOR`, `SUSPECT` (debounce), `RECOVERING` (гистерезис выхода
     `green_streak >= 3`), `HALTED` (липкий). Состояние хранится атомарно в `BUS_DIR/recovery-state.json` (с fallback
     в temp при мёртвой шине), а аудит пишется write-ahead в `BUS_DIR/recovery-audit.jsonl` с SHA-256 хэш-цепочкой и `fsync`.
   - Для борды, кастомных приложений и внешней Grafana шлюз отдаёт `GET /sam/stand/logs`, `GET /sam/stand/logs/{name}`
     (с маскировкой секретов и `Cache-Control: no-store`) и `GET /sam/stand/recovery` (`schema_version: 1`).
4. **Двухслойный харнес без расщепления личности (`cortex/supervisor/recovery_agent.py`):**
   - `cortex/` выступает **базовым харнесом** (Слой 1), а `gateway/` + органы — **SAM-харнесом** поверх него (Слой 2).
   - У `cortex` есть единая кратковременная диалоговая память (`BUS_DIR/cortex-short-memory.jsonl`, простое плавающее
     окно без компрессии: `32K` в норме и расширение до `240K` при аварии), выравнивающий буфер входящих
     (`BUS_DIR/cortex-inbox.jsonl`, к которому подмешивается внутренний пульс `--deadman` / `workflows/cortex-deadman.yml`),
     встроенный локальный тулколлинг без MCP (`probe_health`, `list_logs`, `read_log_tail`, `load_skill`, `read_file`,
     `run_shell` под неотключаемыми гардами) и скилл `.agents/skills/self-recovery/SKILL.md`.
   - При отказе `gateway` и БД `cortex` не расщепляется на отдельный клон, а линейно продолжает в своём базовом
     харнесе (многошаговый цикл `cortex/core/agent_loop.py`), пока не вернёт верхний слой.

### Границы модулей и инвариант гардов

- `common/` — чистый leaf-слой без зависимостей от пакетов SAM (`env`, `access`, `privilege_key`, `secret_mask`,
  `app_tools`, `bus_health`, `speech_meta`, `cli_utils`).
- `cortex/` (`cortex/core/`, `cortex/acp/`, `cortex/supervisor/`) — ноль импортов из `gateway/` и органов
  (`voice/`, `radar/`, `mcp/`), проверяется AST guard-тестом `tests/test_module_boundaries.py`.
- **Неотключаемость гардов:** `tool_policy.py`, `guard_patterns.py`, `readonly_command.py` и `guard_scope.py` живут
  внутри `cortex/core/`. Пока жив `cortex`, механика гардов жива и не может быть отключена; режим `break-glass` не
  выключает гарды, а выдаёт одноразовый `BreakGlassLease` на миссию восстановления с обязательным логированием
  каждого шага для последующего аудита.

### Прогресс реализации

- [x] P0: Выделен чистый пакет `common/`, разорван цикл `gateway <-> voice`, добавлен AST guard-тест (`PR #32`).
- [x] P1: Доменное ядро перенесено в `cortex/core/`, достигнуто `cortex -> gateway = 0` и `cortex -> органы = 0` (`PR #33`).
- [x] P2: Создан автономный `cortex/supervisor/` (3-уровневая эскалация, `BreakGlassLease`, взаимный контроль `stand_watch.health`, проактивная проверка контура безопасности) и компактная карта `cortex/SYSTEM_MAP.md`.
- [x] P3: `scripts/stand_watch.py` подключён к `cortex.supervisor` (`SupervisorBridge`, эскалация и аномалии в единую шину `BUS_DIR`, тесты в `tests/test_cortex_supervisor.py`).
- [x] P4: Замкнут контур самовосстановления: `common/log_tail.py`, `cortex/supervisor/topology.py`, `cortex/supervisor/fsm.py`, `cortex/supervisor/ownership.py`, `cortex/supervisor/runner.py`, `cortex/supervisor/__main__.py`, ручки `GET /sam/stand/logs` и `GET /sam/stand/recovery`, исчерпывающий перебор FSM и тесты аудита.
- [x] P5: Добавлен автономный агент `cortex/supervisor/recovery_agent.py` (кратковременная память `32K -> 240K`, буфер `CortexInboxBuffer`, встроенный тулколлинг под гардами, `agent_loop`), скилл `.agents/skills/self-recovery/SKILL.md` и вечный крон `workflows/cortex-deadman.yml` (`--deadman`).

## Рассмотренные варианты

**Оставить восстановление целиком внутри `gateway/agent.py`.** Отклонён: при поломке самого `gateway` агент
недоступен и не может поднять упавший шлюз.

**Дать `cortex` постоянные неограниченные права на систему.** Отклонён: нарушает принцип минимальных привилегий
в штатном режиме; полные права допустимы только при потере штатного контура и строго на одну задачу восстановления с
обязательным последующим аудитом.

## Риски и что с ними делаем

| Риск | Что происходит | Чем закрыт |
|---|---|---|
| Бесконечный цикл рестартов и LLM-починок | Расход квоты и постоянный рестарт сломанного сервиса | Лимит рестартов `N` на уровне надзора, бюджет шагов на уровне `cortex`, запись в журнал |
| Неконтролируемые правки в режиме `break-glass` | Агент меняет код или конфиги без ведома владельца | Права выдаются ровно на 1 задачу до возврата канала связи, затем снимаются; все правки видны в git diff для планового аудита |
| Возврат скрытой зависимости `cortex -> gateway` | `cortex` снова перестаёт стартовать при сломанном шлюзе | Жёсткий AST guard-тест `tests/test_module_boundaries.py` в CI на каждый PR |

## Последствия

| Обязывает | Что даёт |
|---|---|
| Держать `cortex/` без импортов из `gateway/` и органов | `cortex` запускается и диагностирует поломки даже при полностью неработающем шлюзе |
| Обновлять компактную карту системы при смене раскладки модулей | Восстановитель сразу знает, где лежат службы, конфиги и команды подъёма |

| Запрещает или ограничивает | Чем платим |
|---|---|
| Добавлять импорты `gateway.*` в `cortex/` | Общий код выносится в `common/` или `cortex/core/` с явной инъекцией зависимостей |
| Оставлять `break-glass` права активными после возврата канала связи | Требуется явный шаг планового аудита после аварийного восстановления |
