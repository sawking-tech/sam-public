---
name: release
description: Выпуск версии SAM - проверка условий, чеклист version.json и документации, перемотка main := trunk через promote.yml, тег v<version> и GitHub Release. Применять только когда Володя говорит выпустить или зарелизить; перемотка main в trunk = релиз.
disable-model-invocation: true
---

# Релиз SAM

**Мерж в `main` = релиз.** Что пришло в `main`, получает неизменяемый тег `v<version>` (ruleset `release-tags-are-immutable`) и GitHub Release с заметками из `version.json`. Перемотка `main` - только этим скиллом и только по команде Володи. Все проверки ниже - ДО тега.

Схема веток и версий (`dev` - буфер, `trunk` - линия истины, `main` - последний выпуск):

| Где | Версия | Заметки |
|---|---|---|
| `main` | последний выпуск (`X.Y.0`) | запись версии |
| `trunk` / `dev` | следующий минор с меткой (`X.Y.0-rc`) | одна запись `-rc`, каждое видимое изменение дописывает в неё пункт |
| выпуск | снять метку `-rc` в `trunk`, перемотка `main := trunk` | запись переименовывается в `X.Y.0` |
| хотфикс, линию можно выпускать | фикс в `dev`, ff в `trunk`, выпуск | в запись линии |
| хотфикс, линию выпускать нельзя | фикс в `main`, патч `X.Y.1`, выпуск, затем `main` -> `trunk` (`reconcile`) | своя запись патча |

Минор при выпуске растёт ровно на один; патч - только хотфикс. Версии с меткой `-rc` не публикуются.

## 0. Условия выпуска - проверить до начала

- [ ] **CI зелёный на tip `trunk`.** Проверка: `gh run list --branch trunk --limit 1 --json workflowName,conclusion`.
- [ ] **Ссылки документации целы:** `python scripts/check_docs_links.py` выходит с кодом 0.
- [ ] **Пачка закончена:** в `trunk` нет начатого и недоделанного, пункты плана выпуска закрыты.
- [ ] **Чеклист раздела 1 пройден целиком** до запуска `promote.yml`.

## 1. Чеклист текстов и метаданных - ДО тега

- [ ] **`version.json`:** `"version"` без `-rc`, строго выше последнего тега `v*`; запись `releaseNotes["X.Y.0"]` существует; `headline` и `highlights` не пустые на английском и в `ru` с тем же числом пунктов.
  Проверка:
  ```bash
  jq -r .version version.json
  jq '.releaseNotes["X.Y.0"] | {en_headline: (.headline != ""), ru_headline: (.ru.headline != ""), en: (.highlights|length), ru: (.ru.highlights|length)}' version.json
  bash scripts/release-notes.sh X.Y.0
  ```
- [ ] **Заметки к выпуску** сверены с `git log v<прошлая>..trunk` (или с прошлым коммитом `main`), вычитаны через `text-edit` + `text-edit-work`, согласованы с Володей до коммита.
- [ ] **`README.md` и `docs/`** отражают всё новое в релизе; устаревших версий или битых ссылок нет.

## 2. Подготовка и выпуск

1. Коммит снятия `-rc` и финализации `version.json` проходит обычный путь `/ship`: ветка от `dev` -> PR в `dev` -> зелёный CI -> `promote.yml` в `dev` -> `promote.yml` в `trunk`.
2. Релиз - fast-forward `trunk` в `main` через `promote.yml`:
   - вручную: `gh workflow run promote.yml -f source=trunk -f target=main`
   - или PR `trunk -> main` с меткой `release` (страница PR хранит ревью релиза).
3. `promote.yml` проверяет `version.json`, прогоняет `scripts/wait-for-checks.sh`, перематывает `main := trunk` и запускает `release.yml`.
4. `release.yml` ставит тег `v<version>` и создаёт GitHub Release с текстом `scripts/release-notes.sh <version>`.

## 3. Проверка после публикации и открытие следующего цикла

- [ ] Тег `v<version>` указывает на tip `main`: `git fetch --tags && git rev-parse v<version> origin/main`.
- [ ] GitHub Release `v<version>` создан, текст заметок совпадает с `version.json`: `gh release view v<version>`.
- [ ] На `dev` -> `trunk` открыт следующий цикл: `"version": "X.(Y+1).0-rc"` и пустая заготовка `releaseNotes["X.(Y+1).0-rc"]` (en + ru).

## Если что-то пошло не так

- Тег поставлен не на тот коммит: переместить его нельзя (ruleset `release-tags-are-immutable`) - только следующий номер. Защита от этого - чеклист раздела 1 ДО тега.
- `main` перемотан, а `release.yml` упал: перезапустить `gh workflow run release.yml -f ref=main -f publish=true` - скрипт идемпотентен, существующий тег и релиз не дублирует.

## Заметки к выпуску: формат и принципы

`releaseNotes` в `version.json` - единственный источник текста для GitHub Release. Это не аудит и не `git log`.

- Только существенное - то, ради чего меняется номер версии.
- Каждый пункт - одна фраза о пользе для пользователя: что теперь есть или работает, без деталей реализации (имён классов, внутренних функций).
- `headline` - главное в версии одной фразой.
- Рядом с английскими `headline` и `highlights` - русские в `ru` с тем же числом пунктов.
