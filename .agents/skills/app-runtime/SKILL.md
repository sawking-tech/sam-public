---
name: app-runtime
description: Как я выбираю среду исполнения и минимальный Docker-образ для приложения или сервиса - когда хватает статики в браузере без контейнера, а какой базовый образ и multi-stage сборку брать для Python, Node, C#, Rust и Go. Вызывать при сборке Dockerfile, выборе базового образа или разделении статики и бэкенда.
---

# app-runtime

Среда исполнения выбирается по месту запуска кода, а не по размеру задачи. Лишний контейнер на простую HTML-страницу тратит 20–40 МБ RAM, а запуск произвольного скрипта на хосте без контейнера открывает доступ к `.env` и соседним файлам.

## 1. Три уровня изоляции: браузер, общий контейнер, свой контейнер

1. Браузерный CSP-sandbox без Docker (`runtime: "browser"` в `app_make`, без `command`) — **выбор по умолчанию** для большинства интерактивных приложений и артефактов (HTML, CSS, JS, SVG, Canvas, WASM). Не создаёт контейнеров и не тратит лишнюю RAM; браузер изолирует страницу через `Content-Security-Policy: sandbox allow-scripts allow-downloads` и `<iframe sandbox="allow-scripts allow-downloads">` без `allow-same-origin` (`origin = null`, без доступа к диску, сети наружу, cookies и соседним приложениям).

Возможности `runtime: "browser"` (закрывают калькуляторы, презентации, графики, трекеры, канбан, заметки, просмотрщики и конвертеры файлов без Docker):

| Возможность | Как работает в `runtime="browser"` | Ограничение |
|---|---|---|
| Ввод файлов и контента | `<input type="file">`, drag-and-drop, вставка из буфера (`FileReader`, `arrayBuffer`) — картинки, PDF, CSV, текст | Только файлы, выбранные пользователем |
| Генерация и скачивание файлов | `<a download href="blob:...">` (разрешено через `allow-downloads`) — CSV, JSON, PNG, SVG, PDF, Markdown, архивы | Инициируется в браузере без доступа к ФС |
| JSON-состояние | `GET`/`POST`/`PUT` на `sam-state.json` (живёт в `data/apps/<id>/data/state.json`) | До 1 МБ, переживает `app_update` |
| Универсальное хранилище файлов и бинарей | `GET`/`PUT`/`POST`/`DELETE` на `sam-data/<path>` и `GET sam-data/` (текст, JSON, PNG, PDF, бинари) | До 10 МБ на файл, 50 МБ на приложение, изолировано в `data/` |
| Настройки пользователя | Объявление `settings` в `app_make`, чтение из `sam-settings.json` | Меняются в панели `/apps` без правки кода |
| Графика и вычисления | Canvas 2D, SVG, WebGL, Web Workers, клиентский WASM | 0 контейнеров, мгновенный старт |

Перехожу на `runtime: "docker"` (уровни 2 и 3), только когда приложению реально нужен серверный процесс, серверные пакеты (Python/Node/C#/Rust/Go), фоновая работа или своя БД.
2. Общий контейнер-пул объединяет несколько лёгких некритичных утилит одного стека без личных данных и тяжёлых зависимостей. Они работают в одном изолированном контейнере (`--internal`, non-root, без секретов стенда): это экономит память, но приложения в пуле делят ресурсы и при сбое могут задеть соседа.
3. Выделенный контейнер (одно приложение — один минимальный образ) нужен сервисам со своими пакетами, личными данными, сторонним кодом или требованием не падать из-за соседей (ADR-021: свой минимальный `runtime`-образ, своя папка `/data`, отдельная внутренняя сеть).

Любой код, запускающий процесс на машине (уровни 2 и 3), работает только внутри контейнера — исключений для «мелкого скрипта на хосте» нет.

## 2. Таблица минимальных образов по стеку

Итоговый образ содержит только среду исполнения, без компилятора, пакетного менеджера, тестов и, где возможно, без shell. Базовые образы закрепляю по `@sha256` digest, чтобы перевыпуск тега не менял сборку незаметно.

| Стек | Стадия сборки (`builder`) | Итоговый образ (`runtime`) | Замечания |
|---|---|---|---|
| Браузерное (HTML/JS/SVG/WASM) | не требуется | `runtime="browser"` без Docker (CSP-sandbox + `sam-state.json`) | 0 контейнеров и 0 RAM; при внешнем деплое — `nginx:alpine` или `caddy:alpine` |
| Python-бэкенд | `python:3.12-slim` | `gcr.io/distroless/python3-debian12:nonroot` (~50 МБ) или `python:3.12-slim` (~130 МБ) | `slim` (glibc) ставит бинарные wheels без компиляции; `alpine` (musl) для Python избегаю |
| Python-аналитика в песочнице | — | `sam-sandbox:2` (`docker/Dockerfile.sandbox`) | общий слой с `matplotlib`, `numpy`, `pandas`, `duckdb` для офлайн-расчётов |
| Node / TypeScript | `node:22-slim` | `gcr.io/distroless/nodejs22-debian12:nonroot` или `node:22-alpine` (~130 МБ) | в `runtime` переношу только `dist/` и prod `node_modules` (`npm ci --omit=dev`) |
| C# (.NET) | `mcr.microsoft.com/dotnet/sdk:10.0` | `mcr.microsoft.com/dotnet/aspnet:10.0-noble-chiseled` (~100 МБ) или `runtime-deps:10.0-noble-chiseled` (~20 МБ для NativeAOT) | официальные образы Ubuntu Chiseled от Microsoft: non-root, без shell и `apt` |
| Rust | `rust:1-slim` | `scratch` (0 МБ при статической сборке `musl`) или `gcr.io/distroless/cc-debian12:nonroot` (~20 МБ под glibc) | `cargo build --release`, в `runtime` уходит один бинарник |
| Go | `golang:1.23-alpine` | `scratch` или `gcr.io/distroless/static-debian12:nonroot` (~2 МБ) | сборка с `CGO_ENABLED=0`, один статический бинарник |

## 3. Сборка без мусора: multi-stage и `.dockerignore`

1. До `docker build` заполняю `.dockerignore`: исключаю `tests/`, `docs/`, `.git/`, `.agents/`, `.claude/`, `logs/`, `data/`, `node_modules/`, `__pycache__/`, `.venv/` и `*.md`.
2. В multi-stage `Dockerfile` стадия `builder` компилирует код и ставит только prod-зависимости (без `pytest`, линтеров, `devDependencies` и тестовых проектов), а стадия `runtime` забирает через `COPY --from=builder` только готовые артефакты.
3. Контейнер запускается от non-root (`nonroot` в distroless/chiseled или `USER 1000`), корневая ФС монтируется read-only, запись разрешена только в `/tmp` и `/data`.

## 4. Проверка итогового образа

- В итоговом образе нет директорий `tests/`, `.git/`, кэшей пакетов и dev-зависимостей.
- Процесс запущен не от `root`.
- Для статического приложения контейнер не создаётся вовсе.
