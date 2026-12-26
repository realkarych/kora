---
title: "Работа в командной установке Kora"
description: "Вход на командный HTTPS-сервер Kora с OIDC, запрос ролей в пространстве имён, запуск опубликованных графов и ревью в Inbox."
sidebar: { label: "Работа в команде" }
---

Это руководство рассчитано на работу с уже запущенным HTTPS-сервером Kora, где настроены OIDC, учётные записи пользователей и аккаунты графов. Если вы сами поднимаете Compose-стек из репозитория, начните с [Настройки сервера](./team-setup.md), потому что тот стек стартует без OIDC и без рабочего раннера агентов.

## Вход и запрос ролей

Откройте HTTPS-адрес командной консоли и нажмите **Sign in with OIDC**. После входа страница **Your session** покажет все пространства имён с ролью **Viewer** и флаг **Transcripts** (`Yes` или `No`). Браузерная OIDC-сессия истекает через 15 минут без продления.

Если таблица **Namespaces** пуста, отправьте администратору точные `issuer` и регистрозависимый `subject` своей OIDC-учётки (email не даёт прав). После выдачи прав нажмите **Refresh access**.

Роли назначаются отдельно для каждого `namespace` и не включают друг друга.

| Право | Что разрешает |
| --- | --- |
| **Viewer** | Просмотр опубликованных графов, списка запусков, событий, стоимости и метаданных артефактов |
| **Operator** | Запуск и отмена графов, управление расписаниями и вебхуками (нужен включённый аккаунт графа) |
| **Editor** | Публикация версий (`kora deploy`), смена версии по умолчанию (`kora set-default`) и отправка кандидатов |
| **Transcripts** | Чтение сохранённых входов, результатов, трассировок попыток и предпросмотра артефактов (вместе с **Viewer**) |
| **Approve** | Ответы на запросы **Inbox** и **Commit reviews** (вместе с **Viewer** и **Transcripts**) |
| **Admin** | Управление участниками `namespace` и аккаунтами графов (создание новых учёток требует прав администратора инстанса) |

Чтобы запускать графы и читать их ответы, запросите сразу **Viewer**, **Operator** и **Transcripts** в нужном `namespace`.

## Подключение CLI командным токеном

Из прямой браузерной OIDC-сессии можно выпустить токен на 8 часов для CLI или MCP запросом `POST /api/v1/auth/tokens` (с телом `{"purpose":"cli"}` или `{"purpose":"mcp"}`, сессионными cookie и заголовком `X-CSRF-Token`, совпадающим с `__Host-kora_csrf`). Отдельной кнопки выпуска токенов в консоли пока нет. Отозвать токен можно через `DELETE /api/v1/auth/tokens/{token_id}`.

В интерактивной оболочке `zsh` или `bash` задайте HTTPS-адрес команды (плюс `KORA_CA_BUNDLE` для приватного CA) и введите `KORA_TOKEN` без вывода на экран, чтобы секрет не попал в историю команд.

```sh
export KORA_URL="https://kora.team.example"
export KORA_NAMESPACE="default"
printf 'KORA_TOKEN: '
IFS= read -rs KORA_TOKEN
printf '\n'
export KORA_TOKEN
kora session
```

В выводе появятся имя вашей учётки и каждое доступное пространство имён с флагом `transcripts=yes` или `transcripts=no`. Держите личные токены вне логов и общих конфигов.

## Запуск графа и история по цели

В консоли выберите **Graphs** рядом со своим `namespace`, откройте граф, проверьте версию и **Published input schema**, заполните JSON-параметры и нажмите **Start run**. Из CLI сначала проверьте схему, затем закрепите версию при запуске.

```sh
kora launchable-graphs support_topic --json
gv_id="gv_01J00000000000000000000001"
kora trigger support_topic --graph-version "$gv_id" \
  --idempotency-key ticket-123 \
  --param 'message="My parcel arrived three days late."' \
  --json
```

На вкладке **Runs** в командном режиме также видны **Target** и **Graph service account**. Нажмите на ключ цели (или выполните `kora runs --target "$target_key"`), чтобы увидеть все запуски по этой цели.

## Ревью в Inbox и Commit reviews

Когда запуск ждёт `node.human_input` (срок ожидания один час), откройте **Inbox** на **Your session** (или **Review in Inbox** на странице запуска). Проверьте вопрос, сохранённый JSON, **Run usage** и **Versions and SHA-256 digests**, затем нажмите **Approve and finish** или **Reject**. В CLI посмотрите очередь, откройте элемент ради поля `revision` и отправьте решение.

```sh
kora inbox --namespace default --json
item_id="replace-with-item-id"
kora inbox "$item_id" --namespace default --json
rev_sha="replace-with-revision-from-item"
kora respond "$item_id" --namespace default \
  --revision "$rev_sha" --decision approve --comments "Verified against source." --json
```

Если оператор сервера подключил локальные bare Git-репозитории, на **Your session** появится **Commit reviews**. Фильтруйте запросы по **Pending**, **Approved**, **Rejected**, **Expired** и **Invalidated**, сверьте **Original bound commit**, **Last observed head**, изменённые пути и `bound_digests` через **Open run history (new tab)**, затем нажмите **Approve commit** или **Reject** (в CLI `kora bound-inbox` и `kora bound-respond`). Если ветка сдвинулась до одобрения, Kora аннулирует запрос с причиной `candidate_moved` и отклоняет одобрение с кодом `409 API006`.

Одобрение в **Inbox** или **Commit reviews** завершает только шаг проверки в Kora. Оно не отправляет код в репозиторий, не создаёт PR и не вливает ветку.

## Ограничения командного режима

- Без права **Transcripts** команды `kora result`, `kora inputs`, `kora trace` и предпросмотр артефактов возвращают `403 API005`. Роль **Viewer** по-прежнему видит список запусков, события, расход и хеши артефактов.
- Командные графы работают под включённым аккаунтом графа и не получают вашу OIDC-сессию. В текущем командном профиле графы работают без инструментов и без ключей записи в Git.
- На защищённом графе прямой `kora deploy` с новым промптом и прямой `kora set-default` возвращают `403`. Используйте `kora stage-candidate` из [Релизов и отката](./releases.md).
