# Исполнение живых приложений: единый протокол и рантаймы

Живое приложение в SAM описывается одним контрактом (`gateway/apps.py`) и может исполняться в одном из двух
рантаймов — `browser` или `docker`. Разделение убирает два Docker-контейнера для клиентских интерфейсов и артефактов
при сохранении симметричной изоляции по умолчанию.

Пользовательское описание, настройки и ручки — в [features/execution/apps.md](../../features/execution/apps.md).
Причины контейнерной изоляции — [ADR-016](../../adr/016-sandbox-container-per-run.md) и
[ADR-021](../../adr/021-internal-services-isolated-web-apps.md).

## C4-схема: контейнеры и границы изоляции

```mermaid
flowchart LR
    User["Пользователь (браузер)"] -->|"/apps/&lt;slug&gt; (каркас)"| GW["Gateway (FastAPI, :8000)"]
    User -->|"/apps/&lt;slug&gt;/ (фрейм, CSP sandbox)"| GW

    subgraph Disk["data/apps/&lt;id&gt;/ (вне git)"]
        Manifest["app.json (манифест, runtime)"]
        Src["src/ (код приложения)"]
        Data["data/ (данные, state.json, файлы)"]
        Settings["settings.json (настройки)"]
    end

    GW -->|"читает"| Manifest
    GW -->|"sam-settings.json"| Settings

    subgraph BrowserRT["runtime: browser (0 контейнеров)"]
        BrowserCSP["CSP: sandbox allow-scripts allow-downloads;\nconnect-src 'self'"]
        DataCSP["sam-data/* -> CSP: sandbox; default-src 'none'\n+ attachment для активных MIME"]
    end

    subgraph DockerRT["runtime: docker (2 контейнера)"]
        Edge["sam-app-edge-&lt;id&gt;\n(127.0.0.1:host_port)"]
        AppC["sam-app-&lt;id&gt;\n(--internal /28, non-root, RO rootfs)"]
        Edge -->|"внутренняя сеть"| AppC
    end

    GW -->|"runtime=browser: статика (GET/HEAD)"| Src
    GW -->|"same-origin /sam/apps/&lt;slug&gt;/state|data (postMessage)"| Data
    GW -.->|"заголовки изоляции"| BrowserCSP
    GW -.->|"анти-XSS заголовки"| DataCSP
    GW -->|"runtime=docker: HTTP proxy"| Edge
    AppC -->|"mount /work"| Src
    AppC -->|"mount /data"| Data
```

## Инварианты единого протокола

Следующие свойства выполняются для любого приложения независимо от `runtime`:

1. **Раскладка на диске (`data/apps/<id>/`):** манифест `app.json` и настройки `settings.json` лежат уровнем выше
   `src/` и недоступны коду приложения. Папка `data/` хранит `state.json` и пользовательские файлы в `data/files/`
   отдельно, переживает `app_update` / `rebuild` и удаляется только вместе с приложением.
2. **Постоянный адрес:** `slug` строится транслитом из имени (`anyascii`, до 40 знаков; `apps`, `monitor`, `radar`
   зарезервированы) и не меняется после создания. Страница открывается в каркасе по `/apps/<slug>` и во фрейме по
   `/apps/<slug>/`.
3. **Симметричная сетевая изоляция по умолчанию:** выход во внешнюю сеть закрыт в обоих рантаймах (`connect-src 'self'`
   в `browser`, `--internal` в `docker`). Внешний доступ выдаётся только отдельно и явно.
4. **Отсутствие доступа к шлюзу и соседям:** у страницы во фрейме нет `allow-same-origin` (непрозрачный origin,
   закрыты cookie, `localStorage` и прямой `fetch` к API шлюза), а контейнеры `docker` стоят в разных подсетях `/28`.
   Браузерное приложение работает с настройками и данными через `postMessage`-мост `SAMApp` (`app-client.js` ->
   `app_view.html` -> same-origin `/sam/apps/<slug>/settings|state|data`).
5. **Сериализация мутаций:** создание приложения идёт под `_CREATE_LOCK`, операции над одним приложением (`update`,
   `rebuild`, `start`, `stop`, `delete`) и запись в `data/` — под `apps.app_lock(m.id)` с проверкой `app.json` и
   атомарной заменой через `data/.tmp/`.

## Сравнение рантаймов (`runtime` в `app.json`)

| Свойство | `runtime: "browser"` (по умолчанию без `command`) | `runtime: "docker"` (с `command`) |
|---|---|---|
| Место исполнения | Браузер клиента (HTML, CSS, JS, SVG, Canvas, WASM) | Контейнеры `sam-app-<id>` и `sam-app-edge-<id>` |
| Docker и порты | Не требуются (`host_port: 0`, работает при `dep:docker=false`) | 2 контейнера, порт `127.0.0.1` из `SAM_APPS_PORT_BASE`, подсеть `/28` |
| Сетевая изоляция | `CSP: sandbox allow-scripts allow-downloads; default-src 'self' ...; connect-src 'self'` | Внутренняя сеть `sam-app-net-<id>` с `--internal` |
| Хранилище (`data/`) | `SAMApp.state` (`data/state.json`, JSON до 1 МБ) и `SAMApp.data` (`data/files/<path>`, 10 МБ на файл, 50 МБ на приложение) через `postMessage` -> `/sam/apps/<slug>/` | Монтирование `data/` в `/data` |
| Защита данных от XSS | `GET` файлов отдаётся с `CSP: sandbox; default-src 'none'`, `nosniff`, allowlist inline-MIME и RFC 5987 `Content-Disposition: attachment` для остальных | Управляется приложением внутри прокси с `SANDBOX_CSP` |
| Ввод и скачивание файлов | `<input type="file">`, drag-and-drop, буфер обмена; `blob:` через `allow-downloads` | HTTP через прокси шлюза |
| Ручки для SAM (`app_call`) | Нет | По `tools` в манифесте или OpenAPI приложения |
| Граница выбора | Нет серверного процесса, серверных пакетов и своей БД | Нужен серверный процесс, пакеты Python/Node/C#/Rust/Go, фон или своя БД |

## Ключевые файлы и проверки

- `gateway/apps.py` — `Manifest`, валидация `runtime`, выбор порта, жизненный цикл и `browser_file`.
- `gateway/app_state.py` — `sam-state.json` и `sam-data/<path>`, квоты, проверка path traversal, атомарная запись под `app_lock`.
- `gateway/app_view.py`, `gateway/static/app_view.html` — каркас `/apps/<slug>` и атрибут `sandbox` фрейма.
- `gateway/main.py` — маршрутизация `/apps/<slug>/...`, CSP-заголовки и анти-XSS защита `sam-data/`.
- Тесты: `tests/test_browser_apps.py`, `tests/test_apps.py`, `tests/test_app_view.py`, `tests/test_app_settings.py`.
