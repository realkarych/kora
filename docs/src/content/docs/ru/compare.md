---
title: "Сравнение сохранённых запусков по версиям"
description: "Проверка регрессий и исправлений между двумя версиями графа по сохранённым запускам, гейты через jq и ограничения метода."
sidebar: { label: "Сравнение версий" }
---

После правки промпта в `classify_support` и прогона новой версии на тестовых сообщениях сравните её сохранённые ответы с предыдущей версией через `kora eval compare`. Команда читает уже готовые запуски, не вызывает модель и не меняет версию по умолчанию.

## Сбор версий и парных ID запусков

Понадобятся две разные опубликованные версии `gv_` одного графа и по одному сохранённому запуску на версию для каждого кейса с **точно такими же каноническими входами**. Для сравнения нужны право чтения `namespace` и `transcripts` (без `transcripts` вернётся `403 API005`).

В терминале, подключённом к работающему сервису, выведите список запусков, чтобы взять оба `graph_version_id` и парные `run_id`.

```sh
export KORA_STATE_DIR="$HOME/.local/share/kora/personal"
kora runs --graph classify_support --json
```

## Подготовка файла сравнения

Сохраните `comparison.json` в `$HOME/kora-tutorial` с 1–8 кейсами, подставив свои `gv_` и `run_` ID вместо примеров. Запрос ограничен 64 KiB, а каждый объект `expected` — 16 KiB и глубиной 16. Каждый ID кейса и каждый ID запуска можно использовать один раз.

```json
{
  "baseline_version_id": "gv_01J00000000000000000000001",
  "candidate_version_id": "gv_01J00000000000000000000002",
  "cases": [
    {
      "id": "late-parcel",
      "baseline_run_id": "run_01J00000000000000000000001",
      "candidate_run_id": "run_01J00000000000000000000003",
      "expected": {"topic": "delivery"}
    },
    {
      "id": "double-charge",
      "baseline_run_id": "run_01J00000000000000000000002",
      "candidate_run_id": "run_01J00000000000000000000004",
      "expected": {"topic": "billing"}
    }
  ]
}
```

Задавайте каждый `expected` до просмотра ответов кандидата. Kora проверяет полное совпадение JSON (порядок ключей объекта не важен, а порядок массивов, ключи, значения и типы вроде `true` и `1` должны совпадать строго) и отклоняет пары с разными входами или версиями кодом `422`.

## Запуск сравнения и проверка через jq

Выполните `kora eval compare` из `$HOME/kora-tutorial`, передав `comparison.json` на stdin.

```sh
cd "$HOME/kora-tutorial"
kora eval compare classify_support --namespace default < comparison.json
```

Проверьте счётчики (`Passed`, `Fixed`, `regressed`, `still passing`, `still failing`, `incomplete`) и строки по каждому кейсу. Каждая сторона получает статус `pass`, `fail`, `pending`, `running`, `failed`, `cancelled`, `missing` (результат отсутствует или истёк) или `unavailable` (данные не читаются). Если хотя бы с одной стороны нет проверенного ответа, пара получает `incomplete`.

Команда `kora eval compare` выходит с кодом `0` при любом завершённом сравнении, даже при регрессиях или падениях. Для проверки в скриптах или CI используйте `jq -e`.

```sh
kora eval compare classify_support --namespace default --json < comparison.json > report.json && \
  jq -e '.counts.regressed == 0 and .counts.incomplete == 0' report.json
```

Эта проверка вернёт `0`, даже если обе версии ошиблись на одном кейсе (`still_failing`). Чтобы требовать прохождения всех кейсов на кандидате, запустите более строгую проверку по `report.json`.

```sh
jq -e '.counts | .total > 0 and .incomplete == 0 and .candidate_passed == .total' report.json
```

В JSON-отчёте нет объектов `expected`, фактических ответов и входов запусков.

## Чего сравнение не проверяет

`kora eval compare` смотрит только на переданные сохранённые запуски. Команда не перезапускает модель, не сохраняет набор кейсов или отчёт, не ловит пропущенные кейсы и не проверяет правильность эталонов. Поскольку базовый и кандидатский запуски шли в разное время, сравнение не доказывает неизменность внешней модели или внешних данных. Проверьте все пары `still_failing` и `incomplete` перед сменой версии по умолчанию в [Релизах и откате](./releases.md).

## Командные парные оценки и эксперименты

`kora eval compare` читает готовые запуски в персональном и командном режимах. На записанном командном стенде с защищённым графом `support_topic` команды `kora eval reports` и `kora eval action` создают новые парные запуски на зафиксированном наборе до ручного решения о релизе, а `kora experiment show` и `kora experiment action` ведут синтетическую очередь слепой разметки. Примеры смотрите в [`examples/support-topic/evals/README.md`](https://github.com/realkarych/kora/blob/master/examples/support-topic/evals/README.md) и [`examples/friday-report/README.md`](https://github.com/realkarych/kora/blob/master/examples/friday-report/README.md).
