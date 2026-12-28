---
title: "Справочник CLI"
description: "Карта команд kora, приоритет переменных окружения, общие флаги, форматы вывода и коды выхода."
sidebar: { label: "Справочник CLI" }
---

Проверьте версию Kora командой `kora --version`, а полный список флагов любой команды или подгруппы смотрите через `--help` (`kora --help`, `kora eval --help`, `kora admin members --help`).

## Переменные окружения и приоритет

| Переменная | Поведение |
| --- | --- |
| `KORA_URL`, `KORA_TOKEN` | Адрес API и токен CLI для пользовательских команд. Любое из двух значений имеет приоритет над `KORA_STATE_DIR`. При неполной паре CLI завершается с кодом `78`. У воркера и MCP свои токены. |
| `KORA_STATE_DIR` | Каталог локального сервиса (по умолчанию `$HOME/.local/share/kora/personal`), когда `KORA_URL` и `KORA_TOKEN` не заданы. |
| `KORA_NAMESPACE` | Пространство имён без флага `--namespace` (в локальном режиме по умолчанию `default`). |
| `KORA_CA_BUNDLE` | Путь к файлу сертификатов вашего удостоверяющего центра для HTTPS (`SSL_CERT_FILE` игнорируется). В локальном режиме не задавайте. |
| `KORA_PERSONAL_CLAUDE`, `KORA_PERSONAL_CODEX`, `KORA_PERSONAL_PI` | Пути к доверенным программам для одного или нескольких клиентов Personal. Воркеры Team используют отдельно закреплённые программы и ключи провайдеров. |
| `KORA_WORKTREES_DIR` | Абсолютный путь к рабочим деревьям и патчам Personal. По умолчанию `$KORA_STATE_DIR/worktrees`. |
| `KORA_PERSONAL_JUDGE` | Задайте `1` при запуске, чтобы использовать основной клиент для [оценки](./compare.md). По умолчанию `0`. |
| `KORA_BROWSER` | Имя доверенного браузера или абсолютный путь к нему для [open](./console.md). |
| `KORA_REPOSITORIES` | В Personal укажите [пути к доверенным проектам](./coding.md) через `:` или `,` (имя каталога и HEAD при запуске) или JSON с `path`, `rev` и необязательным `mcp`. |
| `KORA_MCP_TOKEN` | Отдельный токен для `kora mcp`. В управляемом персональном режиме оставьте переменную незаданной. |
| `KORA_TEAM_REPOSITORIES` | Коммиты доверенных проектов и разрешения MCP на сервере. На локальном воркере добавьте абсолютный `path` к репозиторию. Если переменная не задана, оба процесса читают `KORA_REPOSITORIES`. |
| `KORA_TEAM_WEBHOOK_SECRETS` | Абсолютный путь к приватному [каталогу ключей подписи](./webhooks.md) на командном сервере с OIDC. Для персонального HTTPS-сервера используется `KORA_API_WEBHOOK_SECRETS`. |
| `KORA_WORKER_TOKEN`, `KORA_WORKER_ID`, `KORA_WORKER_INCARNATION_ID`, `KORA_WORKER_EXECUTION_DOMAIN_ID` | Сервисный токен и идентификаторы воркера. Три ID должны совпадать со значениями `KORA_TEAM_WORKER_*` на сервере. |
| `KORA_WORKER_RUNTIME`, `KORA_WORKER_STATE_DIR` | По умолчанию используется `local`. Укажите абсолютный путь к приватному каталогу состояния воркера. По умолчанию это `~/.kora-team-worker`, в Compose — `/worker/state`. |
| `KORA_WORKER_HARNESS`, `KORA_WORKER_AGENT_DIR` | Выберите тот же клиент `codex`, `pi` или `claude`, что и в `KORA_TEAM_WORKER_HARNESS`. Укажите приватный каталог воркера с проверенными исполняемыми файлами и ключом провайдера. |
| `KORA_WORKER_EXECUTABLE` | Абсолютный путь к исполняемому файлу агента на локальном воркере. Если клиент не задан, `KORA_PERSONAL_CLAUDE` выбирает Claude Code и задаёт запасной путь. Храните контрольную сумму и ключ провайдера в `KORA_WORKER_AGENT_DIR`. |
| `KORA_TEAM_DOCKER_CONFIG` | Необязательный абсолютный путь к копии настроек Docker-воркера на сервере. |

Для [работы в команде](./team.md) войдите напрямую через OIDC. В разделе **Your session → Access tokens** выберите **Create CLI token** или **Create MCP token**. Скопируйте значение сразу. Токен действует 8 часов. Для отзыва найдите токен по ID в списке активных и нажмите **Revoke → Confirm revocation**.

О выборе сервиса, ручном запуске `kora api` и правах на каталоги читайте в разделе [Настройки и состояние](./settings.md).

## Форматы вывода и коды выхода

Большинство команд API и чтения по умолчанию печатают компактный текст и поддерживают `--json` для точного JSON-ответа API или структурированной ошибки (`{"error": {"code": ..., "message": ..., "details": ...}}`) в stdout. Для `kora compile` обязателен `--format json`. Команды запуска процессов и сессий (`open`, `api`, `serve-team`, `worker`, `mcp`, `conformance`, `db`) не имеют флага `--json`.

| Код выхода | Значение |
| --- | --- |
| `0` | Успешное выполнение (`kora eval compare` тоже возвращает `0` при регрессиях, проверяйте через `jq -e`). |
| `1` | Ошибка API или валидации, `preflight` с `installation.valid=false`, неудачная проверка `doctor --personal` (в том числе после `down`), тайм-аут ожидания (`CLT002`) или сбой запуска при `--wait`. |
| `2` | Ошибка аргументов, неверный ID, пропущенный обязательный флаг или повтор одиночного флага. |
| `70` | Внутренняя ошибка компилятора. |
| `78` | Ошибка конфигурации, небезопасные права каталога состояния или отказ запуска сервиса либо воркера. |
| `130` | Прерывание по Ctrl-C (`run` и `trigger --wait` с `--json` печатают принятую квитанцию в stdout). |

При `--json` ошибки аргументов (2) и конфигурации (78) тоже дают объект `error` в stdout. При несовместимости `preflight` печатает отчёт. В обоих режимах вывода код равен 0 при `installation.valid=true` и 1 при `false`. Причину смотрите в `installation.errors`. В скриптах проверяйте код выхода и само поле. В версии 0.1.2 несовместимый граф мог дать код 0.

```sh
kora preflight graph.py --json > preflight.json &&
  jq -e '.installation.valid == true' preflight.json
```

## Общие флаги

- `--param 'KEY=JSON'` передаёт один JSON-литерал (`run`, `trigger`, `schedule set`). Повторяйте для каждого ключа и берите строки в двойные кавычки внутри одинарных.
- `--idempotency-key KEY` необязателен. По умолчанию `run` и `trigger` запрашивают новый запуск. Ключ полезен для [повтора запроса из скрипта](./runs.md#повтор-запроса-из-скрипта). У `demo --run` есть встроенный ключ. Укажите новый, чтобы повторить демо с новым вызовом модели.
- `--graph-version gv_ID` закрепляет версию в `trigger`, `launchable-graphs`, `set-default` и `schedule set`.
- `--state-dir PATH` выбирает локальный каталог состояния в `setup`, `up`, `down`, `demo`, `run`, `preflight`, `deploy`, `runs`, `runs resolve`, `runs signal`, `actions`, `poll`, `extensions`, `secrets`, `set-default`, `launchable-graphs`, `trigger`, `events`, `trace`, `result`, `open` и `doctor --personal`. Остальные команды читают `KORA_STATE_DIR`. Команда `eval review` также находит каталог Personal по умолчанию.
- `--wait` и `--timeout SECONDS` задают ожидание от `1` до `600` секунд (по умолчанию `120`) в `trigger` и `result` (`run` и `demo --run` ждут всегда и принимают `--timeout`).
- `--limit N` и `--cursor TOKEN` листают списки (`1`–`100`) и `kora trace` (`--limit` принимает `1`–`50` только для `--view turns`). Передавая `next_cursor`, сохраняйте те же фильтры, `--attempt`, `--view` и `--limit`.

## Карта команд

### Локальный сервис и сессия

Подробности в [Установке](./install.md), [Веб-консоли](./console.md), [Командной работе](./team.md) и [Настройках](./settings.md).

| Команда | Назначение |
| --- | --- |
| `kora setup` | Проверка Claude Code, Codex или Pi и запуск локального сервиса на свободном порту или подключение к работающему (`--claude`, `--codex`, `--pi`, `--port`, `--state-dir`, `--json`) |
| `kora install-agent claude\|codex\|pi` | Загрузка и проверка Claude Code `2.1.302`, Codex `0.179.0` или Pi `1.10.0` на Apple silicon (`--json`) |
| `kora demo` | Просмотр без сети. `--run` запускает или использует действующий Personal и отправляет четыре сообщения. Порядок поиска — Codex, Claude Code, Pi. Можно явно указать `--claude`, `--codex PATH` или `--pi`. Клиент работающего сервиса должен совпадать с выбранным. Для нового запуска задайте `--idempotency-key`. |
| `kora update` | Проверка GitHub Releases по запросу и подсказка по обновлению без изменения файлов (`--json`) |
| `kora up` | Запуск локального сервиса или подключение к уже работающему (`--claude`, `--codex`, `--pi`, `--port`, `--state-dir`, `--json`) |
| `kora down` | Остановка локального сервиса с сохранением БД и токенов (`--state-dir`, `--json`) |
| `kora open [RUN_ID] [--browser NAME] [--no-open]` | Открыть консоль или запуск либо вывести только приватную ссылку входа (`--namespace`, `--state-dir`) |
| `kora session` | Текущий владелец и доступные пространства имён (`--cursor`, `--json`) |
| `kora api` | Запуск локального SQLite API в терминале (`--port`) |

### Разработка графов и релизы

Подробности в [разметке обращений](./first-graph.md) и [Релизах](./releases.md).

| Команда | Назначение |
| --- | --- |
| `kora compile PATH --format json` | Статическая компиляция локального Python-графа в JSON IR |
| `kora preflight PATH` | Проверить граф, права на запуск и данные об исполнителе без публикации (`--state-dir`, `--json`) |
| `kora deploy PATH` | Публикация Python, JSON или YAML и возврат `gv_` (`--state-dir`, `--json`) |
| `kora launchable-graphs [GRAPH]` | Список версий по умолчанию или просмотр схемы и `--topology` |
| `kora set-default GRAPH` | Смена версии по умолчанию (`--graph-version`, `--expected-graph-version`) |
| `kora candidates GRAPH` | Статус защиты и пробные кандидаты командного графа |
| `kora stage-candidate PATH` | Регистрация пробного промпта (`--expected-revision`) на защищённом графе |

### Запуски и диагностика

Подробности в [Запусках, стоимости и трассировках](./runs.md).

| Команда | Назначение |
| --- | --- |
| `kora run PATH` | Компиляция, публикация, запуск и ожидание результата (`--param`, `--idempotency-key`, `--timeout`, `--state-dir`) |
| `kora trigger GRAPH` | Запуск опубликованного графа (`--graph-version`, `--param`, `--idempotency-key`, `--wait`, `--timeout`) |
| `kora runs` | Список запусков пространства имён (`--graph`, `--status`, `--target`, `--since`, `--until`, `--state-dir`) |
| `kora events RUN_ID` | Страница событий запуска, узлов и попыток (`--limit`, `--cursor`, `--state-dir`) |
| `kora result RUN_ID` | Сохранённый JSON-ответ успешного запуска (`--wait`, `--timeout`, `--state-dir`) |
| `kora inputs RUN_ID` | Предпросмотр входов до 16 KiB и глубины 32 |
| `kora trace RUN_ID` | Трассировка попытки (`--attempt`, `--view outline\|prompt\|validation\|raw_output\|turns`, `--cursor`, `--limit`, `--max-bytes`) |
| `kora cost RUN_ID` | Счётчики токенов и расход по всем попыткам, включая сбои |
| `kora artifacts RUN_ID` | Список метаданных опубликованных артефактов запуска |
| `kora artifact ARTIFACT_ID` | Метаданные, хеши и ограниченный JSON-предпросмотр артефакта |
| `kora lineage ARTIFACT_ID` | Связи артефакта в направлении `--direction upstream` или `downstream` |
| `kora actions RUN_ID` | Статус внешних действий и пробных публикаций. Для поиска квитанции укажите `--lookup DIGEST --receipt` |
| `kora runs resolve RUN_ID` | [Закрыть прерванную попытку](./runs.md) через `--retry` или `--fail` с необязательными `--revision` и `--attempt` |
| `kora runs signal RUN_ID NODE EVENT` | Возобновить ожидание с JSON из stdin |
| `kora poll GRAPH VERSION SENDER` | Принять один `PollItem` из stdin |
| `kora extensions install VERSION NODE FILE` | Установить [локальный модуль](./extensions.md). Для удаления используйте `remove VERSION NODE` |
| `kora secrets set VERSION NODE ALIAS` | Прочитать один секрет из stdin. Для удаления используйте `remove VERSION NODE ALIAS` |
| `kora cancel RUN_ID` | Предпросмотр (`--preview`) и подтверждение (`--revision`, `--reason`) отмены |

### Автоматизация и сравнение

Подробности в [Расписаниях](./automation.md), [Вебхуках](./webhooks.md) и [Сравнении](./compare.md).

| Команда | Назначение |
| --- | --- |
| `kora schedule set\|show\|pause\|resume GRAPH` | Управление еженедельным расписанием (`--graph-version`, `--day`, `--time`, `--timezone`, `--param`) |
| `kora webhook set\|show\|pause\|resume GRAPH TRIGGER_NAME` | Управление привязкой подписанного HTTPS-вебхука в персональном и командном режимах |
| `kora eval compare GRAPH` | Сравнение сохранённых запусков двух версий по JSON со stdin |
| `kora eval review RUN_ID` | Прочитать разбор запуска или передать [команду оценки](./compare.md) в JSON через stdin с `--action` |
| `kora eval reports\|action GRAPH` | Просмотр (`--plan`) и действия по записанным командным оценкам |
| `kora experiment show\|action GRAPH` | Просмотр (`--labels`) и действия в записанной очереди эксперимента |

### Командные проверки, администрирование и эксплуатация

Подробности в [Настройке команды](./team-setup.md), [Интеграциях](./integrations.md) и [Устранении неполадок](./troubleshoot.md).

| Команда | Назначение |
| --- | --- |
| `kora inbox [ITEM]` / `kora respond ITEM` | Список, просмотр и решение по вопросам Inbox (`--revision`, `--decision`, `--comments`) |
| `kora bound-inbox [ITEM]` / `kora bound-respond ITEM` | Список (`--status`), просмотр и решение по проверкам коммитов |
| `kora admin identities create\|set` | Создание и переключение OIDC-учёток (`--issuer`, `--subject`, `--enabled/--disabled`) |
| `kora admin members list\|set\|remove` | Управление ролями пространства имён (`--viewer`, `--operator`, `--editor`, `--admin`, `--transcripts`, `--approve`) |
| `kora admin account show\|set` / `tokens revoke` | Управление сервисными аккаунтами графов (`--enabled/--disabled`) и отзыв токенов |
| `kora db upgrade` / `bootstrap-team` / `issue-worker-token` | Миграции БД, первичная настройка владельца и выпуск токенов воркера (`--rotate`) |
| `kora serve-team` | Запуск командного HTTPS API (`--host`, `--port`, `--worker-port`, `--namespace`) |
| `kora worker --runtime local` | Регистрация по HTTPS с проверкой сертификата, выполнение встроенных команд и шагов агента. Флаг `--claude` выбирает Claude Code с отдельным ключом Anthropic. Флаг `--once` ограничивает запуск одним опросом. |
| `kora worker --runtime docker --docker-config PATH` | Запуск отдельного Docker-воркера на Linux с согласованными настройками сервера |
| `kora mcp --server authoring\|operating` | Локальные stdio MCP-серверы Kora (`--url`) |
| `kora plugins list` / `kora doctor` / `kora conformance` | Список провайдеров (`--schema`), проверка локальной установки (`--personal`, `--state-dir`, `--claude`, `--codex`, `--pi`) или local-runner (`--state-root`) и тесты соответствия |

[Воркер из комплекта Compose](./team-setup.md) работает в режиме `local` внутри контейнера. Передайте ему HTTPS-адрес для воркеров, сервисный токен и сертификат CA. При наличии доступа к БД или S3 через переменные окружения воркер откажется запускаться. Исключите из его окружения `KORA_DATABASE_URL`, `KORA_TEAM_S3_ACCESS_KEY_ID`, `KORA_TEAM_S3_SECRET_ACCESS_KEY`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` и `AWS_SESSION_TOKEN`.
