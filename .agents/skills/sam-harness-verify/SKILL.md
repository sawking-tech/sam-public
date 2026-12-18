---
name: sam-harness-verify
description: Комплексная методология тестирования, смока, UI-аудита и стабилизации харнеса SAM — матрица триггеров (после какой правки куда смотреть одновременно), проверка процессов/флагов, хвостов всех логов, цепочки ходов и контекста LLM, сквозных сценариев на SQLite и всех экранов UI в Playwright. Триггерить после любых правок runtime, инструментов, фичефлагов, памяти, workflow или UI и перед релизом.
---

# Комплексная проверка и стабилизация харнеса SAM

Единичный unit-тест или `GET /health == 200` **не доказывают**, что харнес работает. Реальные поломки живут на стыках: SQLite vs Mongo, `naive` vs `aware` даты, `sys.modules`-шимы при запуске через `-m`, перегруженный контекст LLM, зацикленные workflow и JS-краши в браузере.

## Матрица триггеров: после чего куда смотреть ОДНОВРЕМЕННО

| Триггер (что меняли) | Куда смотреть одновременно (обязательно все колонки) |
|---|---|
| **Старт / рестарт стенда, фичефлаги, `common/features.py`, `start_sam.ps1`** | 1) `python -m common.features check dep voice\|tts\|docker` и `python -m gateway.features check ...` (exit codes совпадают с `.env`);<br>2) Таблица живых процессов (`python.exe`, `powershell.exe`): **0 процессов** выключенных модулей и **0 дублей** (`Gateway`, `MCP`, `Supervisor`);<br>3) `/health` (`200`, `disabled_modules`, `log_alerts`) + хвосты `logs/gateway.log`, `logs/mcp.log`, `logs/supervisor.log`, `logs/embedder.log`. |
| **Память, SQLite/Mongo, `ContextBuilder`, `compression`, `tasks`, `sessions`** | 1) Все эндпоинты: `/health`, `/sam/sessions`, `/sam/tasks`, `/sam/stand/tokens` (ни одного `500` и `TypeError: offset-naive`);<br>2) Живой `spawn_agent` на `store=sqlite` -> задача создана, дошла до `done`, 0 `AttributeError` в `gateway.log`;<br>3) Реальный контекст, улетевший в LLM (`/sam/stand/tokens` + `llm_request` в ленте): KV-кэш hit > 70%, стабильный `system`-префикс, нет 10+ КБ мусора в `sessions`. |
| **Инструменты, агенты, `agent_loop`, промпты, `workflows/*.yml`, `log_alerts`** | 1) Цепочка ходов (траектория): сколько шагов заняла задача, нет ли лишних вызовов (`get_devices`, повторных `restart_component`, циклов `error-spike` -> `spawn_agent` -> `Traceback` -> `error-spike`);<br>2) Качество ответа: полный текст без обрезки по `max_tokens`/`runaway`, при самовосстановлении — строго `<silent></silent>`, без болтовни в чат;<br>3) `logs/gateway.log` и `logs/supervisor.log`: 0 новых `Traceback` и 0 неожиданных `service_helpless`. |
| **Любая правка UI (`/monitor`, `/context`, `/apps`, `/logs`, `shell_config.py`, CSS/JS)** | 1) Открыть в Playwright **все** страницы: `/apps`, `/monitor`, `/context`, `/logs?tab=services`, `/logs?tab=tokens`, `/logs?tab=alerts`, `/logs?tab=recovery`;<br>2) Проверить консоль браузера: **0 errors** (ни одного `TypeError`, `404`, `500`);<br>3) Смотреть вживую без фиксации вьюпорта (`browser_resize` на видимом окне запрещён): шапка/тулбар/модалки не обрезаются, работают клавиатура и тач-цели `40-44px` без hover-only действий, прямые URL переживают F5. |

## Шесть слоёв полной проверки (порядок прогона)

### Слой 1 — Процессы и канонические флаги
- Сверить `.env` (`SAM_DEP__VOICE__ENABLED`, `SAM_DEP__TTS__ENABLED`, `SAM_DEP__DOCKER__ENABLED`) с CLI:
  - `python -m common.features check dep voice` (ожидаемо `1` при `false`)
  - `python -m gateway.features check dep voice` (обратная совместимость шима!)
- Проверить процессы:
  - `0` процессов `voice.layer.voice`, `tts_silero_server`, `tts_cosy_server`, `voice.layer.bridge` при выключенных флагах;
  - `1` процесс `gateway`, `1` `mcp`, `1` `supervisor` (0 дублей; старый `cortex.supervisor` и `stand_watch.py` не запущены).

### Слой 2 — Хвосты всех логов (нулевая терпимость к немым ошибкам)
- Просмотреть `logs/gateway.log`, `logs/mcp.log`, `logs/embedder.log`, `logs/supervisor.log`.
- Красные маркеры (стоп-сигнал, сразу в `plan.kdl` и чинить):
  - любой `Traceback`, `AttributeError`, `TypeError`, `NameError`, `ModuleNotFoundError`, `500 Internal Server Error`;
  - обёртка PowerShell `NativeCommandError` / `RemoteException` на `stderr`;
  - сотни одинаковых строк или кадров TTY-анимации (`\r`) в файловом логе.

### Слой 3 — Контракт API и хелсчеки
- Проверить `200 OK` на:
  - `GET /health` (`status == "ok"`, `workflows >= 10`, `log_alerts` без ложного цикла)
  - `GET /sam/sessions` (не падает на `naive`/`aware` датах)
  - `GET /sam/tasks`
  - `GET /sam/stand/tokens?period=7d&page=1&page_size=15` (`ok == true`, `by_group`, `trend`, `pagination`)
  - `GET /sam/stand/logs` и `GET /sam/stand/logs/gateway?lines=50&dedup=1`
  - `GET /sam/stand/alerts` (+ CRUD `POST` -> `PATCH` -> `DELETE` на тестовом правиле `smoke-tmp`)
  - `GET /sam/stand/recovery` (`schema_version == 2`, `state == "green"` или честные `helpless`)

### Слой 4 — Цепочка ходов, контекст LLM и сквозные сценарии
- Отправить 2–3 реальных хода разной сложности (простой ответ, ответ со списком, запуск дочернего агента `spawn_agent`):
  - **Логика цепочки:** нет лишних ходов, дублей инструментов, хождения по кругу или болтовни «упал и поднялся сам».
  - **Контекст в LLM:** проверить `input_tokens` vs `cached_input_tokens` (KV-кэш hit > 70% на 2-м ходе), нет утечки огромных сырых выводов в постоянную историю, `output` не обрезан на полуслове.
  - **Дочерний агент (`spawn_agent`):** реально создаётся в SQLite (`tasks`), выполняется и закрывается `done` без ошибок хранилища.
  - **Негативный/хаос-тест (перед релизом):** уронить P2-сервис (`MCP`) -> проверка `helpless` после ретраев и автоснятия после зелёного healthcheck.

### Слой 5 — Безжалостный UI-аудит глазами (Playwright)
Пройти все 5 маршрутов (`/apps`, `/monitor`, `/context`, `/logs?tab=services|tokens|alerts|recovery`):
- **Консоль:** строго `0 errors`.
- **Естественный размер окна, клавиатура и тач:** запрещено вызывать `browser_resize` / `setViewportSize` на живом окне показа — проверяй естественную ширину; отдельно (headless) убеждайся, что от 360px нет горизонтального скролла, нет hover-only действий, а на `@media (pointer: coarse)` интерактивные цели `40-44px`.
- **Читаемость и плотность:** нет визуального мусора (технических алертов в шапке, полотен без пагинации, сырых англо-русских статусов `green / цела / идёт / unknown`).
- **Навигация и состояние:** переходы по верхнему меню и боковой панели, прямые URL (`?tab=`) и сохранность состояния после F5.
- **Чистота чата (`/monitor`):** по умолчанию виден диалог; внутренняя кухня вызовов (`spawn_agent`, `list_agents`, `restart_component`, `log_alert`, `dialogue_context`) спрятана за фильтром отладки.

### Слой 6 — Интерактивный разбор и живая перепроверка агентом
- Этот скилл — **не про обмазывание автотестами**, а про **интерактивное живое расследование ИИ-агентом**: смотреть глазами на реальные экраны в Playwright, читать живые логи и реальный контекст ходов, оценивать осмысленность шагов модели и удобство интерфейса.
- Каждая найденная аномалия сразу фиксируется в `.agents/session-context/plan.kdl` и чинится в корне причины (не симптома).
- Нельзя объявлять «готово», пока агент сам заново не прошёл по затронутым строкам матрицы триггеров вживую и не убедился глазами, что поломка исчезла и не сломала соседа.
