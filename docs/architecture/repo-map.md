# Карта файлов репозитория

Подробный справочник модулей, инструментов, репозиториев и тестового покрытия SAM. Общие границы слоёв и направления зависимостей — в [structure.md](structure.md).

## Gateway (agent runtime)

Из `gateway/agent.py` вынесены `runner`, `agent_loop`, `worker`, `tools` и `repos` с DI; сам `gateway/agent.py` собирает зависимости и регистрирует `BaseTool`-классы и тонкие обёртки:

| Файл | Назначение |
|------|------------|
| `gateway/agent.py` | Регистрация tools (`BaseTool` классы) + lazy deps + тонкие врапперы |
| `gateway/main.py` | FastAPI-роутер — только маршрутизация |
| `gateway/runner.py` | `SAMAgentRunner.run` -> `run_turn(deps)`. Один user turn: история, RAG, guard, `agent_loop`, voice gate, retry |
| `gateway/agent_loop.py` | Универсальный async loop: OpenAI tools + Harmony + custom text-parse, loop guard, dedup, parallel tool exec |
| `gateway/worker.py` | `WorkerDeps` + `run_worker` / `run_worker_task` / `resume_worker_task` (`SAM-38`), `ContextVar` сессии |
| `gateway/agent_budget.py` | Пул шагов на дерево (`ADR-CORTEX-002`): `SAM_AGENT_STEPS` (30), `SAM_AGENT_STEPS_CAP` (100), `SAM_AGENT_CHANNEL_CALLS` (10) |
| `gateway/privilege_key.py` | Ключ привилегий (`X-SAM-Privilege`) для `/sam/agents`, `/grant`, `/sam/main-model`, `/sam/llm/switch`; лежит в `data/secrets` |
| `gateway/push_queue.py`, `gateway/push_dispatch.py` | Очередь push в основную модель (`ADR-GW-002`): `alone` / `batch` / `merge`, подтверждение или повтор |
| `gateway/speech_meta.py` | Что не звучит (`ADR-VOICE-003`): любой парный блок `<имя>...</имя>` — мета для монитора/workflow и молчание |
| `gateway/llm_client.py` | Адаптер LLM (cooldown, 429 backoff, 403 quota, 500/503 skip) |
| `gateway/token_usage.py` | `SAM-48`: usage каждого вызова LLM с сессией и ролью (`usage_scope`), приёмник — `TokenUsageRepo` |
| `gateway/llm_router.py` | Выбор LLM по задаче + детект `prompt_format` |
| `gateway/provider_transform.py` | `sanitize_tools_for_provider` + `normalize_messages_for_provider` (особенности провайдеров) |
| `gateway/guard.py` | Safety guard: паттерны + LLM sub-agent для high-risk tools |
| `gateway/compression.py` | `SAM-36`: плавающее окно памяти + summary chain + архив |
| `gateway/context_api.py` | REST/WS API Инспектора контекста `/sam/context/*` и пульт управления доской/тредом (`ADR-MEM-004`, `#86`) |
| `gateway/text_utils.py` | `strip_thinking`, разбор речи и каналов |
| `SAM.md` | Системные инструкции SAM разделами `## ИМЯ` (читается при старте шлюза через `gateway/prompts/instructions.py`) |
| `gateway/prompts/soul_seed.md` | Заготовка души SAM (`IDENTITY`, `CHARACTER`, `TONE`): засевает пустую коллекцию `_soul` |
| `data/SAM.md` | Личный слой (вне git): имена в шапке и личные инструкции (`gateway/prompts/personal.py`) |
| `gateway/soul_service.py`, `gateway/repos/soul_repo.py` | Душа SAM в хранилище `_soul`: засев из заготовки, правка со схемой, история и откат |
| `gateway/prompts/` | Сборка промптов из души и инструкций (`soul.py`, `instructions.py`, `sections.py`, `prompt_md.py`, `personal.py`, `system.py`, `voice.py`, `lead.py`, `worker.py`) |
| `gateway/event_bus.py` | EventBus: WS broadcast + запись в хранилище + очередь инъекций |
| `gateway/session_lock.py` | `SAM-01`: per-session `asyncio.Lock` + накопление очереди |
| `gateway/stt_dedup.py` | `SAM-32`: TF-IDF cosine дедуп распознавания речи |
| `gateway/catalog.py` | CRUD каталога: устройства / люди / питомцы |
| `gateway/household.py`, `gateway/household_api.py` | Состав дома: блок промпта, анкета монитора (`docs/features/memory/household.md`) |
| `gateway/tasks.py` | Схема задач, CRUD, TTL-индекс |
| `gateway/worker_session.py` | `SAM-38`: persistent worker sessions для `resume` |
| `gateway/rag.py` | Industrial RAG: multi-facet TOC + HyDE-style + dedup + MMR |
| `gateway/mcp_client.py` | HTTP MCP client (`rpc`, `tools/list`, `tools/call`) |

## Tools (`gateway/tools/`)

Тонкие функции `*_impl(params, deps...)` с DI:

| Файл | Tools |
|------|-------|
| `gateway/tools/memory.py` | `remember`, `update_memory`, `list_memories`, `forget` |
| `gateway/tools/catalog.py` | `get_devices`, `get_catalog`, `set_household_member`, `wake_device` |
| `gateway/tools/tasks.py` | `get_tasks`, `cancel_task` |
| `gateway/tools/web.py` | `search_web` (invidious/google/ddg) |
| `gateway/tools/mcp.py` | `mcp_call` (`tools/list`, `tools/call` с error path) |
| `gateway/tools/coding_agents.py` | `claude_delegate` (backend-agnostic: Claude Code / OpenCode) |
| `gateway/tools/forget_topic.py` | `forget_topic` |
| `gateway/tools/capabilities.py` | `list_capabilities` |
| `gateway/tools/self_tune.py` | `tune_self`, `get_self_config` |
| `gateway/tools/soul.py` | `soul_show`, `soul_edit`, `soul_rollback` (характер SAM в хранилище) |
| `gateway/tools/set_env.py` | `set_env`, `get_env`, `list_env` |
| `gateway/tools/agents.py` | создать агента и ответить ему (REST `/sam/agents`, MCP sam), `ask_creator`, письмо собеседнику |
| `gateway/tools/agent_channel.py` | каналы агента разработки из `claude_delegate` к создателю (`SAM-164`) |
| `gateway/tools/main_model.py` | `switch_main_model` |
| `gateway/tools/quiet.py` | `quiet` |
| `gateway/tools/dialogue_notes.py` | `dialogue_context`, `update_dialogue_notes` (шаги workflow, `SAM-131`) |
| `gateway/tools/amend_reply.py` | `amend_reply` (шаг workflow, `SAM-166`) |
| `gateway/tools/apps.py` | `app_make`, `app_update`, `app_list`, `app_stop` (живые приложения, `SAM-183`) |
| `gateway/tools/supervisor.py` | `supervisor_plugin` (`list`/`register`/`unregister` плагинов в `config/supervisor.d/`, защита базовых служб) |

## Memory (`memory/`, автономный слой, `-> gateway = 0`)

| Файл | Назначение |
|------|------------|
| `memory/context_builder.py` | Сборка промпта под KV-кэш: стабильный `system` префикс -> история -> динамический хвост (`WorkingBoard`, ассоциации) |
| `memory/context_snapshot.py` | Хранилище снимков контекста в SQLite: база + до 10 дельт с пошаговым diff и склейкой при старте (`ADR-MEM-004`) |
| `memory/context_journal.py` | `ContextJournal`: Checkpoint + WAL с монотонным `seq`/`watermark_seq`, переживает недоступность БД (`ADR-MEM-001`) |
| `memory/segments.py` | Зональная семантическая нумерация блоков (`t`/`b`/`a`) без поломки KV-кэша |
| `memory/associations.py` | Система ассоциаций поверх Qdrant/эмбеддера с `AssociationCircuit` (мягкое самоустранение при отказе) |
| `memory/repos/` | Чистые репозитории (`ContextThreadRepo`, `MemoryRepo`, `ArchiveRepo`, `DialogueNotesRepo`, `SoulRepo`); в `gateway/repos/` тонкие алиасы |

## Workflow Engine (`workflow_engine/`, автономный слой, `-> gateway = 0`)

| Файл | Назначение |
|------|------------|
| `workflow_engine/engine.py` | Планировщик сценариев (`workflows/*.yml`), подписка на `EventBus`, тики и аренда |
| `workflow_engine/spec.py`, `gates.py`, `ask.py` | Парсер YAML-спецификаций, ворота условий и вызов модели |
| `workflow_engine/push_queue.py`, `push_dispatch.py` | Очередь и диспетчер push в основную модель (`ADR-GW-002`) |

## Supervisor (`supervisor/`, автономный слой, `0` LLM, `-> gateway/cortex = 0`)

| Файл | Назначение |
|------|------------|
| `supervisor/plugins.py`, `probes.py`, `restarts.py` | Единый контракт плагинов (`CheckPlugin`, `config/features.json`, `data/apps/`, `config/supervisor.d/`), защита `BUILTIN_SERVICE_NAMES`, нормализация проб и детерминированные рестарты |
| `supervisor/state_store.py`, `logger.py`, `ownership.py`, `escalation.py` | Персистентное состояние (`supervisor-state.json`), ротируемый лог (`logs/supervisor.log`), карта `helpless`, эскалация и периодический пинг Cortex (`ADR-SUP-001`) |

## Repos (`gateway/repos/`)

CRUD для SQLite (по умолчанию) и MongoDB (опционально) с DI для тестов:

| Файл | Что |
|------|-----|
| `gateway/repos/memory_repo.py` | RAG-факты: `_to_object_id`, архив/разархив, связи |
| `gateway/repos/session_repo.py` | CRUD истории сессии |
| `gateway/repos/meta_repo.py` | `_sessions_meta`: кэш сводного summary для компрессии |
| `gateway/repos/token_usage_repo.py` | `_token_usage`: запись вызовов и `totals_by_role` по сессии |
| `gateway/repos/archive_repo.py` | Архив сжатых сообщений (`ADR-MEM-002`) |
| `gateway/repos/dialogue_notes_repo.py` | Заметки основной модели о разговоре (`SAM-131`) |
| `gateway/repos/soul_repo.py` | `_soul`: разделы души, версии, история для отката |

## Cortex (`cortex/`, базовый харнес)

| Файл | Назначение |
|------|------------|
| `cortex/acp/agent.py` | Свой агент за ACP (`ADR-CORTEX-001`): сессия с MCP, ход через `agent_loop`, отмена, разрешения, инъекция `_sam/inject` |
| `cortex/acp/mcp_tools.py` | Инструменты MCP сессии через SDK `mcp`: схемы для модели, реестр для разбора текста, вызов |
| `cortex/acp/updates.py` | События цикла -> обновления сессии ACP (текст потоком, вызов и итог инструмента) |
| `cortex/acp/stdio.py` | Потоки протокола на исходных stdin/stdout, `print` — в stderr |
| `cortex/acp/tool_search.py` | Поиск инструментов: мост `tool_search`, BM25 по основам слов |
| `cortex/acp/rights.py` | Права сессии от создателя (`SAM-133`): `_meta` новой сессии — создатель, выдача инструментов, метка сложности, глубина детей |
| `cortex/acp/channels.py` | Каналы агента (`SAM-133`): `ask_creator`, `report_status`, `request_permission`, `send_to_agent`, `spawn_agent`, `grant_child` (`_sam/agent_event`) |
| `gateway/cortex_workers.py` | Агенты SAM в сессиях Cortex (`spawn_agent framework=cortex`, `SAM_AGENT_FRAMEWORK`, `SAM_CORTEX_WAIT_S`) |
| `gateway/tool_text_parse.py` | Разбор вызовов из текста (мета-формат) по переданному реестру — общий для шлюза и Cortex |

## MCP / Static / Infra

| Файл | Назначение |
|------|------------|
| `gateway/static/monitor.html` | Рабочее окно SAM (WebSocket-лента, сессии, задачи, настройки, дом, душа) |
| `gateway/static/logs.html`, `gateway/token_analytics.py` | Встроенное приложение «Монитор» (`/logs`): боковая панель (`Токены и кэш`, `Супервизор`, `Алерты`, `Логи`), аналитика токенов и алерты (`common/log_alerts.py`) |
| `gateway/static/context.html`, `gateway/static/context/` | Встроенное приложение «Контекст» (`/context`): CodeMirror 6, карта 10 секций, KV-BREAK, Compare View и панель инспектора (`#86`) |
| `gateway/radar_switch.py` | Выключатель радара `SAM_RADAR` (по умолчанию выключен) |
| `radar/` | Радар присутствия отдельным приложением (`SAM-198`): `python -m radar.presence_service` (`:8010`), `gateway/radar_client.py` |
| `gateway/soul_api.py` | REST души: `/sam/soul`, запись и откат с ключом привилегий или ключом команд |
| `gateway/apps_api.py` | Страница «Приложения» `/apps` (`SAM-204`) и API стенда `/sam/apps`; docker — через `gateway/apps.py` |
| `chat.py` | Терминальный чат с gateway (`python chat.py --device mypc`), основа TUI-пульта (`SAM-24`) |
| `mcp/mcp_aggregator.py` | Агрегатор MCP серверов -> один порт |
| `mcp/windows_control_server.py` | Windows: `run_command`, `powershell`, `screenshot`, `get_windows` |
| `mcp/client_agent.py` | Регистрация + heartbeat клиентского ПК |
| `mcp/configs/local.json` | Конфиг MCP серверов для текущего ПК |
| `docker/docker-compose.dev.yml` | MongoDB + Qdrant + n8n для dev |
| `.env` | API ключи и переменные (не в git) |

## Тесты (`tests/`)

Pytest + `pytest-asyncio`, SQLite в памяти и `mongomock` для Mongo, `FakeQdrant` + `FakeEmbedder` для RAG, подменённый `sounddevice`. Маркеры `integration`, `quality` и `hardware` исключены по умолчанию в CI.

Покрыты unit-тестами: `agent_loop`, `worker`, `runner`, `rag`, `guard`, `compression`, `provider_transform`, `llm_client`, `session_lock`, `stt_dedup`, `mcp_client`, `tools/*`, `repos/*`, `event_bus`, `supervisor/*`, `memory/*`, `workflow_engine/*`, `cortex/*`, `context_api`, `context_snapshot`. Полный список проверок приведён в конце каждого раздела `docs/features/`.
