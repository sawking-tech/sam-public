---
name: ship
description: Путь кода в trunk через буферный dev - ветка, PR ради CI, fast-forward в dev, сверка подписи и проверок, откат брака, второй fast-forward в trunk. Применять перед любым мержем в dev и trunk.
disable-model-invocation: true
---

# Код попадает в `dev`, потом в `trunk`

**`trunk` - линия истины.** В неё пишет только `promote.yml`, fast-forward'ом: коммит приходит таким, каким был, с подписью и прогонами CI.

**`dev` - буфер.** Историю выше `trunk` можно переписать; ошибка здесь стоит ветки, не линии: `dev` чинится откатом или пересозданием от `trunk`.

## Шаги

1. **Ветка от `dev`**: `git checkout dev && git pull --ff-only && git checkout -b <тип>/<тема>`.
2. **Коммиты подписаны**: `git cat-file commit <sha> | grep -ci '^gpgsig'` даёт 1. `%G?` в CI врёт: без keyring и `allowedSignersFile` ssh-подпись читается как `N`.
3. **Ветка на верхушке `dev`**: `git rebase dev` пересоздаёт коммиты своим ключом, подписи остаются. `git merge dev` не использовать - merge-коммит нарушит `required_linear_history`.
4. **Пуш и PR в `dev`** ради CI: `on: pull_request` запускает обязательные проверки (`Что правит PR`, `Тесты`, `Ссылки в документации`). При создании PR обязательно заполнять метаданные, зеркальные связанному issue: `--assignee '@me'`, `--label` (область и приоритет), `--milestone` и `Closes #<N>` в теле (в PowerShell многострочное тело передавать через `@' ... '@`).
5. **Дождаться зелёного**: `gh pr checks <N>` или `bash scripts/wait-for-checks.sh sawking-tech/sam-public dev <ветка>`.
6. **Первый ff, в `dev`**: `gh workflow run promote.yml -f source=<ветка> -f target=dev`. Прямой push в `dev` не пройдёт: требуются проверки и PR.
7. **Сверить `dev`**: подпись головы на месте, `git log --oneline origin/dev..<ветка>` пуст, прогон не красный.
   **Красное - брак**: `git push --force-with-lease origin <нужный-коммит>:refs/heads/dev`, новая ветка, новый PR, новый promote. Причина брака записывается в PR.
8. **Второй ff, в `trunk`**: `gh workflow run promote.yml -f source=dev -f target=trunk`. Только после шага 7.
9. **Сверить `trunk` так же.**
10. **Убрать ветку** на remote сразу: `gh api -X DELETE repos/sawking-tech/sam-public/git/refs/heads/<ветка>`, затем `git remote prune origin`.

## Почему не `gh pr merge`

Fast-forward среди стратегий GitHub нет. `required_linear_history` запрещает merge-коммит, squash отключён, остаётся rebase - и он пересоздаёт коммиты без подписи и без привязки к пройденному CI. Поэтому перенос идёт через `promote.yml` fast-forward'ом.

## Барьер ff

Push с `GITHUB_TOKEN` не проходит через защиту ветки, поэтому `promote.yml` сам проверяет head до перемещения через `scripts/wait-for-checks.sh`: красная проверка, не запустившаяся обязательная проверка или голова без подписи (`gpgsig`) останавливают перемещение.

## Брак в буфере

`dev` может уйти вперёд `trunk` на несколько коммитов, и плохой PR лежит верхними. Красная проверка на коммите значит, что снимается **весь последний неправильный PR**, а не отдельный коммит:

```bash
git push --force-with-lease origin <коммит перед первым коммитом того PR>:refs/heads/dev
```

У `dev` нет `non_fast_forward`, переписывать разрешено. Дальше - заново ветка, PR, promote до зелёного.

Пересоздавать `dev` от `trunk` целиком - когда ветка разошлась так, что разбирать дороже. Так как `dev` - ветка по умолчанию, сначала временно переключить default branch на `trunk`, удалить и создать `dev` от `trunk`, затем вернуть default на `dev`.
