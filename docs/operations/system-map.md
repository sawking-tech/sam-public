# Карта системы SAM

Справочник компонентов стенда, портов, логов и шины на диске. Порядок приоритетов при подъёме (`P0 -> P3`) закреплён в `supervisor/topology.py`.

| Слой | Компонент | Что это / где запускается | Порт / файл | Лог |
|---|---|---|---|---|
| **P0** | Логи | Каталог журналов | `logs/` | — |
| **P0** | Шина стенда | Здоровье служб, `supervisor-ownership.json`, `supervisor-events.jsonl` | `data/voice/bus/` | — |
| **P0** | Хранилище | SQLite WAL и файловый Qdrant (по умолчанию) | `data/sam.db`, `data/qdrant/` | — |
| **P1** | Внешний Супервизор | Детерминированный поллинг и ретраи (`scripts/stand_watch.py`) | `data/voice/bus/stand_watch.health` | `logs/stand_watch.log` |
| **P1** | Шлюз | HTTP/WS API, `/health`, `/sam/stand/recovery`, UI (`/monitor`, `/logs`, `/apps`) | `:8000` (`gateway.main`) | `logs/gateway.log` |
| **P1** | Cortex | Автономное агентное ядро за протоколом ACP | `python -m cortex.acp` | `logs/gateway.log` / stderr |
| **P2** | Эмбеддер | Локальный векторный сервис поиска | `:10204` (`gateway.embedder_service`) | `logs/embedder.log` |
| **P2** | MCP агрегатор | Инструменты ПК для ведущего и воркеров | `:3000` (`mcp/mcp_aggregator.py`) | `logs/mcp.log` |
| **P3** | Silero TTS | Локальный синтез речи | `tcp://127.0.0.1:10202` | `logs/tts_silero.log` |
| **P3** | Голос и мост | Полнодуплексный слух/речь (`voice.layer.voice`, `voice.layer.bridge`) | `tcp://127.0.0.1:10210` | `logs/voice.log`, `logs/bridge.log` |
| **P3** | Радар | Присутствие дома (опционально) | `:8010` (`radar.presence_service`) | `logs/radar.log` |

## Быстрая диагностика без HTTP и MCP

1. Чтение состояния Супервизора на диске:
   `python -c "import json; from supervisor import read_supervisor_snapshot; print(json.dumps(read_supervisor_snapshot(), ensure_ascii=False, indent=2))"`
2. Хвосты логов с маскировкой секретов (`common/log_tail.py`):
   `python -c "from common.log_tail import list_logs, component_log_tail; print(list_logs()); print(component_log_tail('gateway', lines=60))"`
3. Статус рабочего дерева: `git status -sb` и `git diff --stat`.
4. Ручной подъём стенда: `powershell -File start_sam.ps1 -NoLead` (Windows) или `./start_sam.sh` (Linux/macOS).
