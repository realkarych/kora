---
title: "Настройки, состояние и обновления"
description: "Порядок выбора сервиса в CLI, отдельные каталоги состояния, ручной запуск kora api и обновление базы SQLite на месте."
sidebar: { label: "Настройки и состояние" }
---

Если `kora run` и `kora runs` работают, а `kora cost` или `kora events` сообщают об отсутствии `KORA_URL`, причина в порядке выбора сервиса. По умолчанию к `$HOME/.local/share/kora/personal` подключается только часть команд. Остальным API-командам нужны `KORA_STATE_DIR`, `--state-dir` или пара `KORA_URL` и `KORA_TOKEN`.

## Как команды выбирают сервис

Для API-команд Kora выбирает сервис в таком порядке.

1. Если в окружении задана переменная `KORA_URL` или `KORA_TOKEN`, Kora требует обе и игнорирует `KORA_STATE_DIR` и каталог по умолчанию. Даже одно пустое значение отключает автовыбор локального сервиса и завершает команду с кодом `78`.
2. Если `KORA_URL` и `KORA_TOKEN` не заданы, флаг `--state-dir` или переменная `KORA_STATE_DIR` выбирает существующий локальный профиль и подставляет пространство имён `default`.
3. Без URL, токена и явного профиля команды `deploy`, `preflight`, `runs`, `result`, `eval review` и `open` автоматически находят `$HOME/.local/share/kora/personal`, только если не заданы `KORA_CA_BUNDLE` и `KORA_MCP_TOKEN`, а пространство имён не указано или равно `default`. В отличие от них `kora run PATH` использует этот локальный каталог по умолчанию, даже если заданы только `KORA_CA_BUNDLE` или `KORA_MCP_TOKEN`.

У локальных служебных команд свои правила. `kora up` и `kora down` работают только с локальным каталогом, а `kora demo` без `--run` выполняется офлайн. Команды `kora setup` и `kora demo --run` отклоняют любую из переменных `KORA_URL`, `KORA_TOKEN`, `KORA_CA_BUNDLE`, `KORA_MCP_TOKEN` и любое пространство имён, отличное от `default`, с кодом `78`. В той же ситуации `kora doctor --personal` сообщает о сбое проверки сервиса и выходит с кодом `1`.

Чтобы вернуться к локальному сервису, удалите из окружения четыре переменные подключения и верните пространство имён по умолчанию. Команда `unset` действует в текущем терминале и не меняет профиль оболочки.

```sh
unset KORA_URL KORA_TOKEN KORA_CA_BUNDLE KORA_MCP_TOKEN KORA_NAMESPACE
```

Экспортируйте `KORA_STATE_DIR` один раз в оболочке перед остальными командами чтения и управления вроде `kora events`, `kora trace`, `kora cost`, `kora cancel` или `kora schedule`.

```sh
export KORA_STATE_DIR="$HOME/.local/share/kora/personal"
```

Флаг `--state-dir` принимают `setup`, `up`, `down`, `demo`, `run`, `preflight`, `deploy`, `runs`, `runs resolve`, `runs signal`, `set-default`, `launchable-graphs`, `trigger`, `events`, `trace`, `result`, `actions`, `poll`, `extensions`, `secrets`, `open` и `doctor --personal`. Команды без `--state-dir` (например `cost`, `inputs`, `artifacts`, `artifact`, `lineage`, `cancel`, `session`, `schedule`, `webhook` и `eval compare`) требуют `KORA_STATE_DIR` или пару `KORA_URL` и `KORA_TOKEN`.

## Несколько каталогов состояния и порты

`kora setup` и `kora up` запускают сервис Personal на `127.0.0.1` или подключаются к работающему. По умолчанию `kora setup` выбирает свободный порт (`--port 0`), а `kora up` использует порт `8000`. В одном графе можно сочетать все три клиента. Несколько флагов выбора основного клиента дают код `78`.

| Клиент | Команда запуска | Явный путь к файлу | Где Kora ищет после проверки `PATH` |
| --- | --- | --- | --- |
| Codex (первый в PATH) | `kora up` | `--codex` или `KORA_PERSONAL_CODEX` | `$HOME/.local/share/kora/codex/0.179.0/` |
| Claude Code | `kora up --claude` | `--claude PATH` или `KORA_PERSONAL_CLAUDE` | `$HOME/.local/share/kora/claude/2.1.302/claude` |
| Pi | `kora up --pi` | `--pi PATH` или `KORA_PERSONAL_PI` | `$HOME/.local/share/kora/pi/1.10.0/pi` |

При запуске Personal ищет каждый клиент в `PATH`, затем проверяет резервные пути из таблицы. Задайте доверенные пути любой комбинацией трёх переменных окружения. Подходят симлинки и обёртки. Одним флагом можно выбрать основной клиент для демо и судьи. Без флага Kora сначала проверяет заданные переменные, затем ищет программы автоматически в порядке Codex, Claude Code, Pi.

Эти правила поиска относятся к Personal. [Локальный воркер Team](./team-setup.md) проверяет закреплённые программы при подготовке попытки агента.

Чтобы отделить тестовые запуски от основной истории, задайте второму сервису свои `--state-dir` и `--port`.

```sh
kora up --pi --state-dir "$HOME/.local/share/kora/pi-personal" --port 8001
```

Проверьте порт `8001` и новый каталог в stdout. Перед сменой основного клиента, путей к программам или настроек сервиса выполните `kora down`.

Для [доверенных Git-проектов](./coding.md) сервис читает переменную `KORA_REPOSITORIES` при запуске. Команды любого персонального агента выполняются на вашем Mac с правами вашей учётной записи. После изменения этой переменной остановите сервис командой `kora down` для того же каталога состояния и снова запустите его командой `kora up` с теми же опциями.

Kora требует, чтобы каталог состояния принадлежал вашему пользователю и имел права `0700` на папки и `0600` на файлы. Внутри лежат `.kora-data` (база `kora.db` и папка `artifacts`), файл `credentials` (однократно выданные `KORA_TOKEN` и `KORA_MCP_TOKEN`), лог `service.log` (очищается при запуске нового персонального сервиса и сохраняется, если `kora setup` или `kora up` подключаются к уже работающему) и файл `runtime.json` с PID, портом и основным клиентом в поле `harness`, пока сервис работает.

Держите каталоги состояния вне Git-репозиториев и рабочих каталогов агентов. В терминале используйте `KORA_TOKEN`, а локальным MCP-клиентам передавайте только `KORA_MCP_TOKEN`. Храните личные профили Claude и ChatGPT (`~/.claude`, `~/.codex`, `~/.pi/agent/auth.json`) отдельно от командных API-ключей.

## Выбор судьи

В `master` после v0.1.3 [ИИ-судья](./improve.md#как-настроить-ии-судью) изначально выключен для каждого оператора и каждой версии графа. Настройка сервиса открывает доступ к переключателю. Оператор по-прежнему сам выбирает, что передавать.

- В Personal остановите свой сервис командой `kora down` и запустите `KORA_PERSONAL_JUDGE=1 kora setup` с обычным флагом выбора клиента. Основной клиент использует вашу подписку и сохраняет локальные права. Включайте его только на доверенной установке.
- В Team уточните у администратора получателя и разрешённые для пространства имён данные. У отдельного воркера судьи права на `step_output` и `step_input` выдаются раздельно. Для HTTPS-адаптера у `KORA_REVIEW_JUDGE_STEP_DATA` есть значения `none` (по умолчанию), `output`, `input` и `both`. Используйте один режим установки. Подробнее в [настройках судьи](https://github.com/realkarych/kora/blob/master/design/evaluators-and-judge.md#step-data-permissions).

## Ручной запуск kora api

Запускайте `kora api` напрямую, когда нужен процесс на переднем плане, отключение консоли через `KORA_API_CONSOLE=0`, HTTPS на `127.0.0.1` или [локальные вебхуки](./webhooks.md).

Выполните этот блок в скобках в интерактивном терминале с управлением заданиями, чтобы `exec` сделал `kora api` лидером группы процессов (`PID = PGID`). Храните `$base/manual` вне Git. При первом старте Kora один раз пишет `KORA_TOKEN` и `KORA_MCP_TOKEN` в stdout и отказывается запускаться при закрытом stdout или `/dev/null`. В блоке указаны путь к бинарнику из сборки из исходников (`"$base/app/bin/kora"`) и расположение Codex после `kora install-agent codex` (`"$base/codex/0.179.0/codex"`). Для Claude Code замените в примере переменную `KORA_PERSONAL_CODEX` на `KORA_PERSONAL_CLAUDE` и укажите путь к исполняемому файлу `claude`. При установке из пакета замените `"$base/app/bin/kora"` на `kora` или абсолютный путь к установленной `kora`.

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

Проверить наличие новых опубликованных релизов можно по запросу командой `kora update`. Она не меняет файлы и после выхода публичного стабильного релиза выводит инструкцию обновления для вашего канала (`brew upgrade realkarych/tap/kora`, `sudo apt update && sudo apt install --only-upgrade kora` либо ссылку на загрузку и проверку релизного архива). Для сборки из исходников устанавливайте новую версию в отдельный каталог.

Когда новый релиз Kora требует более свежей схемы БД, сервис не откроет `.kora-data/kora.db` без явного обновления. Не копируйте живую базу SQLite при работающем сервисе. Сначала обновите Kora (или установите сборку из исходников в новый каталог `$HOME/.local/share/kora/app-new`), затем выполните эту подоболочку — она остановит нужный каталог состояния, сделает уникальную приватную копию под `umask 077` и обновит `.kora-data/kora.db` на месте. При обновлении через Homebrew или APT замените `"$HOME/.local/share/kora/app-new/bin/kora"` на `kora`.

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

Если `kora down` завершится ошибкой, `set -eu` сразу остановит блок и копирование не начнётся. При успехе stderr напечатает путь обновлённой БД, а stdout — новую ревизию. Запустите сервис через `kora setup` или `kora up`, проверьте `kora --version` и `kora doctor --personal` и убедитесь, что неистёкший запуск читается командой `kora result "$run_id" --json`. Откат версии программы не отменяет миграцию схемы.

Эта копия сохраняет файлы для разбора, но не восстановит чтение артефактов при смене файловой системы или inode. Локальное хранилище сверяет канонический путь, файловую систему, устройство, владельца и inode папки `.kora-data/artifacts`, а также исходный inode файла `artifacts/control.sqlite`. Перенос файлов по другому пути или замена `control.sqlite` теми же байтами приведёт к `API011` на `kora result`, даже если `kora runs` показывает историю. Обновляйте базу на месте, не трогайте манифесты и не пересоздавайте `control.sqlite`. При ошибке восстановления смотрите [`design/data.md`](https://github.com/realkarych/kora/blob/master/design/data.md#personal-sqlite-backups-and-upgrades) и [Устранение неполадок](./troubleshoot.md).
