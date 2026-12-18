# Дорожная карта

Выпущенные релизы, текущий шаг и запланированные шаги по порядку. Ось считает шаги, а не календарные даты: чем
длиннее полоса, тем крупнее шаг. Полосы, стоящие рядом, можно вести параллельно.

```mermaid
gantt
    dateFormat X
    axisFormat %s
    tickInterval 1second

    section Done
    v0.1 home agent, memory, MCP, background tasks                 :done, s1, 0, 1500ms
    v0.2 wake word, local Whisper STT, voice answers               :done, s2, after s1, 1500ms
    v0.3 character, persistent workers, facet RAG + archive        :done, s3, after s2, 1500ms
    v0.4 ADRs, token accounting, resilient LLM fallback            :done, s4, after s3, 1000ms
    v0.6 agent team with rights, fast+main voice, workflows        :done, s5, after s4, 3000ms
    v0.7 live Docker apps, warm sandbox, packages, tutoring        :done, s6, after s5, 3000ms
    v0.8 first public release, CI, auto-restart, harness layout    :done, s7, after s6, 2000ms

    section Now (0.9.0)
    Feature flags & JSON metadata (ADR-SYS-002)                    :done, s8, after s7, 1000ms
    Zero-Docker startup: SQLite WAL + file Qdrant (#15, ADR-SYS-001):done, s9, after s8, 2000ms
    Browser apps without Docker + SAMApp postMessage + sam-data    :done, s10, after s9, 1500ms
    Decoupled common/ + autonomous cortex/core & memory/ (#27)     :done, s11, after s10, 2000ms
    External supervisor/ + helpless auto-clear & repo tools (#34)  :done, s12, after s11, 1500ms

    section Next (1.0.0)
    Move from MCP to CLI tools & Google A2A agent protocol         :s13, after s12, 2500ms
    Network DB providers (PostgreSQL / Mongo) behind StorageBundle :s14, after s12, 1500ms
    Shared pool container runtime (app-runtime Level 2)            :s15, after s14, 1000ms
    Presence radar revival & multi-node stand                      :s16, after s13, 1500ms
```

Что принёс каждый релиз: [version.json](../version.json). Работа идёт в `dev`, проверенные изменения продвигаются
через `trunk` в выпуск `main`. Архитектурные решения зафиксированы в [ADR](adr/README.md).

## Релизы и горизонт

| Версия | Что меняется для SAM |
|---|---|
| `0.1`–`0.4` | Базовый домашний агент: голос (Whisper + синтез), память с фасетным поиском и архивом, фоновые воркеры, учёт токенов, цепочка запасных LLM и первые ADR. |
| `0.6` | Команда агентов с правами и пулом шагов, двухмодельный голос (`ADR-VOICE-002`), тысячи фоновых `workflows` без задержки речи, голосовой слой на файловой шине. |
| `0.7` | Живые приложения в изолированных контейнерах (`ADR-GW-003`), тёплая песочница с пакетами и сетью по запросу, панель `/apps`, личный слой `data/SAM.md`. |
| `0.8` | Первый публичный релиз: переработанная документация, единая раскладка правил/скиллов, CI с параллельными тестами, автоматический перезапуск упавших компонентов, радар на паузе. |
| `0.9` (текущая) | Единые фича-флаги (`config/features.json`), базовый self-hosted запуск без Docker (SQLite WAL + файловый Qdrant, `#15`), браузерные приложения `runtime="browser"` без контейнеров с `SAMApp` `postMessage`-мостом и `sam-data/`, чистый слой `common/`, автономный `cortex/` (`#27`), внешний Надзор `supervisor/` с автоснятием `helpless` (`ADR-SUP-001`) и встроенные `repo_*`-инструменты в Cortex. |
| `1.0` (следующая) | Уход от MCP-агрегатора в пользу прямых CLI-инструментов и протокола Google A2A (Agent-to-Agent) для межагентного взаимодействия; сетевые провайдеры хранилища (PostgreSQL / MongoDB) за `gateway/storage.py`; общий контейнер-пул для лёгких серверных утилит; многоузловой стенд и возвращение радара присутствия. |
