# Структура кода

Раскладка кода: крупные блоки, средние внутри каждого, дерево папок и направления
зависимостей. Сверено с репозиторием.

## Крупные блоки

| Блок | Роль | Процесс |
|---|---|---|
| `common/` | чистый leaf-слой без зависимостей: `env`, `json_io`, `features`, `proc_tree`, `cli_base`, `access`, `privilege_key`, `secret_mask`, `app_tools`, `bus_health`, `speech_meta`, `cli_utils`, `log_tail`, `log_alerts` | библиотека (импортируется всеми пакетами) |
| `cortex/` | **Слой 1 (базовый харнес):** агентское ядро (`core/`: `agent_loop`, `working_board`, `task_compaction`, `repo_tools`), ACP-агент (`acp/`) | `python -m cortex.acp` |
| `supervisor/` | **Внешний детерминированный Супервизор (0 LLM, 0 импортов из `cortex/` и `gateway/`):** единый плагинный конвейер (`plugins`, `probes`, `restarts`), персистентность (`state_store`), логи (`logger`), карта `helpless` (`ownership`), эскалация и пинги Cortex | `scripts/stand_watch.py` |
| `memory/` | **Автономный слой памяти и контекста (0 импортов из `gateway/` и органов):** `ContextJournal` (Checkpoint+WAL), `ContextThreadRepo` + `memory/repos/`, `ContextBuilder` (под KV-кэш), зональная разметка `segments`, система ассоциаций `associations` | библиотека (`memory/`) |
| `workflow_engine/` | **Автономный движок проактивности и workflow (0 импортов из `gateway/` и органов, `#60`):** `engine` (планировщик), `spec`, `gates`, `ask`, `push_queue`, `push_dispatch` | библиотека (`workflow_engine/`, готово к отдельному процессу) |
| `gateway/` | **Слой 2 (HTTP/WS-фасад и корень композиции):** маршруты, шина-клей `EventBus`, сжатие, песочница, приложения (`/apps`, `/logs`) | процесс `uvicorn gateway.main:app`, порт 8000 |
| `voice/` | голосовой слой: слух, синтез, шина, мост, тикер | процессы `voice.layer.voice`, `.bridge`, `.ticker` |
| `mcp/` | MCP-серверы и агрегатор | процесс `mcp/mcp_aggregator.py`, порт 3000; остальные — его дочерние |
| `radar/` | радар присутствия, отдельное приложение (на паузе, `SAM_RADAR=1`) | процесс `python -m radar.presence_service`, порт 8010 |
| `scripts/` | служебные скрипты стенда и разовые инструменты | по вызову |
| `tests/` | тесты, включая AST guard-тест границ (`tests/test_module_boundaries.py`) | `pytest` |

Вне Python: `workflows/` (12 файлов - сценарии стенда), `docs/`, `docker/` (Dockerfile шлюза, песочницы, файрвола),
`n8n-workflows/`, `data/` (вне git).

## Средние блоки

### gateway

| Подпапка или группа | Модули |
|---|---|
| `main.py` | FastAPI-роутер: только маршруты, логики нет |
| `agent.py` | регистрация инструментов, их обёртки, сборка зависимостей |
| `agent_loop.py`, `runner.py`, `worker.py`, `worker_session.py`, `worker_partial.py` | цикл агента и жизнь задачи: ход, воркер, воскрешение, частичный итог |
| `agent_budget.py`, `agent_levels.py`, `task_class.py`, `model_choice.py`, `model_picker.py`, `model_catalog.py`, `model_profiles.py`, `model_stats.py`, `model_learning.py`, `model_report.py` | модель под задачу: шаги, метка, подбор по цене и вероятности успеха |
| `tools/` | реализации инструментов: `*_impl(params, deps)` на каждый инструмент модели |
| `repos/` | слой хранения (SQLite по умолчанию и MongoDB опционально): сессии, память, архив, души, токены, запуски задач |
| `prompts/` | сборка системных промптов: душа, инструкции, личный слой, голос, ведущий |
| `acp/` | клиент ACP: внешний агент за протоколом |
| `cortex_workers.py` | агенты SAM в сессиях Cortex |
| `apps.py`, `apps_api.py`, `apps_edge.py`, `app_view.py`, `app_tools.py`, `builtin_apps.py`, `builtin_proxy.py` | живые приложения и страницы шлюза |
| `sandbox*.py` | песочница: запуск, пакеты, сеть, клонирование, выгрузка |
| `llm_client.py`, `llm_router.py`, `llm_gate.py`, `llm_monitor.py`, `provider_transform.py` | вызов модели: адаптеры, выбор, очередь мест, форматы |
| `compression.py`, `compression_watch.py`, `memory_extract.py`, `dream.py` | контекст: сжатие, извлечение фактов, ночное обслуживание |
| `rag.py`, `lexical.py`, `recall.py`, `recall_history.py`, `embed_model.py`, `embedder_client.py`, `embedder_service.py` | память: поиск, слова, эмбеддер |
| `guard.py`, `guard_scope.py`, `tool_policy.py`, `readonly_command.py`, `turn_taint.py`, `command_auth.py`, `secret_mask.py`, `privilege_key.py`, `access.py`, `core_paths.py` | допуск и защита: политика, судья, ключи, маска секретов |
| `workflows.py`, `workflow_spec.py`, `workflow_gates.py`, `workflow_ask.py`, `push_queue.py`, `push_dispatch.py` | тонкие `sys.modules`-алиасы на автономный пакет `workflow_engine/` (`#60`) |
| `event_bus.py`, `session_lock.py`, `main_model.py`, `voice_turn.py`, `voice_socket.py`, `addressee.py`, `fast_voice_gate.py`, `fast_backoff.py`, `phrase_class.py`, `reply_class.py`, `spoken_history.py`, `speech_meta.py`, `stt_dedup.py` | ход и речь: шина, замок сессии, основная модель, голосовой ход, кому сказана фраза |
| `stand_checks.py`, `stand_report.py`, `stand_watch_keeper.py`, `stand_silence.py`, `health.py`, `restart.py` | стенд: проверки, отчёты, супервизор, перезапуск |
| `static/` | монитор, каркас страниц, страница приложений |

### voice

| Файл | Роль |
|---|---|
| `voice.py` | слух и озвучка одним процессом |
| `hearing.py`, `audio_core.py`, `mic_watch.py`, `speakers.py` | микрофон, эхоподавление, фраза, опознание голоса |
| `say_out.py`, `tts_client.py`, `audio_stream.py`, `turns.py`, `speech_text.py` | синтез, очередь реплик, судьба реплик, нарезка |
| `bus.py`, `config.py` | имена файлов шины и пути из окружения |
| `bridge.py`, `ticker.py`, `say.py` | мост к шлюзу, тикер для сессии, ответ ведущего |
| `vmic.py` | виртуальные входы узла звука |

### cortex

- `core/` — доменное ядро без зависимостей от `gateway`: `agent_loop`, `llm_client`, `llm_router`, `llm_gate`,
  `llm_monitor`, `provider_transform`, `cooldown_store`, `token_usage`, `reasoning`, `tool_policy`, `readonly_command`,
  `tool_text_parse`, `agent_levels`, `text_utils`, `guard_scope`, `guard_patterns`, `runaway`, `image_utils`,
  `acp_config`, `worker_ctx`.
- `acp/` — серверная сторона ACP (`agent.py`, `mcp_tools.py`, `rights.py`, `channels.py`, `tool_search.py`,
  `updates.py`, `stdio.py`, `prompt.py`, `config.py`).
- Связь со внешним Супервизором (`supervisor/`) отсутствует — разделение ролей описано в
  [ADR-SUP-001](../adr/supervisor/001-external-supervisor-and-cortex-recovery.md), карта компонентов — в
  [system-map.md](../operations/system-map.md).

## Двухслойная модель харнесов

Архитектура строится как двухслойная матрёшка (Microkernel + Rich Harness):

- **Слой 1 — базовый харнес (`cortex/`):** `agent_loop`, неотключаемые гарды, единая кратковременная память (`WorkingBoard`), встроенные repo-инструменты (`repo_list`, `repo_search`, `repo_read`, `repo_edit`, `repo_exec`) и ACP-сервер (`cortex.acp`). Живёт автономно без `gateway`, БД, внешнего Супервизора (`supervisor/`) и MCP.
- **Слой 2 — SAM-харнес (`gateway/` + органы + `supervisor/`):** обогащает линейный поток сознания большой памятью
  (SQLite WAL + FTS5 + Qdrant RAG + компрессия + архив + `DialogueNotes`), быстрой/основной моделью, голосом,
  workflow, `/apps`, инструментами ПК и внешним детерминированным Супервизором (`supervisor/`, `scripts/stand_watch.py`). При падении службы Супервизор после серии ретраев переводит её в `helpless` и шлёт событие в шину для починки силами `cortex`.

### mcp

`mcp_aggregator.py` - агрегатор нескольких серверов в один порт, `windows_control_server.py` - управление
компьютером, `sam_server.py` и `sam_http.py` - инструменты SAM для ведущего, `skills_server.py` - скиллы,
`radar_server.py` - переходник к радару, `agent_channel_server.py` - канал агента кода к создателю,
`client_agent.py` - регистрация и heartbeat клиентского ПК.

### radar

`presence_service.py` - сервис, `presence_api.py` - маршруты, `presence_sam_api.py` - ручки для SAM,
`presence_answers.py` - ответы словами, остальные `presence_*.py` - части расчёта: устройства, привычки, карта
радиоуровня, покрытие, ходьба, поток положения.

## Зависимости

Стрелка направлена к пакету, который импортируется (инварианты закреплены в `tests/test_module_boundaries.py`):

```mermaid
flowchart BT
    COMMON["common\n(leaf-утилиты, 0 зависимостей)"]

    subgraph CORTEX["Слой 1: базовый харнес (cortex)"]
        CORE["cortex.core\n(agent_loop, WorkingBoard, repo_tools)"] --> COMMON
        ACP["cortex.acp"] --> CORE
        ACP --> COMMON
    end

    subgraph SUPPKG["Внешний Супервизор (supervisor, 0 LLM)"]
        SUP["supervisor\n(ownership, escalation, topology, anomalies)"] --> COMMON
    end

    subgraph MEM["Автономный слой памяти (memory)"]
        MEMORY["memory\n(ContextJournal, ContextThreadRepo,\nContextBuilder, segments, associations)"] --> COMMON
        MEMORY --> CORE
    end

    subgraph SAM["Слой 2: фасад (gateway) + органы"]
        GW["gateway\n(HTTP/WS-фасад, EventBus-клей,\nworkflows, /apps, sandbox)"] --> COMMON
        GW --> CORE
        GW --> ACP
        GW --> SUP
        GW --> MEMORY
        VOICE["voice"] --> COMMON
        MCP["mcp"] --> COMMON
        RADAR["radar"] --> COMMON
    end
```

Ключевые инварианты границ (`tests/test_module_boundaries.py` в CI):
- `common/` не импортирует ни один пакет SAM (`0` зависимостей).
- `cortex/`, `memory/`, `workflow_engine/` и `supervisor/` не импортируют `gateway/` (`0` импортов) и органы `voice/`, `radar/`, локальный `mcp/` (`0` импортов).
- `cortex/` и `supervisor/` полностью независимы друг от друга (`0` перекрёстных импортов).
- Цикл `gateway <-> voice` ликвидирован (`gateway -> voice = 0`): оба пакета читают и пишут единую шину через
  `common.bus_health`.
- Храповик (ratchet) запрещает добавлять новые импорты leaf-утилит через `sys.modules`-алиасы в `gateway/`.

## Дерево папок

```
common/             чистый leaf-слой (env, access, privilege_key, secret_mask, app_tools, bus_health, speech_meta, cli_utils, log_tail)
cortex/             Слой 1: базовый харнес (0 импортов из gateway, supervisor и органов)
  core/             доменное ядро агента, LLM, repo_tools и неотключаемые гарды
  acp/              ACP-агент
supervisor/         внешний детерминированный Супервизор (plugins, probes, restarts, state_store, logger, ownership, escalation, topology, anomalies, status)
memory/             автономный слой сборки контекста, сегментов, ContextJournal и ассоциаций
workflow_engine/    планировщик лёгких сценариев стенда и push-очередь
gateway/            HTTP/WS шлюз, хранилище, песочница, приложения, маршруты API
  tools/            инструменты модели
  repos/            хранилище (SQLite по умолчанию и MongoDB опционально)
  prompts/          сборка промптов
  acp/              клиент ACP
  static/           монитор, каркас, страницы
voice/layer/        голосовой слой
mcp/                MCP-серверы и агрегатор
radar/              радар присутствия (на паузе)
  static/           страница радара
scripts/            скрипты стенда и служебные проверки
tests/              тесты и AST guard-тест границ
workflows/          сценарии стенда, файлом
docker/             образы шлюза, песочницы, файрвола
docs/               документация
data/               данные стенда (SQLite, Qdrant, apps, шина), вне git
```

Новое кладётся по тому же правилу: логика, которая решает, отдельно от того, что трогает внешний мир; доступ к
базе - в `repos/`, инструмент модели - в `tools/`, тест - в `tests/` рядом с именем модуля.
