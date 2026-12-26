---
title: "Настройки, состояние и обновления"
description: "Порядок выбора сервиса в CLI, отдельные каталоги состояния, ручной запуск kora api и обновление базы SQLite на месте."
sidebar: { label: "Настройки и состояние" }
---

Если `kora run` работает, а `kora runs` ругается на отсутствие `KORA_URL`, дело в порядке поиска настроек. Автоматически к `$HOME/.local/share/kora/personal` подключаются только `up`, `run` и `down`. Остальным командам нужны `KORA_STATE_DIR`, `--state-dir` или пара `KORA_URL` и `KORA_TOKEN`.

## Как команды выбирают сервис

Kora проверяет настройки подключения в таком порядке.

1. Если заданы и `KORA_URL`, и `KORA_TOKEN`, они перекрывают `KORA_STATE_DIR` и каталог по умолчанию. При работе с `kora up` оставляйте обе переменные пустыми.
2. Иначе `--state-dir` или `KORA_STATE_DIR` выбирает управляемый локальный каталог и ставит `default` в качестве `namespace`.
3. Без `KORA_STATE_DIR` каталог `$HOME/.local/share/kora/personal` подхватывают только `kora up`, `kora run` и `kora down`.

Экспортируйте `KORA_STATE_DIR` один раз в оболочке перед командами чтения и управления вроде `kora runs`, `kora cost`, `kora cancel` или `kora schedule`.

```sh
export KORA_STATE_DIR="$HOME/.local/share/kora/personal"
```

Флаг `--state-dir` принимают `up`, `down`, `run`, `deploy`, `set-default`, `launchable-graphs`, `trigger`, `events`, `trace`, `result` и `open`. Команды без `--state-dir` (`runs`, `cost`, `inputs`, `artifacts`, `artifact`, `lineage`, `cancel`, `session`, `schedule`, `webhook`, `eval compare`) требуют `KORA_STATE_DIR` или пару `KORA_URL` и `KORA_TOKEN`.

## Несколько каталогов состояния и порты

`kora up` запускает или переиспользует фоновый локальный сервис на `127.0.0.1` (по умолчанию порт `8000`, либо `--port 0` для свободного порта). По умолчанию используется Codex (`codex` из `PATH` или абсолютный путь к обычному файлу через `--codex` или `KORA_PERSONAL_CODEX`). Для Pi передайте `--pi` (путь по умолчанию `$HOME/.local/share/kora/pi/1.10.0/pi`) или `KORA_PERSONAL_PI`. Если указать оба селектора сразу, команда выйдет с кодом `78`.

Чтобы запускать Codex и Pi параллельно или отделить тестовые прогоны от основной истории, задайте отдельные `--state-dir` и `--port`.

```sh
kora up --pi --state-dir "$HOME/.local/share/kora/pi-personal" --port 8001
```

Проверьте, что в stdout выведены порт `8001` и новый каталог. Чтобы сменить harness в одном каталоге, сначала остановите сервис командой `kora down`.

Kora требует, чтобы каталог состояния принадлежал вашему пользователю и имел права `0700` на папки и `0600` на файлы. Внутри лежат `.kora-data` (база `kora.db` и папка `artifacts`), файл `credentials` (однократно выданные `KORA_TOKEN` и `KORA_MCP_TOKEN`), лог `service.log` (очищается при следующем `kora up`) и файл `runtime.json` с PID, портом и harness пока сервис работает.

Держите каталоги состояния вне Git-репозиториев и папок агентов. В CLI-терминале используйте `KORA_TOKEN`, в локальные MCP-клиенты передавайте только `KORA_MCP_TOKEN` и не смешивайте персональные логины ChatGPT (`~/.codex`, `~/.pi/agent/auth.json`) с командными API-ключами.

## Ручной запуск kora api

Запускайте `kora api` напрямую, когда нужен процесс на переднем плане, отключение консоли через `KORA_API_CONSOLE=0`, HTTPS на `127.0.0.1` или [локальные вебхуки](./webhooks.md).

Выполните этот блок в скобках в интерактивном терминале с управлением заданиями, чтобы `exec` сделал `kora api` лидером группы процессов (`PID = PGID`). Храните `$base/manual` вне Git. При первом старте Kora один раз пишет `KORA_TOKEN` и `KORA_MCP_TOKEN` в stdout и отказывается запускаться при закрытом stdout или `/dev/null`.

```sh
(
  set -eu
  umask 077
  base="$HOME/.local/share/kora"
  mkdir -p -m 700 "$base/manual"
  cd "$base/manual"
  if [ -s credentials ]; then
    output="$(mktemp ./startup.XXXXXX)"
  else
    output="credentials"
  fi
  KORA_PERSONAL_CODEX="$base/codex/0.179.0/codex" \
    exec "$base/app/bin/kora" api --port 8000 >"$output"
)
```

Дождитесь записи `api.serving_bound` в stderr и убедитесь, что в `credentials` две строки с токенами. Если первый запуск сорвался до записи токенов, пустой `credentials` пересоздастся при следующей попытке. Когда `credentials` уже непустой, повторные запуски пишут в новый `startup.*` и не трогают `credentials`. Останавливайте сервис по Ctrl-C.

## Резервная копия и обновление SQLite

Когда новый релиз Kora требует более свежей схемы БД, сервис не откроет `.kora-data/kora.db` без явного обновления. Не копируйте живую базу SQLite при работающем сервисе. Сначала установите новый релиз в отдельный каталог (`$HOME/.local/share/kora/app-new`), затем выполните эту подоболочку — она остановит нужный каталог состояния, сделает уникальную приватную копию под `umask 077` и обновит `.kora-data/kora.db` на месте.

```sh
(
  set -eu
  umask 077
  state="$HOME/.local/share/kora/personal"
  kora down --state-dir "$state"
  backup="$(mktemp -d "$HOME/.local/share/kora/personal-backup.XXXXXX")"
  cp -pR "$state/." "$backup/"
  printf 'Private backup in %s\n' "$backup"
  cd "$state"
  test -f .kora-data/kora.db
  KORA_DATABASE_URL="sqlite+aiosqlite:///.kora-data/kora.db" \
    "$HOME/.local/share/kora/app-new/bin/kora" db upgrade
)
```

Если `kora down` завершится ошибкой, `set -eu` сразу остановит блок и копирование не начнётся. При успехе stderr напечатает путь обновлённой БД, а stdout — новую ревизию. Запустите сервис новым бинарником `kora` и проверьте неистёкший запуск командой `kora result "$run_id" --json`.

Эта копия сохраняет файлы для разбора, но не восстановит чтение артефактов при смене файловой системы или inode. Локальное хранилище сверяет канонический путь, файловую систему, устройство, владельца и inode папки `.kora-data/artifacts`, а также исходный inode файла `artifacts/control.sqlite`. Перенос файлов по другому пути или замена `control.sqlite` теми же байтами приведёт к `API011` на `kora result`, даже если `kora runs` показывает историю. Обновляйте базу на месте, не трогайте манифесты и не пересоздавайте `control.sqlite`. При ошибке восстановления смотрите [`design/data.md`](https://github.com/realkarych/kora/blob/master/design/data.md#personal-sqlite-backups-and-upgrades) и [Устранение неполадок](./troubleshoot.md).
