---
title: "Примеры графов"
description: "Готовые примеры из репозитория Kora для запуска локально на Mac, офлайн через Python и на командном сервере."
sidebar: { label: "Примеры" }
---

Встроенный пример `feedback` можно посмотреть без Git-копии репозитория командой `kora demo`. Для офлайн-предпросмотра не нужны ни настройка, ни аккаунт. Команда `kora setup` требуется только перед `kora demo --run`, который отправляет пример через вашу подписку.

Остальные примеры находятся в репозитории Kora в каталоге `$HOME/src/kora`. Если вы установили Kora из пакета и локальной копии ещё нет, клонируйте репозиторий, не перезаписывая существующий каталог.

```sh
mkdir -p "$HOME/src"
test -e "$HOME/src/kora" || git clone https://github.com/realkarych/kora.git "$HOME/src/kora"
```

Локальные примеры по умолчанию используют `harness="codex"`. Если у вас запущен `kora setup --pi`, скопируйте файл и замените `harness="codex"` на `harness="pi"`.

## Примеры по задачам

| Пример | Что показывает | Где запускается |
| --- | --- | --- |
| [`feedback`](https://github.com/realkarych/kora/blob/master/examples/feedback/graph.py) | Один агент размечает `M1`..`M4` как `delivery` или `billing` | Локально на Mac (`kora setup` или `kora demo --run`) |
| [`weekly_report`](https://github.com/realkarych/kora/blob/master/examples/weekly-report/README.md) | Группировка агентом и проверка Python с подсчётом уникальных клиентов | Локально на Mac (`kora setup`) |
| [`ci_triage`](https://github.com/realkarych/kora/blob/master/examples/ci-triage/graph.py) | Цепочка из двух агентов, где второй проверяет цитату первого по логу | Локально на Mac (`kora setup`) |
| [`match_request`](https://github.com/realkarych/kora/blob/master/examples/match-request/graph.py) | Ветвление CEL по числу совпадений между `link` и `review` | Локально на Mac (`kora setup`) |
| [`compare_matches`](https://github.com/realkarych/kora/blob/master/examples/compare-matches/README.md) | Сравнение двух агентов по причине и симптому плюс пересечение списков без модели | Локально на Mac (`kora setup`) |
| [`walking-skeleton`](https://github.com/realkarych/kora/blob/master/examples/walking-skeleton/graph.py) | Статическая компиляция агента, команды и CLI-подтверждения | Офлайн-компиляция (macOS, Linux) |
| [`sql_orders`](https://github.com/realkarych/kora/blob/master/examples/sql_orders/graph.py) | Сравнение двух SQL-кандидатов с привязкой к коммиту плюс локальный скрипт SQLite | Офлайн-компиляция и скрипт Python |
| [`checked-review`](https://github.com/realkarych/kora/blob/master/examples/checked-review/README.md) | Интерактивная офлайн-тренировка проверки цитат для поддержки и CI | Локальный скрипт Python |
| [`review`](https://github.com/realkarych/kora/blob/master/examples/review/graph.py) | Один агент с шагом проверки `node.human_input` в Inbox | Командный сервер |
| [Оценки `support-topic`](https://github.com/realkarych/kora/blob/master/examples/support-topic/evals/README.md) | Защищённый командный граф на записанных ответах Codex и синтетической очереди A/B | Локальный командный стенд (записанные ответы) |

## Живые примеры на Mac

Убедитесь, что локальный сервис запущен командой `kora setup` (или `kora setup --pi` для Pi). Каждый новый `kora run` использует квоту вашей подписки Codex или Pi.

### Еженедельный отчёт с подсчётом уникальных клиентов

`weekly_report` связывает агента (`triage`) со встроенным шагом `feedback_report` (`rank`). Python отклоняет выдуманные, пропущенные или дублирующиеся ID сообщений и считает уникальные `customer_id` по темам (в режиме `groups` допускаются только `billing` и `delivery`).

В этом пакете клиент `C1` прислал два сообщения о доставке (`M1` и `M3`), клиент `C3` — `M4`, а клиент `C2` — одно сообщение по оплате (`M2`).

```sh
cd "$HOME/src/kora"
kora run examples/weekly-report/graph.py \
  --idempotency-key weekly-001 \
  --param 'messages=[{"id":"M1","customer_id":"C1","text":"My parcel is late."},{"id":"M2","customer_id":"C2","text":"I was billed twice."},{"id":"M3","customer_id":"C1","text":"Still waiting for my parcel."},{"id":"M4","customer_id":"C3","text":"My shipment never arrived."}]' \
  --json
```

Проверьте `node_path` (`"rank"`) и `output.topics`. Ожидается `delivery` на первом месте с `customers` равным `2` по `M1`, `M3`, `M4`, и `billing` на втором с `customers` равным `1` по `M2`. В [веб-консоли](./console.md) этот результат показывается таблицей **Feedback report**. Для запуска по расписанию смотрите [`examples/friday-report/README.md`](https://github.com/realkarych/kora/blob/master/examples/friday-report/README.md) и [Еженедельные расписания](./automation.md).

### Разбор падения CI двумя агентами

`ci_triage` сначала запускает `triage` для диагноза и цитаты из лога, а затем передаёт исходные входы и `triage.summary` шагу `check_evidence` (до двух ходов агента).

```sh
cd "$HOME/src/kora"
kora run examples/ci-triage/graph.py \
  --idempotency-key triage-001 \
  --param 'job="unit"' \
  --param 'log="FAILED tests/test_api.py::test_health - AssertionError: assert 503 == 200"' \
  --json
```

Проверьте `node_path` (`"check_evidence"`) и поля `output` (`supported` и `next_step`). Запуск может завершиться успешно со значением `"supported": false`, поэтому проверяйте сами поля.

Чтобы посмотреть черновик, который прочитал `check_evidence`, экспортируйте `KORA_STATE_DIR` (пропустите строку, если заданы `KORA_URL` и `KORA_TOKEN`), выведите артефакты запуска и проследите восходящие связи от `StructuredOutput` шага `check_evidence`.

```sh
export KORA_STATE_DIR="$HOME/.local/share/kora/personal"
kora artifacts run_ID
kora lineage art_ID --direction upstream
```

## Офлайн-упражнения без модели

Запустите интерактивную проверку цитат из `$HOME/src/kora` через Python из установки Kora. Для неё не нужны запущенный сервис, вход в аккаунт или подписка. Команда ниже использует путь сборки из исходников (`$HOME/.local/share/kora/app/bin/python`). Для пакетной установки замените его на `<bundle>/runtime/bin/python3.11` (например `/usr/lib/kora/runtime/bin/python3.11` при установке через APT или `runtime/bin/python3.11` внутри распакованного архива либо `$HOME/.kora-homebrew`).

```sh
cd "$HOME/src/kora"
"$HOME/.local/share/kora/app/bin/python" -I -B examples/checked-review/rehearse.py
```

Чтобы собрать собственный многошаговый граф с ветвлением и трансформациями, переходите к [Многошаговым графам](./graphs.md) и [Python DSL](./dsl.md).
