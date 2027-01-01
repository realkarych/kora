---
title: "Узлы и встроенные операции"
description: "Настройте входы и выходы агента, соберите объект через Project, объедините списки, сравните результаты и запустите feedback_report."
sidebar:
  label: "Узлы"
---

В персональном графе доступны `node.agent`, `node.transform`, `node.command`, `node.step`, `node.wait`, `node.evaluate`, `node.publish`, `branch` и `node.subgraph`. Присваивайте результат каждого вызова, кроме `branch(...)`, отдельной локальной переменной. Примеры ниже вставляйте в функцию графа. Импортируйте нужные имена из [разрешённых модулей](./dsl.md#разрешённые-импорты). О том, как связать шаги, читайте в разделе [Поток данных](./data-flow.md), а как повторить — в разделе [Повторы и подграфы](./retries.md).

## Расширения Personal

Используйте [пример с четырьмя типами узлов](./extensions.md) на верхнем уровне графа. Каждый вызов принимает идентификатор узла, `inputs` и `output_schema`. Связывайте узлы через `.output`.

| Узел | Дополнительные аргументы |
| --- | --- |
| `node.step` | `sha256`, `effect`, необязательные `secrets` и `retry`. Повторы запрещены для `non_idempotent_write` |
| `node.wait` | `event` и `timeout_seconds` от 1 до 31 536 000 |
| `node.evaluate` | `sha256`. Выход содержит поле `outcome` |
| `node.publish` | `destination` в формате `provider:alias`. Публикация имитируется локально |

## Агентные узлы

В персональном режиме `node.agent(node_id, ...)` запускает Claude Code, Codex или Pi и проверяет итоговый JSON-ответ по `output_schema`. По умолчанию агент может использовать инструменты, запускать команды и обращаться к сети даже в пустом временном каталоге. На временных шагах Personal Codex и Pi инструменты можно отключить через `tools=False`. Командные установки поддерживают Codex и Pi с отключёнными инструментами.

| Аргумент | Обязателен | По умолчанию | Правила |
| --- | --- | --- | --- |
| `harness` | Да | Нет | `Harness.CLAUDE`, `Harness.CODEX`, `Harness.PI`, либо `Claude(...)`, `Codex(...)`, `Pi(...)` в Personal. В Personal можно сочетать доступные клиенты. В Team нужен закреплённый клиент без переопределения параметров. |
| `repo`, `rev` | Нет | Временный каталог | Вместе задают [доверенный проект](./coding.md) и полный ID коммита |
| `images` | Нет | `[]` | До четырёх путей к PNG, JPEG или WebP в этом коммите |
| `skills` | Нет | `[]` | До 16 путей к файлам `SKILL.md` в этом коммите |
| `mcp` | Нет | `False` | Для доступа к серверам клиента нужно разрешение в [настройках проекта](./coding.md). Claude Code читает `~/.claude/mcp.json`. |
| `prompt` | Да | Нет | Обычная литеральная строка без шаблонных маркеров |
| `inputs` | Да | Нет | Список из 1–32 объектов `Input(name, source)`. Источником может быть `PARAMS`, `producer.port`, `select(...)` или `optional(...)`. |
| `output_schema` | Да | Нет | Подкласс `BaseModel` или `Schema` с описанием объекта JSON |
| `outputs` | Нет | `[StructuredOutput("summary")]` | Один `StructuredOutput` с любым допустимым именем порта, кроме `"session"` |
| `trigger_rule` | Нет | `TriggerRule.ALL_SUCCESS` | Если выполняется только одна из веток, укажите [правило слияния](./data-flow.md#слияния-распространение-пропусков-и-итоговый-результат) и оберните входы из веток в `optional(...)`. |
| `retry` | Нет | 1 попытка | `Retry(max_attempts=2)` разрешает две попытки с учётом первой. Максимум — три. |
| `attempt_invariant` | Нет | Не задан | Только `True` внутри тела `@subgraph` |

Если вы указали своё имя выхода в `outputs=[StructuredOutput("matches")]`, обращайтесь к нему через `search.port`. Kora сохранит имя `matches` в графе. Для выхода по умолчанию используйте `search.summary`.

Каждый агент создаёт два порта — системный `session` (`AgentSession`) и один порт `StructuredOutput` (по умолчанию `summary`). Агент получает разрешённые JSON-входы под объявленными ключами общим размером до 64 KiB, а вся конфигурация узла ограничена 64 KiB.

В Personal опустите `tool_policy`, `permission_mode`, `sandbox` и `network_policy`. Ошибка структуры IR, например список в `tool_policy`, может дать `API003` ещё до проверки совместимости, которая отклоняет корректно оформленную настройку с `IR028`. Агенты работают с правами локального пользователя. Kora не подставляет секреты графа.

Импортируйте `Codex`, `Claude` или `Pi` из `kora.harness` и передайте пустой конструктор вроде `harness=Pi()` внутри `node.agent(...)` для настроек клиента по умолчанию. Конструкторы принимают только именованные аргументы, включая необязательные `model`, `effort` (`low`, `medium`, `high` или `xhigh`) и `temperature` (от 0 до 2). У `Codex(...)` также есть параметр `disabled_features` с литеральным списком имён функций. Провайдер должен поддерживать выбранные настройки. Подписка допускает полный учёт токенов без оценки в долларах.

### Как выполнить шаг без инструментов

Задайте `tools=False`, если для ответа достаточно переданного текста, изображений или кадров из видео. Модель по-прежнему получает эти данные. Если опустить `tools` или указать `tools=True`, сохраняется обычный набор инструментов Personal. Параметр поддерживают только Codex и Pi в Personal.

Оставьте шагу временный каталог. Уберите ссылки на Git, `workspace`, навыки, серверы MCP и нативное видео. Для видео задайте `media_mode=MediaMode.FRAMES`. Чтобы шаг завершился успешно, модель должна ответить за один ход.

- **Codex** открывает изолированный диалог в режиме чтения. Kora проверяет его настройки до отправки запроса. Модели недоступны оболочка, сеть, поиск в интернете и инструмент `view_image`. Инструкции проекта, навыки, приложения и плагины отключены. Дополнительные функции можно отключить через `disabled_features`.
- **Pi** требует явного имени модели без префикса провайдера. Kora выбирает `openai-codex/<model>`, передаёт `--no-tools` и `--no-context-files`, пропускает пользовательский файл настроек Pi. До получения запроса Pi не умеет подтверждать список инструментов. Используйте проверенную установку. Kora сверяет провайдера, API и модель по событиям клиента. Если в них есть объявление или вызов инструмента, Kora отклонит ответ.

В этом примере Codex кратко пересказывает входной текст, а Pi редактирует пересказ.

```python
from pydantic import BaseModel

from kora.graph import PARAMS, Input, Runtime, graph, node
from kora.harness import GPT_5_4, Codex, Pi


class Draft(BaseModel):
    text: str


class Review(BaseModel):
    summary: str


@graph(namespace="default", runtime=Runtime.LOCAL, params=Draft)
def scratch_review() -> None:
    read = node.agent(
        "read",
        harness=Codex(tools=False),
        prompt="Summarize the supplied text without using tools.",
        inputs=[Input("data", PARAMS)],
        output_schema=Review,
    )
    _curate = node.agent(
        "curate",
        harness=Pi(model=GPT_5_4, tools=False),
        prompt="Refine the summary into one clear sentence.",
        inputs=[Input("draft", read.summary)],
        output_schema=Review,
    )
```

## Встроенные трансформации

Используйте `node.transform(node_id, op=..., ...)` или `node.command(node_id, op=..., ...)`. Оба вызова компилируются одинаково. Kora запускает встроенную операцию в изоляции, передаёт JSON на стандартный ввод и записывает канонический JSON в `report.json`.

| Аргумент | Обязателен | По умолчанию | Правила |
| --- | --- | --- | --- |
| `op` | Да | Нет | Один объект `Project`, `Merge`, `CompareSets` или `PickWinner`. Настройки в каноническом JSON должны укладываться в 64 KiB. |
| `inputs` | Да | Нет | Упорядоченный список из 1–32 объектов `Input(name, source)` |
| `output_schema` | Да | Нет | Подкласс `BaseModel` или `Schema` с описанием объекта JSON |
| `outputs` | Нет | `[StructuredOutput("output")]` | Один `StructuredOutput` с любым допустимым именем порта, кроме `"result"` |
| `trigger_rule` | Нет | `TriggerRule.ALL_SUCCESS` | Если выполняется только одна из веток, укажите [правило слияния](./data-flow.md#слияния-распространение-пропусков-и-итоговый-результат) и оберните входы из веток в `optional(...)`. |
| `retry` | Нет | 1 попытка | `Retry(max_attempts=2)` разрешает две попытки с учётом первой. Максимум — три. |
| `attempt_invariant` | Нет | Не задан | Только `True` внутри тела `@subgraph` |

Каждая трансформация создаёт два порта — системный `result` (`CommandResult`) и один порт `StructuredOutput` (по умолчанию `output`). Входной JSON ограничен 1 MiB, выходной файл — 256 KiB. Компилятор фиксирует порядок входных портов в конфигурации команды, поэтому порядок завершения предыдущих узлов на него не влияет.

### Операция project

Сохраните этот граф в `echo.py`. Компиляция работает без сети. При запущенном Personal вторая команда скопирует `hello` в `output.text` без обращения к модели.

```python
from pydantic import BaseModel

from kora.graph import PARAMS, Copy, Input, Project, Runtime, graph, node


class Message(BaseModel):
    text: str


@graph(namespace="default", runtime=Runtime.LOCAL, params=Message)
def echo_message() -> None:
    _echo = node.transform(
        "echo",
        op=Project([Copy("text", "data.text")]),
        inputs=[Input("data", PARAMS)],
        output_schema=Message,
    )
```

```sh
kora compile echo.py --format json
kora run echo.py --param 'text="hello"' --json
```

`Project` собирает объект JSON. Перечислите от 1 до 128 полей. Первым аргументом `Copy`, `Constant` или `Coalesce` укажите имя поля в результате.

```python
audit = node.transform(
    "audit",
    op=Project(
        [
            Coalesce("action", ["a.action", "b.action"]),
            Copy("source", "meta.queue"),
            Constant("version", 1),
        ]
    ),
    trigger_rule=TriggerRule.NONE_FAILED_MIN_ONE_SUCCESS,
    inputs=[
        Input("a", optional(link.output)),
        Input("b", optional(review.output)),
        Input("meta", PARAMS),
    ],
    output_schema=AuditRecord,
)
```

- `Copy(name, path)` читает весь вход (`"a"`) или вложенное поле (`"meta.queue"`). Если поле отсутствует, шаг завершается ошибкой `artifact_invalid` (`missing_field`). Явный JSON `null` сохраняется, если его допускает `output_schema`.
- `Constant(name, value)` записывает заданное значение JSON, в том числе список или вложенный объект. При компиляции Kora сверяет его с `output_schema`, учитывает `prefixItems` массива и различает целые и дробные числа.
- `Coalesce(name, paths)` читает значение ровно из одного из перечисленных входов. Укажите пути с разными именами портов. Если нет данных или активны несколько входов, шаг завершится ошибкой `artifact_invalid` (`coalesce_requires_one_input`).

### Операция merge

`Merge` объединяет массивы. Чтобы взять массив из объекта, используйте `select(...)`. Все входы обязательны (`optional(...)` запрещён). Пустые массивы тоже участвуют в операции.

Если задан `dedup_by`, даже в режиме `MergeMode.CONCAT` для каждого ключа сохраняется только первая запись в порядке входов. Для `group_count` и `distinct_count` учитываются только записи из итогового массива.

| Аргумент `Merge` | Обязателен | По умолчанию | Поведение |
| --- | --- | --- | --- |
| `mode` | Да | Нет | `MergeMode.CONCAT` (соединяет массивы в порядке входов), `MergeMode.UNION` (уникальные элементы, берется первое вхождение) или `MergeMode.INTERSECT` (элементы из всех рабочих списков, берется первое вхождение) |
| `field` | Нет | `"items"` | Ключ выходного объекта для итогового списка (нельзя назвать `"group_count"` или `"distinct_count"`) |
| `dedup_by` | Нет | Не задан | Путь через точку к непустому строковому ключу записи для дедупликации |
| `coverage` | Нет | Не задан | Имя входного порта с эталонным списком. Исключается из слияния и проверяет объединенные элементы до дедупликации на дубли (`68`), неизвестные (`67`) и пропущенные (`69`) ID. Требует минимум 2 входных порта. |
| `id` | Нет | `"id"` | Допустим только вместе с `coverage`. Путь к непустому строковому ID в объектах (для строк используется сама строка). |
| `group_count` | Нет | Не задан | Путь к непустому строковому полю. Добавляет `"group_count": {значение: количество}` в выходной объект. |
| `distinct_count` | Нет | Не задан | Путь к непустому строковому полю. Добавляет `"distinct_count": int` в выходной объект. |

```python
combine = node.transform(
    "combine",
    op=Merge(
        mode=MergeMode.CONCAT,
        coverage="reference",
        group_count="language",
        distinct_count="customer_id",
    ),
    inputs=[
        Input("reference", select(PARAMS, "messages")),
        Input("en", select(english.summary, "items")),
        Input("es", select(spanish.summary, "items")),
    ],
    output_schema=Schema(type=JsonType.OBJECT),
)
```

### Операция compare

Для поиска различий используйте `CompareSets`, а для выбора лучшей оценки — `PickWinner`. Обе операции требуют все входы и отклоняют `optional(...)`.

- `CompareSets()` принимает два массива уникальных непустых строковых ID или объектов с полем `id`. Чтобы выбрать другое поле, укажите `CompareSets(id="path")`. Результат содержит отсортированные `both`, `left_only`, `right_only` и `conflicts` (`[{"id": ..., "source": "<имя_порта>"}]`). Сравнивается только выбранное поле. Различия в других полях записи с тем же ID не попадают в `conflicts`.
- `PickWinner()` принимает минимум два входа. Каждый вход — конечное целое или вещественное число (логические значения запрещены) либо объект с числовым полем `score`. Чтобы выбрать другое поле, укажите `PickWinner(score="path")`. Результат имеет вид `{"winner": "<имя_порта>", "score": <число>}`. Побеждает наибольшая оценка, при равенстве выбирается первый порт в `inputs`.

```python
delta = node.transform(
    "delta",
    op=CompareSets(),
    inputs=[
        Input("left", select(a.summary, "ids")),
        Input("right", select(b.summary, "ids")),
    ],
    output_schema=Comparison,
)
best = node.transform(
    "best",
    op=PickWinner(),
    inputs=[Input("fast", fast_score.summary), Input("exact", exact_score.summary)],
    output_schema=Winner,
)
```

## <span id="фиксированная-команда-отчета-обратной-связи"></span>Встроенная команда feedback_report

Передайте `cmd=["python", "-m", "kora.standalone.feedback_report"]` в `node.command`, чтобы сформировать встроенный отчёт. Примеры использования — [`weekly-report`](https://github.com/realkarych/kora/blob/master/examples/weekly-report/graph.py), [`match-request`](https://github.com/realkarych/kora/blob/master/examples/match-request/graph.py) и [`compare-matches`](https://github.com/realkarych/kora/blob/master/examples/compare-matches/graph.py). Следующий шаг `node.transform` может прочитать результат из порта `.report`.

```python
_rank = node.command(
    "rank",
    cmd=["python", "-m", "kora.standalone.feedback_report"],
    inputs=[Input("data", PARAMS), Input("groups", classify.summary)],
    outputs=[StructuredOutput("report")],
    output_file="report.json",
)
```

Команда принимает только `cmd`, `inputs`, `outputs=[StructuredOutput("report")]` и `output_file="report.json"`. Добавление `retry` отклоняется с кодом `DSL011` при компиляции и `IR028` при развёртывании готового IR, даже при `Retry(max_attempts=1)`.

В Personal и локальном Team нельзя запускать произвольные программы через `cmd`. Для своей проверки в Personal используйте `node.step` и [функцию Python с закреплённым хешем](./extensions.md). В Team запускайте такую проверку отдельно.

Выберите один из четырёх наборов входов. В каждый входят `Input("data", PARAMS)` и полные выходы `.summary` агентов.

| Имена входов | Режим | Требование к схеме агента |
| --- | --- | --- |
| `data`, `groups` | Группировка по темам | В `output_schema` обязателен массив `groups`. В каждом объекте обязательно поле `topic` с ограничением через `enum` или `const`. |
| `data`, `matches` | Выбор совпадения | В `output_schema` обязателен массив строк `ids` |
| `data`, `suggestions` | Список на проверку | В `output_schema` обязателен массив строк `ids` |
| `data`, `left`, `right` | Сравнение двух агентов | Два независимых агента (по 1 попытке на каждый, без зависимости между ними) с массивом строк `ids` |

В Kora 0.1.3 группируйте сообщения только по темам `billing` и `delivery`. На `master` [еженедельный отчёт](./examples.md#еженедельный-отчёт-с-подсчётом-уникальных-клиентов) принимает до 128 идентификаторов тем из закреплённой схемы. Console показывает таблицу для отчётов до 100 тем. Более крупные отчёты доступны в **Output JSON**.

При переходе с Team 0.1.3 сначала обновите сервер, затем все локальные воркеры. Только после этого добавляйте новые темы в схему. Если в схеме указана тема `damage`, сервер отклонит запрос старого воркера с HTTP 409 ещё до запуска отчёта, даже если в текущей партии встречается только `billing`. Воркер может завершиться с ошибкой. Обновите его и проверьте исходный запуск перед повтором.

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
