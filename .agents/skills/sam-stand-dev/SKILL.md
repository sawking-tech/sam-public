---
name: sam-stand-dev
description: Запуск, перезапуск, остановка и проверка локального стенда SAM (start_sam.ps1, порты, /health, lead-сессия, выбор LLM_SOURCE/LLM_ADAPTER, стек и .env переменные). Триггерить при подъёме или рестарте сервисов, смене провайдера LLM и настройке окружения.
disable-model-invocation: true
---

# Операционный ранбук локального стенда SAM

Разрабатывающий агент запускает сервисы и проверки автономно, не перекладывая команды на пользователя.

## Запуск и рестарт всего стенда

```bash
powershell -File start_sam.ps1
```

Поднимает по цепочке:
- Docker (MongoDB + Qdrant + n8n) -> синтез Silero `:10202` и эмбеддер `:10204` (`SAM-172`)
- MCP `:3000` -> `client_agent`, голос (`voice.layer.voice`: слух, озвучка, узел звука `:10210`)
- Gateway `:8000` (включая встроенные `/apps` и `/logs`) -> мост `voice.layer.bridge` (скрытый процесс, `logs/bridge.log`)
- вкладка `wt` с `claude` в папке SAM (`SAM-91`, `scripts/sam_lead.ps1`), только если `data/voice/bus/lead.alive` старше 5 с; флаг `-NoLead` её не открывает.

Ключи управления:
- без ключей (если уже запущено) — рестарт портов `8000`/`3000` и моста;
- `-Stop` — гасит вкладки-надзиратели и процессы компонентов, не трогая сессию Claude Code, тикер, супервизор и `lead.alive`; чужой процесс на `8000`/`3000` не убивается;
- одиночный ключ (`-Gateway`, `-Mcp`, `-Voice`, `-Client`, `-Cosy`) — гасит старый процесс выбранного компонента и поднимает заново.
- Логи компонентов пишутся в `logs/<компонент>.log` (`SAM_COMPONENT_TABS=1` включает отдельные вкладки терминала). Через 5 с после старта скрипт предупреждает красной строкой о дублирующихся процессах.

## Lead-сессия и тикер

Параметры lead-терминала задаются через `.env` или окружение: `SAM_LEAD_TERMINAL`, `SAM_LEAD_COMMAND`, `SAM_LEAD_ARGS`, `SAM_LEAD_PROMPT`.
Сессия с `SAM_LEAD_SESSION=1` получает хук `.claude/hooks/lead_brief.py` (раздел «Старт»):
- пульс сессии: `python -u scripts/lead_heartbeat.py` (в фоне), если `lead.alive` не обновляется;
- тикер: Monitor `python -u -m voice.layer.ticker`;
- супервизор: Monitor `tail -n 0 -F logs/supervisor.log` (`SAM-195`).

## Остановка

```bash
powershell -File start_sam.ps1 -Stop
```

## Быстрая проверка здоровья

```bash
curl http://localhost:8000/health   # {"status":"ok","main_model":"...","llm":"...","model":"...","components":{...}}
curl http://localhost:3000/health   # {"status":"ok","tools":N,"servers":[...]}
```

Критерии нормы: `/health` шлюза отдаёт `main_model` и `components`; MCP `tools/list` не пуст; на каждый компонент запущен один процесс.

## Выбор LLM-провайдера

Разные переменные:
- `LLM_SOURCE` выбирает поставщика (`gateway/llm_router.py`),
- `LLM_ADAPTER` выбирает транспорт к нему (`gateway/llm_client.py`).

```bash
# .env:
LLM_SOURCE=dashscope   # dashscope | gemini | lmstudio | anthropic | claude_code | zai | acp
LLM_SOURCE=            # пусто = авто (lmstudio -> gemini -> dashscope)
LLM_ADAPTER=openai     # openai (по умолчанию, AsyncOpenAI с нативными tools) | custom (+ syntax guard) | litellm | auto
```

После смены `.env` перезапустить стенд (`powershell -File start_sam.ps1` или `-Gateway`).

## Стек и ключевые переменные `.env`

- FastAPI + `AsyncOpenAI` + SQLite (по умолчанию) / MongoDB + Qdrant + `python-dotenv`
- Цепочка LLM по умолчанию: LM Studio (`127.0.0.1:1234`) -> Gemini Flash -> Qwen DashScope
- `mcp/mcp_aggregator.py` — объединение stdio MCP-серверов на один HTTP-порт `:3000`
- Эмбеддинги: `paraphrase-multilingual-MiniLM-L12-v2` (CPU, офлайн)

```bash
GEMINI_API_KEY=
ANTHROPIC_API_KEY=
DASHSCOPE_API_KEY=
LMSTUDIO_URL=http://127.0.0.1:1234
LMSTUDIO_MODEL=        # пусто = единственная загруженная модель; при нескольких загруженных LM Studio пропускается
LLM_TEXT_TOOLS=1       # 0 = только нативные tools
GOOGLE_API_KEY=
GOOGLE_CX=
MONGODB_URI=mongodb://localhost:27017
QDRANT_URL=http://localhost:6333
SAM_SERVER=http://localhost:8000
MCP_PORT=3000
```
