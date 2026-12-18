# Архитектурные решения SAM

ADR фиксирует архитектурное правило или контракт между частями системы — границы модулей, поток данных, способ хранения, выбор технологии. Детали реализации и настройки лежат в `docs/features/` и `docs/architecture/`.

## Структура каталога

Решения разделены на два уровня по зоне влияния и имеют сквозной код модуля в номере:
- Корень `docs/adr/` (`ADR-SYS-00N`) — общие системные решения, действующие на всю платформу.
- Подпапки `docs/adr/<module>/` — решения внутри конкретного модуля (`ADR-CORTEX-00N`, `ADR-MEM-00N`, `ADR-GW-00N`, `ADR-SUP-00N`, `ADR-VOICE-00N`, `ADR-MCP-00N`).

Номера внутри корня и каждой подпапки идут по порядку с `001`. По ссылкам на файлы следит `scripts/check_docs_links.py` в CI.

## Системные ADR (корень)

| Код | Решение | Статус |
|---|---|---|
| [ADR-SYS-001](001-zero-docker-local-storage.md) | Базовый self-hosted запуск без Docker — SQLite WAL и файловый Qdrant в `data/` по умолчанию | принято |
| [ADR-SYS-002](002-feature-flags-and-json-config.md) | Фича-флаги в `config/features.json` с отсечением в корне композиции и ключи метаданных `_comment_`/`_note_` | принято |
| [ADR-SYS-003](003-event-bus-and-module-boundaries.md) | Единая шина событий и строгие границы автономных пакетов (`common/`, `cortex/`, `memory/`, `workflow_engine/`, `supervisor/`) | принято |
| [ADR-SYS-004](004-llm-router-and-main-model.md) | Выбор LLM роутером по виду задачи с fallback-цепочкой и приоритетным списком основной модели | принято |

## Модульные ADR

### cortex/

| Код | Решение | Статус |
|---|---|---|
| [ADR-CORTEX-001](cortex/001-agent-system-behind-acp.md) | Агентная система отделена от шлюза за протоколом ACP и не импортирует органы и супервизор | принято |
| [ADR-CORTEX-002](cortex/002-agent-loop-and-background-workers.md) | Единый цикл агента (нативные tools + текстовый разбор) и разделение оркестратора с фоновыми воркерами | принято |
| [ADR-CORTEX-003](cortex/003-self-edit-safety-and-repo-tools.md) | Самомодификация через repo-инструменты и изолированный worktree с обязательной проверкой перед выкаткой | принято |

### memory/

| Код | Решение | Статус |
|---|---|---|
| [ADR-MEM-001](memory/001-context-and-memory-modes.md) | Оперативная (`WorkingBoard`) и долгая память по режимам, автономный `memory/`, `ContextJournal` (Checkpoint + WAL) | принято |
| [ADR-MEM-002](memory/002-history-compression-and-pauses.md) | Скользящее окно сжатия истории в токенах в паузах разговора с архивацией и извлечением фактов | принято |
| [ADR-MEM-003](memory/003-memory-truth-and-vector-index.md) | Основная БД (SQLite по умолчанию или MongoDB) хранит истину фактов, Qdrant держит перестраиваемый векторный индекс | принято |
| [ADR-MEM-004](memory/004-context-v2-kv-cache-and-inspector.md) | Разделение треда и tool_activity, канон пинов PIN_TOP/PIN_BOTTOM, база+10 дельт, /clear и dry-run инспектор контекста | принято |

### gateway/

| Код | Решение | Статус |
|---|---|---|
| [ADR-GW-001](gateway/001-session-serialization-and-input-queue.md) | Один активный ход в сессии, накопление фраз и единая входная очередь в основную модель | принято |
| [ADR-GW-002](gateway/002-light-workflows-and-push-queue.md) | Лёгкие сценарии стенда в `workflows/*.yml` (`workflow_engine/`), доставка в модель через push-очередь | принято |
| [ADR-GW-003](gateway/003-sandbox-and-isolated-apps.md) | Код в изолированной песочнице без секретов и веб-приложения с выдачей данных стенда только по явному гранту | принято |

### supervisor/

| Код | Решение | Статус |
|---|---|---|
| [ADR-SUP-001](supervisor/001-external-supervisor-and-cortex-recovery.md) | Внешний детерминированный Супервизор (`supervisor/`) передаёт упавший сервис в `helpless` для Cortex и сам снимает флаг после зелёного healthcheck | принято |

### voice/

| Код | Решение | Статус |
|---|---|---|
| [ADR-VOICE-001](voice/001-duplex-voice-layer-and-audio-hub.md) | Полнодуплексный голосовой слой, единый узел звука и файловая шина `data/voice/bus/` для ведущих | принято |
| [ADR-VOICE-002](voice/002-fast-voice-and-main-correction.md) | Быстрый голосовой ход за один вызов LLM с вычищенным промптом и последующей поправкой основной моделью | принято |
| [ADR-VOICE-003](voice/003-spoken-output-and-history.md) | Озвучка всего ответа за вычетом парных мета-тегов и запись в историю только прозвучавшей речи | принято |

### mcp/

| Код | Решение | Статус |
|---|---|---|
| [ADR-MCP-001](mcp/001-mcp-aggregator-and-stand-mcp.md) | Операции на клиентских ПК через MCP-агрегатор устройства, работа внешних shell-агентов через MCP стенда | принято |
