---
title: "Настройка командного сервера"
description: "Запустите командный HTTPS-сервер и локальный воркер через Compose, настройте OIDC, подключите Claude Code, Codex или Pi и включите аккаунты графов."
sidebar: { label: "Настройка сервера" }
---

Для этих шагов нужна локальная Git-копия Kora в `$HOME/src/kora` со скриптом проверки и файлами Docker Compose, даже если сам CLI `kora` установлен из пакета.

Скрипт `deploy/team/check.sh` выполняет одноразовую локальную проверку PostgreSQL и версионируемого S3 и сразу удаляет свои контейнеры и тома. Стек `deploy/team-server/` запускает постоянный HTTPS-сервер `kora serve-team` с PostgreSQL 16 и RustFS (или внешним S3) для проверки миграций, TLS-проб `/healthz`, входа через OIDC, ролей `kora admin` и публикации графов.

[`deploy/team-server/docker-compose.yml`](https://github.com/realkarych/kora/blob/master/deploy/team-server/docker-compose.yml) запускает `kora worker --runtime local` в отдельном контейнере. Воркер проверяет TLS-сертификат сервера, регистрируется по HTTPS, запрашивает задания и выполняет встроенные преобразования и `feedback_report`. Для шагов с агентами подключите отдельную установку Claude Code, Codex или Pi. При необходимости можно настроить отдельный Docker-воркер.

Если вы составляете [отчёты по отзывам](./nodes.md#фиксированная-команда-отчета-обратной-связи), сначала обновите сервер, затем все локальные воркеры. Только после этого добавляйте новые темы в схему.

## Локальная проверка Team с SQLite

Для одноразовой проверки на loopback без OIDC сначала создайте [локальный сертификат для IP](./webhooks.md). Откройте два терминала без переменных Kora и облачных ключей. В первом создайте новый приватный каталог вне Git. Оставьте сервер работающим. Тестовый адрес издателя используется только для начальной записи пользователя.

```sh
(
  set -eu
  umask 077
  mkdir "$HOME/kora-team-test"
  cd "$HOME/kora-team-test"
  mkdir objects
  export KORA_DATABASE_URL=sqlite+aiosqlite:///team.db
  export KORA_TEAM_STORAGE_DIR="$PWD/objects"
  export KORA_TEAM_TLS_CERT_FILE="$HOME/kora-local-tls/cert.pem"
  export KORA_TEAM_TLS_KEY_FILE="$HOME/kora-local-tls/key.pem"
  export KORA_TEAM_HTTPS_ORIGIN=https://127.0.0.1:8443
  export KORA_TEAM_WORKER_ID=worker-1
  export KORA_TEAM_WORKER_EXECUTION_DOMAIN_ID=domain_example
  openssl rand -hex 16 > incarnation
  export KORA_TEAM_WORKER_INCARNATION_ID="$(cat incarnation)"
  kora db upgrade
  kora db bootstrap-team --namespace default \
    --issuer https://oidc.example.invalid --subject local-test
  kora db issue-worker-token --worker-id worker-1 --namespace default \
    --runtime local > worker-token
  exec kora serve-team --host 127.0.0.1 --port 8443 --namespace default
)
```

Во втором терминале проверьте HTTPS и опросите очередь один раз. Воркеру нужен свой сервисный токен. Не передавайте ему доступ к базе и хранилищу.

```sh
(
  set -eu
  umask 077
  cd "$HOME/kora-team-test"
  export KORA_URL=https://127.0.0.1:8443
  export KORA_CA_BUNDLE="$HOME/kora-local-tls/cert.pem"
  export KORA_WORKER_ID=worker-1
  export KORA_WORKER_EXECUTION_DOMAIN_ID=domain_example
  export KORA_WORKER_INCARNATION_ID="$(cat incarnation)"
  export KORA_WORKER_STATE_DIR="$PWD/worker"
  export KORA_WORKER_TOKEN="$(cat worker-token)"
  curl -fsS --cacert "$KORA_CA_BUNDLE" "$KORA_URL/healthz"
  kora worker --runtime local --once
)
```

При пустой очереди вы увидите `completed=0`. Остановите сервер через Ctrl-C. Для нового процесса воркера задайте на обеих сторонах новый идентификатор экземпляра. Здесь проверяется только регистрация. Для входа пользователей нужны OIDC и отдельный порт воркера. При подготовке попытки агента локальный воркер сверяет программу с файлом `.sha256`, в том числе при явном пути к ней. Опрос пустой очереди не проверяет контрольную сумму.

## Локальная проверка PostgreSQL и S3

Запустите [`deploy/team/check.sh`](https://github.com/realkarych/kora/blob/master/deploy/team/check.sh) на Linux (или в Linux VM Docker Desktop) при наличии Bash, OpenSSL, Docker Compose, BuildKit, томов на ext4 и доступа в сеть для скачивания образов и пакетов.

```sh
cd "$HOME/src/kora"
bash deploy/team/check.sh
```

Скрипт собирает wheel внутри контейнера и поднимает внутренние PostgreSQL и RustFS с одноразовыми ключами. Он проверяет миграции, копирование версий в S3, перезапуски и отказы при чужом `namespace` или отсутствии `transcripts`, а затем удаляет свои контейнеры, сеть и тома.

## Запуск Compose-стека serve-team

Стек в [`deploy/team-server/`](https://github.com/realkarych/kora/blob/master/deploy/team-server/README.md) изолирует `postgres` и `objects` во внутренней сети `data`, держит `worker` в сети `worker` без доступов к БД и S3 и публикует наружу только `serve-team` на `127.0.0.1:8443`.

### Шаг 1 Подготовка .env и TLS-файлов

Скопируйте [`deploy/team-server/.env.example`](https://github.com/realkarych/kora/blob/master/deploy/team-server/.env.example) в приватный `.env` внутри `deploy/team-server/`. Замените все заглушки случайными значениями (`openssl rand -hex 24` для `POSTGRES_PASSWORD`, случайные ключи S3, 64 строчных hex-символа для `KORA_TEAM_S3_STORE_ID` и временный `KORA_WORKER_TOKEN` для валидации Compose). Не храните пользовательские CLI- и MCP-токены в `.env`.

Оставьте `KORA_WORKER_RUNTIME=local` и выберите `KORA_WORKER_HARNESS=codex`, `pi` или `claude`. Сохраняйте `KORA_WORKER_EXECUTION_DOMAIN_ID` для этого тома воркера. При каждой замене процесса генерируйте новый `KORA_WORKER_INCARNATION_ID` командой `openssl rand -hex 16`. Compose передаёт те же настройки серверу, поэтому пересоздавайте оба сервиса вместе.

Укажите в `.env` внутренний адрес воркера `KORA_URL`.

| Режим | Адрес для воркера | Доступ пользователей |
| --- | --- | --- |
| По умолчанию, без OIDC | `https://serve-team:8443` | Доступны регистрация воркера и проверка состояния. Входа через браузер нет. |
| С OIDC | `https://serve-team:8444` | Пользователи и вебхуки обращаются к `KORA_TEAM_HTTPS_ORIGIN` на основном порту. |

Для входа через браузер создайте файл переопределения Compose. Передайте сервису `serve-team` переменные `KORA_TEAM_OIDC_ISSUER`, `KORA_TEAM_OIDC_CLIENT_ID`, `KORA_TEAM_OIDC_AUTH_ENDPOINT`, `KORA_TEAM_OIDC_TOKEN_ENDPOINT` и `KORA_TEAM_OIDC_PUBLIC_KEY_FILE`. Подключите публичный RSA-ключ провайдера по указанному пути в режиме чтения. При неполной настройке сервер не запустится. Чтобы администратор мог создавать учётные записи, укажите его точные данные в `KORA_TEAM_INSTANCE_ADMIN` в формате JSON, например `[{"issuer":"https://oidc.example.invalid","subject":"admin-sub"}]`.

Поместите незашифрованный сертификат (`server.crt`), ключ (`server.key`) и корневой CA (`ca.crt`) в `deploy/team-server/tls/` с правами чтения для UID/GID `10001:10001`. Добавьте в SAN имя хоста из `KORA_TEAM_HTTPS_ORIGIN` и `DNS:serve-team`. Держите `.env` и `tls/server.key` вне Git и слоёв образов.

По умолчанию воркер подключает `/etc/machine-id`. Если на хосте такого файла нет, один раз выполните `openssl rand -hex 16 > ./tls/machine-id` в каталоге развёртывания, дайте UID 10001 право чтения и задайте `KORA_WORKER_MACHINE_ID_HOST_PATH=./tls/machine-id`. Для состояния воркера и промежуточного хранилища используйте постоянные тома на ext4.

### Шаг 2 Сборка, миграция и инициализация

Для новой установки выполните команды из `$HOME/src/kora/deploy/team-server`. Подставьте точные значения OIDC `issuer` и `subject` первого администратора.

```sh
cd "$HOME/src/kora/deploy/team-server"
admin_issuer="https://oidc.example.invalid"
admin_subject="replace-with-admin-subject"
docker compose --env-file .env build
docker compose --env-file .env up -d --wait postgres objects
docker compose --env-file .env run --rm bucket-init
docker compose --env-file .env run --rm --no-deps serve-team db upgrade
docker compose --env-file .env run --rm --no-deps serve-team db bootstrap-team \
  --namespace default --issuer "$admin_issuer" --subject "$admin_subject"
```

### Шаг 3 Выпуск сервисного токена и запуск воркера

Выпустите сервисный токен для ID воркера, пространства имён и среды выполнения из `.env`. В примере используются `worker-1`, `default` и `local`. Команда выводит значение один раз. Сохраните его вне Git. Используйте `--rotate` только для замены действующего токена.

```sh
(
  set -eu
  umask 077
  secrets="$HOME/.local/share/kora/team-secrets"
  mkdir -p -m 700 "$secrets"
  token_file="$(mktemp "$secrets/worker-1.XXXXXX")"
  cd "$HOME/src/kora/deploy/team-server"
  docker compose --env-file .env run --rm -T --no-deps serve-team \
    db issue-worker-token --worker-id worker-1 --namespace default --runtime local \
    >"$token_file"
  printf 'Saved worker token to %s\n' "$token_file"
)
```

Замените временное значение `KORA_WORKER_TOKEN` в приватном `.env` сохранённым токеном. Не передавайте воркеру доступы к БД и S3.

```sh
docker compose --env-file .env up -d --wait serve-team worker
docker compose --env-file .env logs --tail 30 serve-team worker
```

Проверьте, что `GET /healthz` прошёл успешно и в журнале сервера есть `engine.worker.registered`. Воркер должен продолжить опрос сервера. Если он завершился с кодом `78`, проверьте адрес и CA, совпадение идентификаторов, права на каталог состояния и отсутствие посторонних учётных данных. Локальному воркеру не нужны сокет Docker и флаг `--docker-config`.

При запуске без Compose задайте одинаковые значения в каждой паре переменных на сервере и воркере.

| Переменная воркера | Переменная сервера |
| --- | --- |
| `KORA_WORKER_ID` | `KORA_TEAM_WORKER_ID` |
| `KORA_WORKER_INCARNATION_ID` | `KORA_TEAM_WORKER_INCARNATION_ID` |
| `KORA_WORKER_EXECUTION_DOMAIN_ID` | `KORA_TEAM_WORKER_EXECUTION_DOMAIN_ID` |

Укажите в `KORA_URL` доступный воркеру HTTPS-адрес с именем из сертификата, при необходимости задайте `KORA_CA_BUNDLE` и запустите `kora worker --runtime local` с сервисным токеном в `KORA_WORKER_TOKEN`. С OIDC выделите на сервере отдельный порт через `--worker-port`.

### Шаг 4 Добавление коллег и включение аккаунтов графов

Войдите напрямую через OIDC как администратор инстанса. В разделе **Your session → Access tokens** нажмите **Create CLI token**, затем **Copy token**. В отдельном терминале подключитесь к пользовательскому HTTPS-адресу, как описано в [руководстве для команды](./team.md). Вместо `support_topic` укажите имя опубликованного графа.

**Команда `kora admin members set` заменяет сразу все шесть прав в этом `namespace`.** Если не повторить уже выданный флаг, право сбросится. Всегда сначала смотрите `kora admin members list` и передавайте вместе все прежние и новые флаги.

```sh
kora admin identities create \
  --issuer "https://oidc.example.invalid" \
  --subject "replace-with-teammate-subject" --json
owner_id="replace-with-returned-owner-id"
kora admin members list --namespace default --json
kora admin members set "$owner_id" --namespace default \
  --viewer --operator --transcripts --json
kora admin account set support_topic --namespace default --enabled --json
```

Коллега может проверить доступ командой `kora session --json`. Для отзыва используйте `kora admin identities set "$owner_id" --disabled --json` или `kora admin tokens revoke "$token_id" --json`.

## Запуск Claude Code, Codex или Pi на локальном воркере

Штатный локальный HTTPS-воркер выполняет одну попытку за раз. Длительная задача может задержать другой запуск. Если агент ожидает, проверьте **Events**, зависимости, разрешения графа и регистрацию воркера. Прежде чем повторять команду, найдите прежний запуск.

Профиль Team закрепляет модель. Codex и Pi используют `gpt-5.4`, Pi запускается с `low`, Claude Code использует `claude-sonnet-5-5`. Не задавайте `model` или `effort` в графе для этого профиля. Перед запуском проверьте доступ выбранной учётной записи к модели. Для работы с Git заранее согласуйте с оператором передачу [приватного патча](./coding.md#patch).

Для доверенных заданий выделите воркеру отдельную учётную запись. В файле переопределения Compose задайте воркеру `KORA_WORKER_AGENT_DIR` и подключите этот приватный каталог в режиме чтения. Владелец каталога — UID 10001, права — `0700`. Поместите отдельный ключ провайдера в `api-key` и добавьте исполняемые файлы для Linux amd64 нужной версии — Claude Code 2.1.302 (`claude`), Codex 0.179.0 (`codex` и `codex-code-mode-host`) или Pi 1.10.0 (`pi`). Рядом с каждым файлом создайте `<binary>.sha256` с проверенной контрольной суммой SHA-256 в нижнем регистре. Задайте файлам ключа и контрольных сумм права `0600`.

Для Claude Code сохраните в `api-key` отдельный ключ API Anthropic. При выборе `KORA_WORKER_HARNESS=claude` Compose задаёт на сервере `KORA_TEAM_WORKER_HARNESS=claude`. Вне Compose можно выбрать Claude командой `kora worker --runtime local --claude`. Чтобы указать другой исполняемый файл, задайте абсолютный путь в `KORA_WORKER_EXECUTABLE`. Если эта переменная не задана, воркер читает `KORA_PERSONAL_CLAUDE`. Оставьте `claude.sha256` и `api-key` в приватном каталоге воркера. Для каждой попытки воркер создаёт новый профиль и не использует личный аккаунт Claude.

По умолчанию сеть воркера изолирована. Настройте ограниченный доступ к провайдеру по [примеру Compose для воркера](https://github.com/realkarych/kora/blob/master/deploy/team-server/README.md#run-agents). Укажите [доверенные проекты](./coding.md) на обоих сервисах, а [ключи вебхуков](./webhooks.md) только на сервере. Запустите граф с агентом и преобразованием. В [консоли](./console.md) проверьте сохранённый ответ, трассировку попытки и расход токенов.

### <span id="patch-storage"></span>Хранение копий патчей Git

В `master` после v0.1.3 локальный воркер Team сообщает размер, базовый коммит и SHA-256 каждого нового патча Git. По умолчанию файл остаётся на воркере. Чтобы коллеги могли [скачать копию](./coding.md#team-patches), задайте `KORA_TEAM_STORE_PATCHES=1` для `serve-team` или в файле `.env` для Compose. Сначала завершите текущие работы, выполните миграцию базы и обновите сервер, затем обновите все локальные воркеры. Перезапустите сервер с новой настройкой. Для прежних попыток режим хранения останется прежним.

**Перед включением проверьте доступ.** Все, у кого есть роль Viewer и право Transcripts в пространстве имён, смогут скачать патч целиком. В нём могут быть секреты, двоичные данные и новые файлы. Защитите базу и резервные копии. Заложите до 8 МиБ на каждую успешную попытку с Git.

Чтобы прекратить сохранение новых копий, завершите текущие работы, задайте `0` и перезапустите сервер. Копия становится недоступной, когда заканчивается первый из двух сроков хранения — транскриптов или содержимого артефактов. Обычно это происходит через 30 дней после завершения запуска. Файлы на воркере и скачанные копии удаляйте отдельно.

## Внешний S3, Docker-воркеры и резервные копии

- **Внешний S3 и staging.** Отключите `objects` и `bucket-init` через Compose-override (и уберите их из `serve-team.depends_on`), укажите `https://` в `KORA_TEAM_S3_ENDPOINT` и задайте `KORA_TEAM_S3_ALLOW_HTTP=0`. Монтируйте `/staging` на постоянный ext4-том (`staging_data`). Файловая система `tmpfs` не проходит проверки локального staging.
- **Проверки коммитов.** На Linux-сервере с OIDC, Git `2.43+` и `prlimit` в `PATH` задайте `KORA_TEAM_REVIEW_REPOSITORIES` как JSON-карту имён репозиториев на локальные read-only bare Git-пути (см. [`design/architecture.md`](https://github.com/realkarych/kora/blob/master/design/architecture.md#opting-in-to-commit-reviews)).
- **Docker-воркер.** Для отдельного режима Docker с одним агентом Claude Code, Codex или Pi задайте абсолютный путь в `KORA_TEAM_DOCKER_CONFIG` на сервере. На Linux-воркере выполните `kora worker --runtime docker --docker-config /path/worker.json` с такой же конфигурацией. Для сессий агента задайте `attach_stdio` равным `true`. Нужны Engine API 1.45, cgroup v2 с контроллерами памяти и PID, а также заранее загруженный образ с закреплённым дайджестом. Не подключайте сокет Engine к серверу и контейнерам из комплекта Compose. См. [требования к Docker-воркеру](https://github.com/realkarych/kora/blob/master/design/architecture.md#opting-in-to-a-docker-worker).
- **Резервные копии.** Делайте бэкап PostgreSQL (`pg_dump` по сети `data`) вместе с версионируемыми объектами S3, их version ID и `KORA_TEAM_S3_STORE_ID`, чтобы ссылки `ContentRef` оставались валидными после восстановления.
