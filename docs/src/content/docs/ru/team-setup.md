---
title: "Настройка командного сервера"
description: "Локальная проверка PostgreSQL и S3, запуск Compose-стека serve-team и безопасная настройка прав через kora admin."
sidebar: { label: "Настройка сервера" }
---

Для этих шагов нужна локальная Git-копия Kora в `$HOME/src/kora` со скриптом проверки и файлами Docker Compose, даже если сам CLI `kora` установлен из пакета.

Скрипт `deploy/team/check.sh` выполняет одноразовую локальную проверку PostgreSQL и версионируемого S3 и сразу удаляет свои контейнеры и тома. Стек `deploy/team-server/` запускает постоянный HTTPS-сервер `kora serve-team` с PostgreSQL 16 и RustFS (или внешним S3) для проверки миграций, TLS-проб `/healthz`, входа через OIDC, ролей `kora admin` и публикации графов.

Контейнер `worker` из этого Compose-файла не выполняет командные запуски. Команда `kora worker` стартует только с парой `--runtime docker` и `--docker-config /path/to/worker.json`. В `deploy/team-server/docker-compose.yml` передаётся `--runtime local` без `--docker-config` и без сокета Docker, поэтому контейнер проверяет настройки HTTPS и выходит с кодом `78` (`worker_runtime_unavailable`). Стандартный `kora serve-team` также принимает только локальные привязки воркера и не имеет флага CLI для запуска живых агентов Codex/Pi или создания PR в Git.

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

Без OIDC поменяйте `KORA_URL` на `https://serve-team:8443`. Укажите точную OIDC-учётку первого администратора в `KORA_TEAM_INSTANCE_ADMIN` в формате JSON (`[{"issuer":"https://oidc.example.invalid","subject":"admin-sub"}]`).

Поместите незашифрованный сертификат (`server.crt`), ключ (`server.key`) и корневой CA (`ca.crt`) в `deploy/team-server/tls/` с правами чтения для UID/GID `10001:10001`. Добавьте в SAN имя хоста из `KORA_TEAM_HTTPS_ORIGIN` и `DNS:serve-team`. Держите `.env` и `tls/server.key` вне Git и слоёв образов.

### Шаг 2 Сборка, миграция, инициализация и старт

Выполните команды из `$HOME/src/kora/deploy/team-server`, подставив OIDC `issuer` и `subject` первого администратора. Для проверки одного API выпускать токен воркера не требуется.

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
docker compose --env-file .env up -d --wait serve-team
```

Убедитесь, что `serve-team` прошёл HTTPS-проверку `GET /healthz` (`{"status":"ok"}`). Без OIDC маршруты `/` и `/console/session` возвращают `404`. Чтобы включить вход в браузере, добавьте Compose-override со всеми пятью переменными OIDC (`KORA_TEAM_OIDC_ISSUER`, `KORA_TEAM_OIDC_CLIENT_ID`, `KORA_TEAM_OIDC_AUTH_ENDPOINT`, `KORA_TEAM_OIDC_TOKEN_ENDPOINT`, `KORA_TEAM_OIDC_PUBLIC_KEY_FILE`) и смонтируйте публичный RSA-ключ в режиме read-only. Неполный набор OIDC заблокирует запуск.

### Шаг 3 Добавление коллег и включение аккаунтов графов

Войдите через OIDC под администратором инстанса, выпустите CLI-токен через `POST /api/v1/auth/tokens` и загрузите `KORA_TOKEN` в оболочку без сохранения в истории команд, как показано в [Работе в команде](./team.md).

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

## Выпуск токена воркера вне Git

Выполняйте `db issue-worker-token` только при подключении отдельного воркера. Сохраняйте токен в приватный каталог вне Git-репозитория с `umask 077` до перенаправления вывода. Не добавляйте `--rotate`, если не собираетесь менять действующий токен воркера, потому что команда печатает токен один раз.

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

Передайте сохранённое значение в переменную `KORA_WORKER_TOKEN` воркера и не добавляйте файл в Git.

## Внешний S3, Docker-воркеры и бэкапы

- **Внешний S3 и staging.** Отключите `objects` и `bucket-init` через Compose-override (и уберите их из `serve-team.depends_on`), укажите `https://` в `KORA_TEAM_S3_ENDPOINT` и задайте `KORA_TEAM_S3_ALLOW_HTTP=0`. Монтируйте `/staging` на постоянный ext4-том (`staging_data`). Файловая система `tmpfs` не проходит проверки локального staging.
- **Проверки коммитов.** На Linux-сервере с OIDC, Git `2.43+` и `prlimit` в `PATH` задайте `KORA_TEAM_REVIEW_REPOSITORIES` как JSON-карту имён репозиториев на локальные read-only bare Git-пути (см. [`design/architecture.md`](https://github.com/realkarych/kora/blob/master/design/architecture.md#opting-in-to-commit-reviews)).
- **Настройка Docker-воркера.** Запуск `kora worker --runtime docker --docker-config /path/worker.json` требует Linux с Docker Engine API 1.45, cgroup v2 (`memory` и `pids`), предзагруженный образ по SHA-256 и согласованную привязку на сервере. `kora worker` откажется запускаться, если в окружении есть `KORA_DATABASE_URL`, `KORA_TEAM_S3_ACCESS_KEY_ID`, `KORA_TEAM_S3_SECRET_ACCESS_KEY`, `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` или `AWS_SESSION_TOKEN`. См. [`design/architecture.md`](https://github.com/realkarych/kora/blob/master/design/architecture.md#opting-in-to-a-docker-worker).
- **Резервные копии.** Делайте бэкап PostgreSQL (`pg_dump` по сети `data`) вместе с версионируемыми объектами S3, их version ID и `KORA_TEAM_S3_STORE_ID`, чтобы ссылки `ContentRef` оставались валидными после восстановления.
