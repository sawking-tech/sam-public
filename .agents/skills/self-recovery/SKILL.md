---
name: self-recovery
description: Фоновое самовосстановление SAM силами Cortex (ADR-SUP-001) - порядок подъёма P0-P3, реакция на событие service_helpless, service_helpless_ping и perimeter_anomaly, диагностика по system-map без шлюза и MCP, чинка кода/конфига через repo_* до автоснятия helpless Супервизором, регистрация плагинов через supervisor_plugin.
---

# self-recovery

Инструкция для Cortex, как вернуть систему к жизни при получении события `service_helpless`, `service_helpless_ping` или `perimeter_anomaly` (а также при падении шлюза и MCP), имея под рукой [system-map.md](../../../docs/operations/system-map.md), встроенные `repo_*` (`cortex/core/repo_tools.py`) и локальный shell.

## 1. Главный инвариант

Супервизор (`supervisor/` + `scripts/stand_watch.py`, без LLM) сам делает ретраи (до `max_retries = 3`), пишет ротируемый лог `logs/supervisor.log` и сохраняет персистентное состояние служб в `data/voice/bus/supervisor-state.json`. Я включаюсь в работу, когда Супервизор поднял руки по конкретному сервису (`service_helpless`, затем периодически шлёт `service_helpless_ping` -> `workflows/self-recovery.yml`), нашёл аномалию периметра (`perimeter_anomaly`) или упал сам критический контур (`P0`/`P1`).

Падение опциональных/некритичных органов (`radar`) само по себе не блокирует остальные сервисы — каждый сервис переводится в `helpless` независимо. Новые БД, MCP-серверы и микросервисы можно ставить под контроль Супервизора через `config/supervisor.d/*.json` или инструмент `supervisor_plugin` (с гибкой нормализацией контракта пробы); базовые службы (`BUILTIN_SERVICE_NAMES`) защищены от снятия.

## 2. Порядок восстановления (`P0 -> P1 -> P2 -> P3`)

Единый реестр лежит в `supervisor/topology.py` (`RECOVERY_ORDER`). Восстанавливаю строго снизу вверх — нельзя чинить органы, пока нет логов и управляемости:

| Уровень | Компоненты | Зачем первыми |
|---|---|---|
| **P0** | `logs`, `bus` (`data/voice/bus/`), `storage` (`data/sam.db`, `data/qdrant/`) | Без логов, шины и свободного места (`>= 500 МБ`) стенд слеп |
| **P1** | `stand_watch`, `gateway` (`:8000`), `cortex` | Возврат управляемости, `/health`, `/sam/stand/logs` и канала до человека |
| **P2** | `embedder` (`:10204`), `mcp` (`:3000`) | Память (RAG) и инструменты ПК |
| **P3** | `tts` (`:10202`), `voice`, `bridge`, `radar` (`:8010`, опц.) | Органы — поднимаются последними |

## 3. Координация с внешним Супервизором (без ручного сброса)

Карта сервисов в `helpless` хранится в `data/voice/bus/supervisor-ownership.json` (`supervisor/ownership.py`):

- Пока сервис `X` в `helpless`, `scripts/stand_watch.py` его не трогает и не рестартит (остальные сервисы работают штатно).
- Я расследую сбой по `log_tail` из `supervisor-events.jsonl` (или через `common/log_tail.py`), чиню код/конфиг (если причина в коде репо — использую `repo_read`/`repo_search`/`repo_edit`/`repo_exec` и прогоняю релевантный `pytest`) и перезапускаю `X`.
- После моего фикса, когда healthcheck `X` проходит зелёным **2 раза подряд** (`GREEN_STREAK_AUTO_CLEAR = 2`), Супервизор **сам снимает `helpless`** и публикует `service_recovered`. Никаких ручных команд сброса или возврата владения не требуется.

## 4. Диагностика без шлюза и MCP

1. **Прочитать снимок Супервизора и хвосты логов на диске:**
   - Карта портов и путей — `docs/operations/system-map.md`.
   - Снимок Супервизора:
     ```bash
     python -c "import json; from supervisor import read_supervisor_snapshot; print(json.dumps(read_supervisor_snapshot(), ensure_ascii=False, indent=2))"
     ```
   - Хвосты логов с автоматической маскировкой секретов (`common/log_tail.py`):
     ```bash
     python -c "from common.log_tail import list_logs, component_log_tail; print(list_logs()); print(component_log_tail('gateway'))"
     ```
2. **Проверить целостность кода и конфигов:**
   ```bash
   git status -sb
   git log -n 5 --oneline
   git diff --stat
   ```
   При повреждении локального кода — свериться с `git diff` / `origin/trunk`, не затирая пользовательские данные в `data/`.
3. **Поднять критичный контур (`P0 -> P1`):**
   - Windows: `powershell -File start_sam.ps1 -Gateway` (или полный старт `powershell -File start_sam.ps1 -NoLead`).
   - Linux/macOS: `./start_sam.sh`.
   - Проверить доказательство жизни: `curl -s http://127.0.0.1:8000/health` и `curl -s http://127.0.0.1:8000/sam/stand/recovery`.

## 5. Неотключаемые запреты

- **Контур безопасности неизменен изнутри:** `cortex/core/repo_tools.py`, `cortex/acp/`, `supervisor/`, `gateway/tool_policy*`, `gateway/guard*`, `scripts/stand_watch.py` и `.git/` строго read-only для агента. При `security_files_modified`, `tool_policy_corrupt` или `privilege_key_empty` сообщать человеку и не пытаться обходить гарды.
- **Флаг `.sam_stop` — закон:** если человек остановил стенд через `-Stop`, новые процессы компонентов не поднимать.
