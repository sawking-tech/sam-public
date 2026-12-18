# Зоны мозга

Разбирая, как устроен мозг, я увидел неплохую организацию: у каждой функции своё место и свои связи с другими.
Часть этих идей я заимствую из природы для раскладки модулей SAM и их зависимостей.

```mermaid
flowchart LR
    subgraph SAM["SAM"]
        IN["голос, чат, событие,<br/>радар"]
        GATE["условие вызова модели,<br/>фильтр адресата"]
        PUSH["очередь push:<br/>важность и порядок"]
        RAG["память: Mongo + Qdrant"]
        LLM["модель: сменная,<br/>за ACP или в шлюзе"]
        WF["workflow и надзор:<br/>без модели"]
        HANDS["MCP, инструменты,<br/>голос"]
    end
    IN --> GATE --> PUSH --> LLM
    RAG <--> LLM
    LLM --> HANDS
    WF --> HANDS
```

`senses` — органы чувств, `voice` — слух и речь, `cortex` — рассуждение, `memory` и `dream` — память и работа в
паузах.

- модель приходит в ход без своей истории, контекст собирает SAM ([ADR-CORTEX-001](adr/cortex/001-agent-system-behind-acp.md));
- условие вызова, важность и очередь решают, что дойдёт до модели ([ADR-GW-002](adr/gateway/002-light-workflows-and-push-queue.md));
- проверка, перезапуск и расписание обходятся без вызова модели;
- тяжёлая работа с памятью идёт в паузах ([ADR-MEM-002](adr/memory/002-history-compression-and-pauses.md)).

Устройство — [structure](architecture/structure.md), решения — [ADR](adr/README.md).
