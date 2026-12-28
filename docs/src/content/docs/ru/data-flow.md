---
title: "Поток данных, ветвления и слияния"
description: "Передавайте параметры и результаты шагов через Input, выбирайте поля, задавайте условия ветвления и объединяйте результаты."
sidebar:
  label: "Поток данных"
---

Укажите в `Input(name, source)`, какие данные нужны шагу. Например, `inputs=[Input("draft", first.summary)]` передаёт выход `summary` узла `first` под именем `draft`. Kora проверяет ссылки при компиляции и публикации.

## Параметры и входные ссылки

В `inputs` перечислите от 1 до 32 объектов `Input` в том порядке, в котором шаг должен читать данные. Для каждого укажите уникальное имя по [правилам именования узлов](./dsl.md) и один из следующих источников.

| Форма | Значение | Правила |
| --- | --- | --- |
| `PARAMS` | Все параметры запуска | Импортируйте `PARAMS` из `kora.graph`. Его нельзя оборачивать в `optional(...)` или передавать напрямую в `branch`. |
| `producer.port` | Весь выход `StructuredOutput` предыдущего узла | Используйте `agent.summary`, `transform.output`, `feedback_report.report` или `search.port`, если указали своё имя выхода в `outputs=[StructuredOutput("matches")]` |
| `select(ref, "a.b")` | Вложенное поле из `PARAMS` или `producer.port` | Импортируйте `select` из `kora.graph`. Сегменты соответствуют `[A-Za-z_][A-Za-z0-9_]*`, длина до 4 096 символов. |
| `optional(ref)` или `optional(select(ref, "a"))` | Вход из одной ветки при слиянии | Импортируйте `optional` из `kora.graph` и задайте `trigger_rule` на шаге слияния |

Системные порты (`session` у агента и `result` у трансформации) нельзя привязывать как структурированные входы в персональных графах.

Выбор пути проверяет известные объектные схемы при компиляции и возвращает `DSL003`, если путь проходит через не-объект или обращается к полю, которого нет в `properties` при `additionalProperties: false`. Во время выполнения отсутствие ключа завершает шаг ошибкой `artifact_invalid` (`missing_field`). Явное значение JSON `null` сохраняется как `null`.

## Зависимости и совместимость типов

Порядок выполнения зависит от входов и ветвлений. Kora допускает ссылки на узлы ниже по тексту, но лучше объявить их до `branch(...)`, чтобы редактор распознал имена. Зависимости не должны образовывать циклы (`DSL003`). В персональных графах нельзя задавать порядок шагов вручную. Вызов `check.after(prepare)` доступен только при подтверждении изменений Git через CLI.

Для `Project` при компиляции и публикации Kora проверяет, есть ли общие допустимые значения у исходного поля или константы и целевого поля в `output_schema`.

- Непересекающиеся типы отклоняются с кодом `IR028`, например проекция `Optional[str]` в `int` или дробный литерал `7.5` в `int`.
- Пересекающиеся типы проходят компиляцию и проверяются на конкретном значении при запуске, например `Optional[str]` в `str` или `float` в `int` (значение `7` пройдет, а `7.5` вернет ошибку).

## Сигнатуры ветвлений и цели

Импортируйте `branch` из `kora.graph`. Для двух веток используйте `when`. Чтобы проверить несколько условий по порядку, добавьте в импорт `Case` и передайте список условий в `cases`.

```python
branch(
    "choose",
    inputs=[Input("candidate", search.port)],
    when="size(inputs.candidate.ids) == 1",
    then=link,
    otherwise=review,
)
```

```python
branch(
    "route",
    inputs=[Input("result", search.summary)],
    cases=[
        Case(when="size(inputs.result.ids) == 0", then=empty),
        Case(when="size(inputs.result.ids) == 1", then=link),
    ],
    default=review,
)
```

В `cases` срабатывает первое истинное условие. Если ни одно не подошло, Kora выбирает `default`. В примере `match_request` узел получает ответ агента через `inputs=[Input("choice", match.summary)]`. Условие `when="size(inputs.choice.ids) == 1"` выбирает одну из двух финальных команд `feedback_report` через `then=link` или `otherwise=review`.

На ветвления действуют статические ограничения.

- Все входы ветвления должны быть обязательными выходами `StructuredOutput` предыдущих узлов. Ссылки `PARAMS` и `optional(...)` запрещены.
- Целью может быть переменная одного узла, список или кортеж переменных (запускаются группой), либо другой `branch(...)`, присвоенный переменной для вложенного ветвления. Внутри `@subgraph` одна из веток обязана указывать `FAIL_ATTEMPT`, см. [повторы и подграфы](./retries.md).
- Каждый целевой узел может входить только в одну целевую группу ветвления. Повторное использование одного узла в разных ветках или разных `branch` отклоняется.
- Невыбранные цели пропускаются с нулем попыток.

## Выражения CEL и лимиты

Предикаты ветвления выполняются в проверяемом вычислителе CEL над `inputs.<имя_порта>` и должны иметь тип `bool`. Максимальная длина выражения — 4 096 символов Unicode, глубина AST — 32, не более 4 comprehensions с максимальной глубиной вложенности 2.

| Категория | Поддерживаемый синтаксис |
| --- | --- |
| Сравнение и логика | `==`, `!=`, `<`, `<=`, `>`, `>=`, `&&`, `\|\|`, `!`, `in`, тернарный `a ? b : c`, `has(inputs.x.field)` |
| Арифметика и доступ | `+`, `-`, `*`, `/`, `%`, `.field`, `[index]` |
| Строки и регулярные выражения | `s.contains(sub)`, `s.startsWith(pre)`, `s.endsWith(suf)`, `s.matches(re)` |
| Коллекции и макросы | `size(x)` или `x.size()` для коллекций (для `str` ошибка `IR011`), `all`, `exists`, `exists_one`, `map`, `filter` |
| Преобразования типов | `int`, `uint`, `double`, `string`, `bytes`, `duration`, `timestamp` |

Перед вычислением Kora проецирует только те данные, которые читает выражение, в жестких лимитах. Превышение любого предела завершает ветвление ошибкой `cel_bound_exceeded` еще до выбора цели, а последующие ветки получают статус `upstream_failed`.

| Предел | Ограничение | Причина в приватном логе |
| --- | --- | --- |
| Всего спроецированных значений (включая контейнеры) | 256 значений | `values_limit_256` |
| Компактный JSON в байтах | 4 096 байт UTF-8 | `bytes_limit_4096` |
| Элементов в одном объекте или списке | 1 000 элементов | `items_limit_1000` |
| Длина одной строки | 16 384 байта UTF-8 | `string_bytes_limit_16384` |
| Глубина вложенности | 32 уровня | `depth_limit_32` |

Передавайте во вход ветвления `select(producer.port, "ids")`, если выражению нужно только одно компактное поле, чтобы остальные поля крупного объекта не расходовали лимит в 256 значений и 4 096 байт.

## Слияния, распространение пропусков и итоговый результат

По умолчанию действует `trigger_rule=TriggerRule.ALL_SUCCESS`. Чтобы объединить ветки, из которых выполняется только одна, импортируйте `TriggerRule` из `kora.policy`. Для `trigger_rule` выберите `TriggerRule.NONE_FAILED_MIN_ONE_SUCCESS` или `TriggerRule.ONE_SUCCESS` и оберните входы из этих веток в `optional(...)`.

- Пропускаться могут только невыбранные ветки. Перед запуском слияния все его предшественники должны перейти в конечное состояние.
- Упавший или отмененный производитель блокирует слияние даже при `trigger_rule=TriggerRule.ONE_SUCCESS`, переводя узел в `upstream_failed`.
- Пропуск распространяется по обязательным зависимостям и проходит через слияние, если пропущены все его предшественники.
- Статический анализ маршрутов отклоняет графы, где обязательные входы узла не могут одновременно выполниться ни на одном пути (`IR028`), где `optional(...)` обернут вокруг гарантированно выполняющегося узла, или где какой-то путь завершается без единого успешного узла данных.

При успешном завершении команда `kora result run_ID` возвращает `StructuredOutput` завершенного стока (успешного узла данных, у которого нет выполненных потребителей). Если на одном маршруте завершилось несколько стоков, Kora выбирает узел с лексикографически первым ID.

## Полный пример с тремя ветками

Этот персональный граф разбирает три случая по числу совпадений от агента и сводит сработавшую ветку в один итоговый объект.

```python title="graph.py"
from pydantic import BaseModel

from kora import Graph
from kora.graph import (
    PARAMS,
    Case,
    Coalesce,
    Constant,
    Input,
    Project,
    Runtime,
    branch,
    node,
    optional,
    select,
)
from kora.harness import Harness
from kora.policy import TriggerRule


class Matches(BaseModel):
    ids: list[str]


class Outcome(BaseModel):
    route: str


@Graph(namespace="default", runtime=Runtime.LOCAL)
def triage_matches() -> None:
    search = node.agent(
        "search",
        harness=Harness.CODEX,
        prompt="Return all matching ticket IDs.",
        inputs=[Input("tickets", select(PARAMS, "tickets"))],
        output_schema=Matches,
    )
    empty = node.transform(
        "empty",
        op=Project([Constant("route", "new_ticket")]),
        inputs=[Input("m", search.summary)],
        output_schema=Outcome,
    )
    single = node.transform(
        "single",
        op=Project([Constant("route", "link")]),
        inputs=[Input("m", search.summary)],
        output_schema=Outcome,
    )
    many = node.transform(
        "many",
        op=Project([Constant("route", "review")]),
        inputs=[Input("m", search.summary)],
        output_schema=Outcome,
    )
    branch(
        "route",
        inputs=[Input("ids", select(search.summary, "ids"))],
        cases=[
            Case(when="size(inputs.ids) == 0", then=empty),
            Case(when="size(inputs.ids) == 1", then=single),
        ],
        default=many,
    )
    _final = node.transform(
        "final",
        op=Project([Coalesce("route", ["a.route", "b.route", "c.route"])]),
        trigger_rule=TriggerRule.NONE_FAILED_MIN_ONE_SUCCESS,
        inputs=[
            Input("a", optional(empty.output)),
            Input("b", optional(single.output)),
            Input("c", optional(many.output)),
        ],
        output_schema=Outcome,
    )
```

## Частые ошибки потока данных

| Этап и код | Причина | Исправление |
| --- | --- | --- |
| Компиляция `DSL003` | Неизвестный производитель, неверный порт (например `.session`), некорректный путь, `optional(PARAMS)` или цикл | Проверьте имена переменных и портов `StructuredOutput`, уберите цикл |
| Компиляция `IR028` | `optional(...)` без `trigger_rule` слияния, несовместимые обязательные входы из разных веток или путь без стока | Добавьте `trigger_rule=TriggerRule.NONE_FAILED_MIN_ONE_SUCCESS` или согласуйте ветки и зависимости |
| Выполнение `artifact_invalid` | `missing_field` при чтении пути или `coalesce_requires_one_input` в слиянии | Проверьте ключи входного JSON и убедитесь, что активна ровно одна ветка |
| Выполнение `cel_bound_exceeded` | Проекция входа ветвления превысила 256 значений или 4 096 байт | Сузьте вход ветвления через `select(...)` или сократите список |

Как находить приватные причины сбоев в `service.log`, описано в разделе [устранение неполадок](./troubleshoot.md).
