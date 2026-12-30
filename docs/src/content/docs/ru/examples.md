---
title: "Примеры графов"
description: "Разберите сбой CI, проверьте цитату и передайте версию графа коллеге. Начните без обращения к модели."
sidebar: { label: "Примеры" }
---

**Почему упал тест оформления заказа?** [Пройдите четыре урока по CI](./ci-tutorial.md) с одним файлом или готовым ответом. В [каталоге Kora в Git](https://github.com/realkarych/kora/blob/master/examples/README.md) есть три способа разобраться в сбое. Эти примеры не воспроизводят ошибку, не меняют тесты и не открывают PR.

| Задача | Пример | Среда |
| --- | --- | --- |
| Выбрать следующий шаг и привести цитату | [`ci_decision`](https://github.com/realkarych/kora/blob/master/examples/ci-decision/README.md) | Один шаг Codex на macOS или Linux или на командном сервере с совместимым исполнителем |
| Сверить диагноз с исходным логом | [`ci_triage`](https://github.com/realkarych/kora/blob/master/examples/ci-triage/graph.py) | Два шага Codex на macOS или Linux или на сервере Team с локальным исполнителем |
| Найти выдуманную цитату | [`checked-review`](https://github.com/realkarych/kora/blob/master/examples/checked-review/rehearse.py) | Офлайн-упражнение с записанными ответами |

## Начните без вызова модели

Упражнения по [диагностике](./ci-check.md) и [сравнению правок](./ci-improve.md) работают прямо в браузере. Для примеров в терминале [установите Kora](./install.md) и возьмите доверенную копию исходников той же версии. Следующие команды сохранят существующий каталог, если он уже есть.

Сверьте `kora --version` с исходниками на странице релиза. Для CLI 0.1.3 [скачайте полный архив исходников для уроков 3 и 4](https://github.com/realkarych/kora/archive/refs/tags/v0.1.3.zip). Распакуйте его отдельно от рабочей копии. В архиве есть записанные примеры, оба графа и проверка задержек с виртуальными часами. Для другой версии выберите соответствующий релиз.

```sh
mkdir -p "$HOME/src"
test -e "$HOME/src/kora" ||
  git clone --branch v0.1.3 https://github.com/realkarych/kora.git "$HOME/src/kora"
```

На macOS или Linux сверьте версию Kora и коммит, проверьте локальные изменения. Компилятор проверит граф без публикации и обращения к модели. Готовность исполнителя проверяют отдельно.

```sh
cd "$HOME/src/kora"
kora --version
git rev-parse HEAD
git status --short -- examples
kora compile examples/ci-decision/graph.py --format json
```

Пройдите [упражнение с цитатами](https://github.com/realkarych/kora/blob/master/examples/checked-review/README.md) без учётной записи и сервиса. Ниже указан путь к Python при установке из исходников.

См. [проверку импорта Python](./integrations.md). Для примера `Project` без модели сохраните [готовый граф](./nodes.md) в `echo.py`.

```sh
"$HOME/.local/share/kora/app/bin/python" -I -B examples/checked-review/rehearse.py
```

Оцените ответы на обращения в поддержку командами `accept` или `reject`, затем выберите 1, 2 или 3 для каждого лога CI. Вариант B исправляет первое решение, но приводит выдуманную цитату о сбое исполнителя. Для выхода введите `q`. Решения не сохраняются. Для упражнения с командным Inbox нужен отдельный стенд.

### Проверьте исправление и сравните версии

В [примере с нестабильным тестом](https://github.com/realkarych/kora/blob/master/examples/flaky-test/README.md) проверка воспроизводит гонку. Когда заказ готов только через три секунды, задержка на две секунды не помогает. Ожидание события проходит все четыре сценария. Если событие не приходит, ожидание завершается по таймауту.

Сравните [два набора записанных ответов](https://github.com/realkarych/kora/blob/master/examples/ci-decision/README.md). У обеих версий 1/3, но вторая исправляет один пример и ломает другой. Для этой проверки используйте тот же интерпретатор, что и в упражнении выше.

```sh
"$HOME/.local/share/kora/app/bin/python" -I -B examples/ci-decision/compare.py
```

Для [пилота на 24 задачах](https://github.com/realkarych/kora/blob/master/examples/outcomes/README.md) учитывайте труд всей команды, отказы и повторные сбои после слияния.

## <span id="выберите-следующий-шаг-на-личном-mac"></span>Диагностика CI на macOS и Linux

[Настройте клиент](./install.md#client) и войдите в аккаунт. На Apple silicon доступна встроенная загрузка Codex `0.179.0`. Для Codex откройте терминал Personal без переменных подключения к Team. Команда диагностики не проверяет вход в аккаунт.

```sh
kora setup
kora doctor --personal
```

Для Pi или Claude Code выберите соответствующий параметр запуска сервиса. В своей копии графа замените все `Harness.CODEX` на `Harness.PI` или `Harness.CLAUDE` и повторите компиляцию.

В рабочей копии выполните `kora preflight examples/ci-decision/graph.py --json`. Найдите `installation.valid=true` и [проверьте права и сведения об исполнителе](./releases.md#проверка-до-публикации).

**Личные агенты могут выполнять команды и обращаться к сети.** Используйте доверенные графы и синтетические логи. Каждый новый запуск отправляет данные модели и расходует квоту подписки. Новая версия при публикации становится основной, даже если запуск затем не удастся. Для упражнений используйте отдельную установку.

Граф [`ci_decision`](https://github.com/realkarych/kora/blob/master/examples/ci-decision/graph.py) принимает имя задания `job` (1–128 символов) и фрагмент лога `log` (1–4096 символов). Сравните ответ с каждым из трёх примеров.

Без `--idempotency-key` каждая команда `kora run` создаёт новый запуск. В примерах CI ниже ключ задан с первой попытки, чтобы при потере ответа можно было [безопасно повторить запрос](./runs.md).

### Проверить тест

```sh
kora run examples/ci-decision/graph.py \
  --idempotency-key flaky-checkout-001 \
  --param 'job="e2e-checkout"' \
  --param 'log="FAILED tests/test_checkout.py::test_order_ready_banner - AssertionError: expected ready, got pending"' \
  --json
```

Ожидаем `inspect_test` в `output.next_action` и дословную цитату в `output.quote`, например `AssertionError: expected ready, got pending`. По одному сбою нельзя установить гонку. Если воспроизвели гонку, дождитесь обновления заказа с таймаутом и сохраните исходную проверку баннера. Фиксированная задержка `time.sleep(2)` не поможет, если обновление займёт три секунды.

### Проверить исполнителя CI

```sh
kora run examples/ci-decision/graph.py \
  --idempotency-key ci-runner-001 \
  --param 'job="integration-tests"' \
  --param 'log="Setup failed. Runner lost connection before tests started."' \
  --json
```

Ожидаем `inspect_runner`. Цитата должна подтверждать, что связь оборвалась **до** начала тестов.

### Запросить лог предыдущей сборки

```sh
kora run examples/ci-decision/graph.py \
  --idempotency-key ci-upstream-001 \
  --param 'job="package"' \
  --param 'log="No artifact to package. Upstream build failed."' \
  --json
```

Ожидаем `get_upstream_log` с обоснованием, например `Upstream build failed`. Если данные противоречивы или их недостаточно, тоже запросите подробности.

Сохраните `run_id` и `graph_version_id` каждого запуска. Подставьте идентификатор запуска вместо `run_ID`, чтобы перечитать ответ. Даже если запуск успешен, отклоните ответ, если цитата отсутствует в логе или не подтверждает вывод. [Сравнение сохранённых запусков](./compare.md) проверяет весь ожидаемый JSON, включая точный текст цитаты.

```sh
kora result run_ID --json
```

Если ответ потерян, повторите команду с тем же файлом, параметрами и ключом. Для уже принятого запуска вы получите тот же ID без повторного вызова модели. Для новой работы выберите новый ключ.

### Разбор падения CI двумя агентами

`ci_triage` сначала запускает `triage` для диагноза и цитаты из лога, а затем передаёт исходные входы и `triage.summary` шагу `check_evidence` (всего два агентных шага).

```sh
kora run examples/ci-triage/graph.py \
  --idempotency-key triage-checkout-001 \
  --param 'job="e2e-checkout"' \
  --param 'log="FAILED tests/test_checkout.py::test_order_ready_banner - AssertionError: expected ready, got pending"' \
  --json
```

Проверьте `node_path` (`"check_evidence"`) и поля `output` (`supported` и `next_step`). Запуск может завершиться успешно со значением `"supported": false`, поэтому проверяйте сами поля.

Чтобы найти черновик, который прочитал `check_evidence`, подставьте ID запуска вместо `run_ID`. Из списка артефактов возьмите ID `StructuredOutput` шага `check_evidence` и подставьте его вместо `art_ID`. Ниже указан стандартный каталог личного сервиса.

```sh
export KORA_STATE_DIR="$HOME/.local/share/kora/personal"
kora artifacts run_ID
kora lineage art_ID --direction upstream
```

## Передайте граф диагностики коллеге

Команда отвечает за принятую копию. Запишите исходный коммит, путь и версию Kora. Проверяйте изменения в Git и повторяйте все три случая. Сверьте клиент модели, пространство имён и имя графа. И `review`, и `feedback` объявляют `default/feedback`. Если нужны оба, задайте разные имена.

1. [Compose](./team-setup.md) запускает исполнителя. Для этого графа нужно отдельно настроить Codex. В тестах используются записанные ответы. Перед реальным запуском проверьте совместимость графа, исполнителя и доступ к модели.
2. Приостановите автоматические запуски и сохраните ID текущей основной версии, если она есть. Для незащищённого графа участник с правом Editor [публикует граф из проверенного коммита](./releases.md), указав путь `examples/ci-decision/graph.py`. Сохраните квитанцию вместе с ID коммита. Admin включает учётную запись графа.
3. Коллега с правами [Viewer, Operator и Transcripts](./team.md) открывает отдельную сессию на командном сервере и сверяет схему, номер и ID опубликованной версии с полученными данными.

```sh
kora launchable-graphs ci_decision --namespace default --json
```

При расхождении остановитесь. В **Graphs** снова сверьте версию Team. Если разрешено потратить квоту команды, запустите её с `job` равным `integration-tests` и логом `Setup failed. Runner lost connection before tests started.` Оба поля получит настроенный агент. Откройте результат по ID запуска. Сверьте версию, действие `inspect_runner` и дословную цитату об обрыве связи до начала тестов. Передайте ID запуска и вывод. Для выбора точного ID в Team см. [закрепление версии](./releases.md#закрепление-версии-при-запуске).

При регрессии оставьте автоматические запуски на паузе. Для незащищённого графа Editor может [вернуть предыдущую активную версию](./releases.md) через `kora set-default`, указав ожидаемый текущий ID. Перед возобновлением сверьте основную версию. Принятые запуски сохраняют свои версии. Расписания и другие явные привязки обновляйте отдельно.

## Другие примеры

Вернитесь в терминал личного сервиса и выполните `kora demo --run`, чтобы классифицировать четыре сообщения. Ожидаем `delivery` для M1 и M4 и `billing` для M2 и M3. Запуск расходует квоту и может сменить основную версию `feedback`. По умолчанию повтор `kora demo --run` вернёт тот же запуск. Для нового запуска укажите новый ключ через `--idempotency-key`.

| Пример | Что показывает | Где запускается |
| --- | --- | --- |
| [`feedback`](https://github.com/realkarych/kora/blob/master/examples/feedback/README.md) | Один агент размечает `M1`..`M4` как `delivery` или `billing` | На macOS или Linux (`kora setup` или `kora demo --run`) |
| [`weekly_report`](https://github.com/realkarych/kora/blob/master/examples/weekly-report/README.md) | Группировка агентом и проверка Python с подсчётом уникальных клиентов | На macOS или Linux (`kora setup`) |
| [`match_request`](https://github.com/realkarych/kora/blob/master/examples/match-request/graph.py) | Ветвление CEL по числу совпадений между `link` и `review` | На macOS или Linux (`kora setup`) |
| [`compare_matches`](https://github.com/realkarych/kora/blob/master/examples/compare-matches/README.md) | Сравнение двух агентов по причине и симптому плюс пересечение списков без модели | На macOS или Linux (`kora setup`) |
| [`walking-skeleton`](https://github.com/realkarych/kora/blob/master/examples/walking-skeleton/graph.py) | Статическая компиляция агента, команды и CLI-подтверждения | Офлайн-компиляция (macOS, Linux) |
| [`sql_orders`](https://github.com/realkarych/kora/blob/master/examples/sql_orders/graph.py) | Сравнение двух SQL-кандидатов с привязкой к коммиту плюс локальный скрипт SQLite | Офлайн-компиляция и скрипт Python |
| [`review`](https://github.com/realkarych/kora/blob/master/examples/review/graph.py) | Один агент с шагом проверки `node.human_input` в Inbox | Командный профиль с совместимым исполнителем |
| [Оценки `support-topic`](https://github.com/realkarych/kora/blob/master/examples/support-topic/evals/README.md) | Защищённый командный граф на записанных ответах Codex и синтетической очереди A/B | Локальный командный стенд (записанные ответы) |

### Еженедельный отчёт с подсчётом уникальных клиентов

`weekly_report` связывает агента (`triage`) со встроенным шагом `feedback_report` (`rank`). Python отклоняет выдуманные, пропущенные или дублирующиеся ID сообщений и считает уникальные `customer_id` по темам.

В Kora 0.1.3 режим `groups` поддерживает только `billing` и `delivery`. В ветке `master` темы задаёт автор графа в схеме ответа агента. Для отчёта о происшествиях на складе измените инструкцию агенту, укажите `enum=["warehouse", "damage", "returns"]` для `topic` и `max_items=3` для `groups`. Допускается до 128 разных тем. Для названий действуют те же правила, что и для ID сообщений.

В этом пакете клиент `C1` прислал два сообщения о доставке (`M1` и `M3`), клиент `C3` — `M4`, а клиент `C2` — одно сообщение по оплате (`M2`).

```sh
kora run examples/weekly-report/graph.py \
  --param 'messages=[
    {"id": "M1", "customer_id": "C1", "text": "My parcel is late."},
    {"id": "M2", "customer_id": "C2", "text": "I was billed twice."},
    {"id": "M3", "customer_id": "C1", "text": "Still waiting for my parcel."},
    {"id": "M4", "customer_id": "C3", "text": "My shipment never arrived."}
  ]' \
  --json
```

Проверьте `node_path` (`"rank"`) и `output.topics`. На первом месте должна быть тема `delivery` со значением `customers`, равным `2` (по `M1`, `M3`, `M4`), а на втором — `billing` со значением `customers`, равным `1` (по `M2`). В [веб-консоли](./console.md) этот результат отображается в таблице **Feedback report**. Для запуска по расписанию смотрите [`examples/friday-report/README.md`](https://github.com/realkarych/kora/blob/master/examples/friday-report/README.md) и [Еженедельные расписания](./automation.md).

Чтобы собрать собственный многошаговый граф с ветвлением и трансформациями, переходите к [Многошаговым графам](./graphs.md) и [Python DSL](./dsl.md).
