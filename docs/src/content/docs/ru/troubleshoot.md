---
title: "Устранение неполадок"
description: "Быстрый справочник по ошибкам установки, компиляции, входов, схем, ветвлений и таймаутов в Kora."
sidebar: { label: "Устранение неполадок" }
---

Ищите нужный код ошибки или симптом в таблицах ниже. В каждой строке указаны причина и конкретное действие.

## Установка и запуск сервиса

| Ошибка или симптом | Причина | Что делать |
| --- | --- | --- |
| `executable_symlink` | Путь из `--codex`, `KORA_PERSONAL_CLAUDE`, `KORA_PERSONAL_CODEX` или `KORA_PERSONAL_PI` ведёт на симлинк | Передайте путь к самому файлу, например `kora up --codex "$(realpath /opt/homebrew/bin/codex)"`. Если `claude` есть в `PATH`, сбросьте `KORA_PERSONAL_CLAUDE` и выполните `kora up --claude`. Kora раскроет симлинк автоматически. |
| `binary_mismatch` или `executable_missing` | Файл не найден, указана обёртка либо SHA-256 не совпал с закреплённой сборкой для Apple silicon | Отдельно установите нативный Claude Code `2.1.302`, добавьте каталог с `claude` в `PATH` и выполните `kora setup --claude`. Для Codex `0.179.0` или Pi `1.10.0` выполните `kora install-agent codex` или `kora install-agent pi` и следуйте инструкциям для входа. |
| `coding_configuration` | Некорректное значение `KORA_REPOSITORIES` или пути | Сверьтесь с [примером настройки](./coding.md) и укажите абсолютный путь к Git-проекту и полный ID коммита. В путях к репозиторию и рабочему дереву не должно быть симлинков. |
| `codex_host` | Рядом с выбранным файлом `codex` отсутствует или не прошёл проверку `codex-code-mode-host` | Повторите `kora install-agent codex` и выберите установленный файл `codex` |
| `claude_mcp` | Для проекта разрешён MCP, но Kora не может проверить `~/.claude/mcp.json` | Используйте обычный файл, который принадлежит вам, без симлинков и дополнительных жёстких ссылок. Выполните `chmod 600 ~/.claude/mcp.json` и перезапустите сервис. Если проекту не нужен MCP, уберите разрешение из [настроек проекта](./coding.md). |
| `pi_mcp` | Pi не смог проверить тип файла или права доступа для `~/.pi/agent/mcp.json` | Убедитесь, что `~/.pi/agent/mcp.json` — обычный файл, принадлежащий вам, и задайте права `0600` |
| `unsupported_platform` | Персональные `kora setup`, `kora up`, `kora api` и `kora install-agent` работают только на Mac с Apple silicon (`Darwin arm64`) | Запускайте персональный сервис на Apple silicon Mac, а на Intel Mac и Linux подключайтесь к удалённому серверу или используйте офлайн-компилятор из [Установки Kora](./install.md) |
| Конфликт клиентов | В каталоге состояния запущен другой клиент либо аргументы командной строки и переменные окружения задают разные клиенты | Выберите один клиент из трёх (Claude Code, Codex или Pi). Сбросьте конфликтующие переменные `KORA_PERSONAL_*`. Перед сменой клиента выполните `kora down` или выделите отдельные `--state-dir` и `--port`. |
| Недоступный профиль или отсутствует `KORA_URL` | Сервис остановлен, команда не нашла каталог состояния или изменились права `0700`/`0600` | Проверьте каталог и укажите `KORA_STATE_DIR` для команд вроде `events` и `cost` |
| `setup` или `demo --run` возвращает `78`, а `doctor --personal` сообщает об ошибке подключения и возвращает `1` | В окружении остались настройки удалённого сервиса или выбрано пространство имён, отличное от `default` | Сбросьте настройки командой `unset` из примера ниже, затем повторите `kora setup` и `kora doctor --personal` |
| `database_upgrade_required` | Новая версия Kora требует миграции `.kora-data/kora.db` | Остановите все пишущие процессы, сделайте бэкап каталога состояния по [Настройкам и состоянию](./settings.md#резервная-копия-и-обновление-sqlite) и выполните команду обновления из того раздела |
| Ошибка `kora doctor` на `.kora-data` | `kora doctor --state-root` проверяет каталоги local-runner с `runner.json` и `KORA_DATABASE_URL`, которых нет в персональном каталоге | Для локальной установки запускайте `kora doctor --personal` (с `--state-dir`, `--claude`, `--codex` или `--pi` при необходимости) и проверяйте `service.log` |
| Браузер показывает HTTP 403 после `kora open` по HTTPS | Ссылки входа по HTTPS требуют заголовок `Sec-Fetch-User: ?1`, который часть браузеров не передаёт при открытии ссылки | Пользуйтесь локальной HTTP-консолью по умолчанию или выберите браузер, отправляющий `Sec-Fetch-User: ?1`, и повторите `kora open` |

Чтобы подключиться к локальному сервису с Codex, сбросьте настройки подключения в текущем терминале.

```sh
unset KORA_URL KORA_TOKEN KORA_CA_BUNDLE KORA_MCP_TOKEN KORA_NAMESPACE
unset KORA_PERSONAL_CLAUDE KORA_PERSONAL_CODEX KORA_PERSONAL_PI
export KORA_STATE_DIR="$HOME/.local/share/kora/personal"
kora setup
kora doctor --personal
```

## Компиляция и публикация

| Код | Причина | Что делать |
| --- | --- | --- |
| `DSL003` | Вызов `node.agent(...)` без присваивания, вход без имени, неверный путь или цикл | Присвойте результат вызова локальной переменной и укажите имя входа, например `inputs=[Input("data", PARAMS)]` |
| `DSL011` | Неизвестный именованный аргумент или `retry` на фиксированном `feedback_report` | Сверьте имя с подсказкой, уберите `retry` с `kora.standalone.feedback_report` и при необходимости перенесите повторы на агента |
| `DSL016` | Ошибка импорта, превышение лимита в 1 024 токена, 64 KiB или 16 уровней вложенности, либо позиционный аргумент вместе с `default=` в `Field(...)` | Соберите все имена Kora в одной инструкции `from kora.dsl import ...`. Сократите [схемы](./schemas.md) с помощью `BaseModel` и уберите лишние поля. |
| `IR018` в `config.harness` | Настройка агента не совпадает с настройкой сервиса | В зависимости от сервиса укажите на всех агентах `harness=Harness.CLAUDE`, `harness=Harness.CODEX` или `harness=Harness.PI` и перекомпилируйте граф |
| `IR028` | Запрещённый в персональном профиле параметр (`runtime.limits.budget_usd`, `tool_policy`, `sandbox`, `network_policy`, секреты) или неверная тема `topic` в `feedback_report` | Уберите неподдерживаемые поля. В группировке `feedback_report` ограничьте `topic` значениями `billing` и `delivery` через `Literal`, `enum` или `const`, либо используйте отдельный агент. |

## Входы и старт запусков

| Код | Причина | Что делать |
| --- | --- | --- |
| `API003` | Пропущен обязательный параметр, строка в `--param` не оформлена как JSON, целое потеряло точность как float или канонический `params` больше 65 536 байт на агентных запусках (общий лимит 4 MiB) | Посмотрите схему через `kora launchable-graphs <graph>`, заключите JSON-строки в двойные кавычки внутри одинарных и повторите команду с исправленными параметрами |
| `API004` | Тот же `--idempotency-key` передан с другими параметрами или другой версией графа | Для нового запуска уберите флаг или выберите новый ключ. Чтобы [найти исходный запуск](./runs.md#повтор-запроса-из-скрипта), повторите исходный запрос с его ключом |
| `API002` (`run_backlog_full`) | Пространство имён достигло лимита `max_pending_runs` | Проверьте `kora runs --status running` и `kora runs --status pending`, дождитесь места в очереди и повторите команду |

Для [первого графа](./first-graph.md) команда `kora launchable-graphs classify_support` покажет схему входов опубликованной версии. Чтобы запустить граф из локального файла, передайте `message` как JSON-строку.

```sh
kora run graph.py --param 'message="My parcel is missing."'
```

## Ошибки выходов, схем и ветвлений

| Ошибка или симптом | Причина | Что делать |
| --- | --- | --- |
| Запуск успешен, но метка неверна или получено `false` | `succeeded` подтверждает только валидный JSON по `output_schema`, при этом модель может ошибиться или вернуть `approved: false` | Проверьте `kora inputs run_ID` и `kora trace run_ID --view prompt`, уточните промпт в `graph.py` и запустите граф заново |
| `artifact_invalid` | Ответ нарушил `output_schema`, путь `select(...)` не нашёл поле или `Coalesce` получил ноль либо несколько активных входов | Выполните `kora trace run_ID` и сопоставьте `attempt_id` с `standalone.personal_artifact_invalid` в `service.log` (`output_schema_*`, `missing_field`, `coalesce_requires_one_input`) |
| `unknown_message_id`, `duplicate_message_id`, `missing_message_id`, `invalid_topic`, `unknown_candidate_id`, `duplicate_candidate_id` | Встроенная проверка отчёта нашла выдуманный, пропущенный или дублирующийся ID либо недопустимую тему | Сверьте `kora inputs run_ID` с `kora artifacts run_ID` и `kora artifact art_ID` или откройте **Compare with run inputs** в [веб-консоли](./console.md) |
| `cel_bound_exceeded` | Проекция данных для ветвления превысила 256 значений (с учётом контейнеров) или 4 096 байт компактного UTF-8 JSON | Найдите `engine.branch.failed` в `service.log` (`values_limit_256` или `bytes_limit_4096`) и сузьте вход ветвления через `select(...)` |
| `API002` при чтении результата | Запуск ещё выполняется (`run_in_progress`) или завершился со статусом `run_failed` либо `run_cancelled` без результата | Проверьте `kora events run_ID`, `kora trace run_ID` и `kora cost run_ID` или дождитесь завершения через `kora result run_ID --wait` |
| `API001` или `API011` при чтении результата | `API001` означает неверный `run_id`, другое пространство имён, отсутствующие данные или истечение 30-дневного срока хранения. `API011` после копирования каталога означает смену файловой системы или inode у `.kora-data/artifacts` либо `artifacts/control.sqlite`. | При `API001` проверьте пространство имён и статус через `kora runs`. При `API011` остановите сервис, не трогайте бэкапы и откройте [правила восстановления SQLite](https://github.com/realkarych/kora/blob/master/design/data.md#personal-sqlite-backups-and-upgrades), не редактируя манифесты и не пересоздавая `control.sqlite`. |

```sh
kora inputs run_ID
kora trace run_ID --view prompt
kora artifacts run_ID
kora artifact art_ID
```

## Повторы, таймауты и перезапуски

| Ошибка или симптом | Причина | Что делать |
| --- | --- | --- |
| Таймаут `CLT002` или Ctrl-C | `kora run`, `trigger --wait` и `result --wait` по умолчанию ждут 120 секунд (`--timeout` принимает от `1` до `600`). Прерывание оставляет запуск активным. | Продолжите ожидание через `kora result run_ID --wait --timeout 600`, проверьте `kora events run_ID` или отмените через `kora cancel run_ID --preview` |
| Шаг не повторился после сбоя | По умолчанию даётся одна попытка. Ошибка `provider_limited` сразу останавливает шаг. Неверная метка, которую допускает схема, не вызывает `artifact_invalid`. | Добавьте `Retry` в импорт из `kora.dsl` и укажите `retry=Retry(max_attempts=2)` на [подходящем шаге](./retries.md). Проверьте `kora events run_ID` и сделайте паузу после `provider_limited`. |
| `worker_shutdown` | Персональный сервис остановили во время работы шага | Перезапустите `kora up`, проверьте учтённый расход через `kora cost run_ID` и создайте новый запуск |
| HTTP 503 `API011` при публикации, запуске или чтении | Временно заняты слоты подготовки графов или чтения | `kora deploy` и `kora run` сами повторяют публикацию до 3 раз. Запрос на чтение можно повторить сразу. Если при запуске указали ключ, повторите запрос с тем же ключом и параметрами. Иначе сначала проверьте `kora runs`. |

```sh
kora events run_ID
kora result run_ID --wait --timeout 600
kora cancel run_ID --preview
```

## Логи сервиса

Управляемый персональный сервис пишет JSON-логи в `$HOME/.local/share/kora/personal/service.log` (или `<state-dir>/service.log`). Запуск нового персонального сервиса очищает этот файл (если `kora setup` или `kora up` подключаются к уже работающему сервису, файл сохраняется), поэтому просмотрите или скопируйте лог до перезапуска после сбоя.

```sh
tail -n 50 "$HOME/.local/share/kora/personal/service.log"
```

Ключевые события для фильтрации.

- `api.serving_bound` подтверждает локальный порт сервиса.
- `standalone.personal_startup_refused` и `api.serving_refused` объясняют отказ запуска с кодом выхода `78`.
- `standalone.personal_artifact_invalid` связывает `attempt_id` с точным правилом `artifact_invalid` без вывода отклонённых значений.
- `engine.branch.failed` показывает сработавший лимит `values_limit_256` или `bytes_limit_4096`.

При ручном запуске `kora api` в терминале эти логи идут в stderr, а `KORA_TOKEN` и `KORA_MCP_TOKEN` печатаются в stdout один раз при первом старте. Храните `credentials` и `service.log` приватными.
