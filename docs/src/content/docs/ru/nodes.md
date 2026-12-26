---
title: "Узлы и встроенные операции"
description: "Справочник API для node.agent, node.transform, node.command(op=...) и фиксированной команды feedback_report."
sidebar:
  label: "Узлы"
---

Персональные графы собираются из узлов `node.agent`, встроенных операций `node.transform` (псевдоним `node.command(..., op=...)`), `branch`, `node.subgraph` и фиксированной команды `feedback_report`. Результат каждого вызова узла, кроме `branch(...)`, присваивается уникальной локальной переменной. Правила передачи данных описаны в разделе [поток данных](./data-flow.md), а повторы — в разделе [повторы и подграфы](./retries.md).

## Агентные узлы

`node.agent(node_id, ...)` запускает один ход Codex или Pi без инструментов и проверяет JSON-ответ по `output_schema`.

| Аргумент | Обязателен | По умолчанию | Правила |
| --- | --- | --- | --- |
| `harness` | Да | Нет | `"codex"` или `"pi"`. У всех агентов графа поле `harness` должно совпадать с запущенным сервисом Codex или Pi (иначе `IR018`). |
| `prompt` | Да | Нет | Обычная литеральная строка без шаблонных маркеров |
| `inputs` | Да | Нет | Словарь от 1 до 32 именованных входов (`$params`, `producer.port`, `select(...)` или `optional(...)`) |
| `output_schema` | Да | Нет | Словарь объектной JSON Schema или подкласс `BaseModel` |
| `output` | Нет | `{"summary": StructuredOutput}` | Одно пользовательское имя порта `StructuredOutput`, отличное от `"session"` |
| `trigger_rule` | Нет | `"all_success"` | `"all_success"`, `"none_failed_min_one_success"` или `"one_success"` |
| `retry` | Нет | 1 попытка | Словарь политики повтора шага (от 1 до 3 попыток) |
| `attempt_invariant` | Нет | Не задан | Только `True` внутри тела `@subgraph` |

Каждый агент создает два порта — системный `session` (`AgentSession`) и один порт `StructuredOutput` (по умолчанию `summary`). Агент получает разрешенные JSON-входы под объявленными ключами общим размером до 64 KiB, а вся конфигурация узла ограничена 64 KiB.

Персональные агенты работают строго без инструментов. Поля `tool_policy`, `permission_mode`, `sandbox` и `network_policy` указывать нельзя. Даже ограничительная настройка любого из этих полей блокирует развертывание с ошибкой `IR028`. Секреты и выполнение команд оболочки недоступны.

## Встроенные трансформации

`node.transform(node_id, ...)` и `node.command(node_id, op=..., ...)` взаимозаменяемы и дают идентичный IR. Оба варианта запускают закрепленную встроенную операцию Kora в изоляции, передавая JSON на stdin и записывая канонический JSON в `report.json`.

| Аргумент | Обязателен | По умолчанию | Правила |
| --- | --- | --- | --- |
| `op` | Да | Нет | `"project"`, `"merge"` или `"compare"` |
| `inputs` | Да | Нет | Словарь от 1 до 32 именованных входов |
| `spec` | Да | Нет | Литеральный словарь настроек для выбранного `op`, до 64 KiB в каноническом JSON |
| `output_schema` | Да | Нет | Словарь объектной JSON Schema или подкласс `BaseModel` |
| `output` | Нет | `{"output": StructuredOutput}` | Одно пользовательское имя порта `StructuredOutput`, отличное от `"result"` |
| `trigger_rule` | Нет | `"all_success"` | `"all_success"`, `"none_failed_min_one_success"` или `"one_success"` |
| `retry` | Нет | 1 попытка | Словарь политики повтора шага (от 1 до 3 попыток) |
| `attempt_invariant` | Нет | Не задан | Только `True` внутри тела `@subgraph` |

Каждая трансформация создает два порта — системный `result` (`CommandResult`) и один порт `StructuredOutput` (по умолчанию `output`). Входной JSON ограничен 1 MiB, выходной файл — 256 KiB. Компилятор фиксирует порядок входных портов в конфигурации команды, поэтому порядок завершения предыдущих узлов на него не влияет.

### Операция project

`op="project"` собирает JSON-объект из 1–128 выходных полей. Каждое значение в `spec` задается одним из трех способов.

```python
audit = node.transform(
    "audit",
    op="project",
    trigger_rule="none_failed_min_one_success",
    inputs={
        "a": optional(link.output),
        "b": optional(review.output),
        "meta": "$params",
    },
    spec={
        "action": {"coalesce": ["a.action", "b.action"]},
        "source": "meta.queue",
        "version": {"literal": 1},
    },
    output_schema=AuditRecord,
)
```

- **Путь от порта** (`"meta.queue"` или `"a"`) читает объявленный вход или вложенное поле объекта. Отсутствующее поле завершает шаг ошибкой `artifact_invalid` (`missing_field`). Явный JSON `null` сохраняется как `null`, если его допускает `output_schema`.
- **Литерал** (`{"literal": value}`) подставляет константу JSON, проверяемую при компиляции на соответствие `output_schema` (включая кортежи `prefixItems` и отличие целого числа от дробного).
- **Coalesce** (`{"coalesce": ["a.action", "b.action"]}`) выбирает значение из разных объявленных входных портов. При выполнении присутствовать должен ровно один перечисленный порт. Ноль активных портов или несколько активных портов завершают шаг ошибкой `artifact_invalid` (`coalesce_requires_one_input`).

### Операция merge

`op="merge"` объединяет массивы. Если предыдущий узел возвращает объект, выберите поле-массив через `select(...)`. Все входы обязательны (`optional(...)` запрещен). Пустые списки полноценно участвуют в операции.

| Ключ `spec` | Обязателен | По умолчанию | Поведение |
| --- | --- | --- | --- |
| `mode` | Да | Нет | `"concat"` (сохраняет порядок и повторы), `"union"` (уникальные элементы, берется первое вхождение) или `"intersect"` (элементы из всех рабочих списков, берется первое вхождение) |
| `field` | Нет | `"items"` | Ключ выходного объекта для итогового списка (нельзя назвать `"group_count"` или `"distinct_count"`) |
| `dedup_by` | Нет | Не задан | Путь через точку к непустому строковому ключу записи для дедупликации |
| `coverage` | Нет | Не задан | Имя входного порта с эталонным списком. Исключается из слияния и проверяет объединенные элементы до дедупликации на дубли (`68`), неизвестные (`67`) и пропущенные (`69`) ID. Требует минимум 2 входных порта. |
| `id` | Нет | `"id"` | Допустим только вместе с `coverage`. Путь к непустому строковому ID в объектах (для строк используется сама строка). |
| `group_count` | Нет | Не задан | Путь к непустому строковому полю. Добавляет `"group_count": {значение: количество}` в выходной объект. |
| `distinct_count` | Нет | Не задан | Путь к непустому строковому полю. Добавляет `"distinct_count": int` в выходной объект. |

```python
combine = node.transform(
    "combine",
    op="merge",
    inputs={
        "reference": select("$params", "messages"),
        "en": select(english.summary, "items"),
        "es": select(spanish.summary, "items"),
    },
    spec={
        "mode": "concat",
        "coverage": "reference",
        "group_count": "language",
        "distinct_count": "customer_id",
    },
    output_schema={"type": "object"},
)
```

### Операция compare

`op="compare"` требует наличия всех входных портов (`optional(...)` запрещен) и поддерживает два режима.

- **`mode="sets"`** принимает ровно 2 списка уникальных непустых строковых ID или объектов с ключом `id` (переопределяется через `"id": "path"`). Возвращает отсортированные `both`, `left_only`, `right_only` и `conflicts` (`[{"id": ..., "source": "<имя_порта>"}]`). Сравнивается только выбранный ключ, поэтому изменение прочих полей записи с тем же ID не попадает в `conflicts`.
- **`mode="winner"`** принимает минимум 2 входа — конечные целые или вещественные числа (логические значения отклоняются) либо объекты с числовым полем `score` (переопределяется через `"score": "path"`). Возвращает `{"winner": "<имя_порта>", "score": <число>}`. Побеждает наибольшее значение, при равенстве выбирается первый объявленный порт в `inputs`.

```python
delta = node.transform(
    "delta",
    op="compare",
    inputs={
        "left": select(a.summary, "ids"),
        "right": select(b.summary, "ids"),
    },
    spec={"mode": "sets"},
    output_schema=Comparison,
)
best = node.transform(
    "best",
    op="compare",
    inputs={"fast": fast_score.summary, "exact": exact_score.summary},
    spec={"mode": "winner"},
    output_schema=Winner,
)
```

## Фиксированная команда отчета обратной связи

Закрепленная команда `cmd=["python", "-m", "kora.standalone.feedback_report"]` обслуживает фиксированные персональные отчеты из примеров [`weekly-report`](https://github.com/realkarych/kora/blob/master/examples/weekly-report/graph.py), [`match-request`](https://github.com/realkarych/kora/blob/master/examples/match-request/graph.py) и [`compare-matches`](https://github.com/realkarych/kora/blob/master/examples/compare-matches/graph.py). Последующий узел `node.transform` может читать ее порт `.report`.

```python
_rank = node.command(
    "rank",
    cmd=["python", "-m", "kora.standalone.feedback_report"],
    inputs={"data": "$params", "groups": classify.summary},
    output={"report": StructuredOutput},
    output_file="report.json",
)
```

Команда принимает строго аргументы `cmd`, `inputs`, `output={"report": StructuredOutput}` и `output_file="report.json"`. Добавление `retry` отклоняется с кодом `DSL011` при компиляции и `IR028` при развертывании готового IR, даже при `max_attempts=1`.

Поддерживаются четыре набора входных ключей, каждый с привязкой `"data": "$params"` и полными выходами `.summary` агентов.

| Ключи `inputs` | Режим | Требование к схеме агента |
| --- | --- | --- |
| `data`, `groups` | Группировка по темам | В `output_schema` обязателен массив `groups`, где каждый объект требует `topic` с ограничением `"billing"` и/или `"delivery"` через `enum` или `const` (иначе `IR028`) |
| `data`, `matches` | Выбор совпадения | В `output_schema` обязателен массив строк `ids` |
| `data`, `suggestions` | Список на проверку | В `output_schema` обязателен массив строк `ids` |
| `data`, `left`, `right` | Сравнение двух агентов | Два независимых агента (по 1 попытке на каждый, без зависимости между ними) с массивом строк `ids` |

Ошибки проверки возвращают фиксированные коды выхода и причины сбоя без вывода приватного текста сообщений.

| Код выхода | Причина | Значение |
| --- | --- | --- |
| `65` | `invalid_report_input` | Невалидный JSON, структура, размер или формат поля |
| `66` | `invalid_topic` | Неподдерживаемая тема (в событиях `invalid_topic` также используется при повторе темы) |
| `67` | `unknown_message_id` | Группа ссылается на ID вне входного пакета |
| `68` | `duplicate_message_id` | Повторяющийся ID сообщения во входе или распределении |
| `69` | `missing_message_id` | Входное сообщение не попало ни в одну группу |
| `70` | `duplicate_topic` | Несколько групп используют одну и ту же тему |
| `71` | `unknown_candidate_id` | В ответе указан ID вне списка `items` |
| `72` | `duplicate_candidate_id` | Повторяющийся ID кандидата в `items` или в одном ответе |
