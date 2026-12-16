# Карта системы SAM (для автономного Cortex и аварийного восстановления)

Компактный справочник рядом с `cortex/` (ADR-030): где лежат модули, как проверить стенд и как поднять упавшее.

## Слои и пакеты (стрелки зависимостей вниз)

| Пакет | Назначение | Зависимости |
|---|---|---|
| `common/` | Чистый leaf-слой: `env`, `cli_base`, `access`, `privilege_key`, `secret_mask`, `app_tools`, `bus_health`, `speech_meta`, `cli_utils`, `log_tail` | нет |
| `cortex/core/` | Доменное ядро агента: `agent_loop`, `working_board` (`WorkingBoard`), `task_compaction`, `llm_client`, `llm_router`, `tool_policy`, `provider_transform`, `guard_patterns` | `common/` |
| `cortex/acp/` | Автономный ACP-агент (`python -m cortex.acp`): сессии, каналы, права | `common/`, `cortex/core/` |
| `cortex/supervisor/` | Базовый восстановительный харнес (`python -m cortex.supervisor [--once|--deadman|--reset-halt]`): FSM, `topology.py` (P0..P3), `ownership.py` (`helpless`/блэкхол), `recovery_agent.py`, `BreakGlassLease`, tamper-evident аудит | `common/`, `cortex/core/`, `memory/` |
| `memory/` | Автономный слой памяти и контекста: `ContextJournal` (Checkpoint+WAL), `ContextThreadRepo` + `memory/repos/`, `ContextBuilder` (под KV-кэш), `segments` (`t`/`b`/`a`), `associations` (система ассоциаций с мягкой деградацией) | `common/`, `cortex/core/` |
| `gateway/` | Тонкий HTTP/WS-фасад (`:8000`), шина-клей `EventBus`, приложения (`/apps`), планировщик `workflows` | `common/`, `cortex/`, `memory/` |
| `voice/` | Слух, синтез Silero/Cosy, узел звука (`:10210`), мост к шлюзу | `common/` |
| `mcp/` | Агрегатор MCP (`:3000`) и серверы инструментов ПК | `common/` |
| `radar/` | Радар присутствия (`:8010`, на паузе, включается `SAM_RADAR=1`) | `common/` |

## Точки проверки и запуска

- **Полный старт / рестарт:** `powershell -File start_sam.ps1` (Linux/macOS: `./start_sam.sh`), остановка: `-Stop`.
- **Точечный рестарт компонента:** `powershell -File start_sam.ps1 -Gateway | -Mcp | -Voice | -Bridge | -Tts | -Embedder`.
- **Health checks и борда:**
  - Шлюз: `http://127.0.0.1:8000/health` (`sqlite`, `qdrant`, `mcp`, `cortex`, `stand_watch`)
  - Логи и состояние восстановления: `GET /sam/stand/logs`, `GET /sam/stand/logs/{name}?lines=80`, `GET /sam/stand/recovery`
  - MCP: `http://127.0.0.1:3000/health`
  - Эмбеддер: `http://127.0.0.1:10204/health`
- **Единая шина стенда (`data/voice/bus/`):** `voice.health`, `bridge.health`, `stand_watch.health`, `cortex_supervisor.health`, `supervisor-events.jsonl`, `control-ownership.json`, `recovery.lease.json`, `recovery-state.json`, `recovery-audit.jsonl`, `cortex-short-memory.jsonl`, `cortex-inbox.jsonl`.
- **Порядок восстановления (`cortex/supervisor/topology.py`):** `P0` (`logs`, `bus`, `storage`) -> `P1` (`stand_watch`, `gateway`, `cortex`) -> `P2` (`embedder`, `mcp`) -> `P3` (`tts`, `voice`, `bridge`, `radar`).
- **Скилл восстановления:** `.agents/skills/self-recovery/SKILL.md`.
- **Логи:** `logs/<компонент>.log`, `logs/stand_watch.log`.
- **Данные (вне git):** `data/sam.db` (SQLite WAL), `data/qdrant/`, `data/apps/`, `data/secrets/privilege.key`, `data/SAM.md`.

## Протокол аварийного восстановления (`break-glass`, ADR-030)

1. Диагностика: проверить `git status`, `git log -n 5`, `logs/*.log`, `data/voice/bus/*.health` и целостность `gateway/tool_policy.json`.
2. Если локальное дерево повреждено — сверить с `git diff` / `origin/trunk` (или внешним репозиторием).
3. Поднять критичный контур до возврата штатного канала связи с человеком (`gateway` + `stand_watch` + `voice`/`mcp`).
4. Снять `BreakGlassLease` сразу после возврата связи и подготовить отчёт (`git diff` + причина + сделанные шаги) для планового аудита человеком.
