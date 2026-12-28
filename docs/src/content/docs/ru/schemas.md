---
title: "Схемы и модели Pydantic"
description: "Опишите параметры запуска и результаты шагов с помощью моделей Pydantic или Schema и Property из kora.graph."
sidebar:
  label: "Схемы"
---

Опишите параметры запуска (`params`) и структурированные результаты шагов (`output_schema`) с помощью подкласса `BaseModel` из Pydantic или `Schema` из `kora.graph`. Kora читает объявления без запуска вашего кода и проверяет данные по подмножеству JSON Schema Draft 2020-12.

## Где применяются схемы

- В персональном графе без аргумента `params` у `@Graph` разрешён любой объект JSON, как при `Schema(type=JsonType.OBJECT)`.
- В графе с Git без `params` допустим только пустой объект `{}`. При отборе кандидатов можно явно задать схему `params`. Графы с подтверждением через CLI отклоняют аргумент `params`.
- Явная схема параметров должна допускать объект в корне. Читатели пространства имён видят сохранённую схему через `kora launchable-graphs`, поэтому не помещайте приватные данные в описания, заголовки и значения по умолчанию.
- Агентам и встроенным операциям в персональном графе нужен `output_schema`. В корне укажите класс модели или `Schema(type=JsonType.OBJECT)`. При компиляции Kora добавляет в схему результата `"$schema": "https://json-schema.org/draft/2020-12/schema"`.

Для обычных записей начните с `BaseModel`. Так проще описать вложенные данные и уложиться в [лимит 1 024 токена на файл](./dsl.md). Если, например, тип элемента зависит от его позиции в массиве, используйте `Schema`.

## Подмножество Pydantic BaseModel

Импортируйте только нужные символы через абсолютный `from` без псевдонимов (`from pydantic import BaseModel, ConfigDict, Field` и `from typing import Literal, Optional`). Объявляйте обычные классы верхнего уровня с прямым наследованием от `BaseModel` до функции `@Graph`. Внутри тела класса допускаются только типизированные поля, необязательный `model_config` или `pass`.

```python title="graph.py"
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field

from kora import Graph
from kora.graph import PARAMS, Input, Runtime, node
from kora.harness import Harness


class TicketItem(BaseModel):
    id: str = Field(min_length=1, max_length=64)
    priority: int = Field(default=1, ge=1, le=5)


class TicketBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    items: list[TicketItem] = Field(min_length=1, max_length=50)
    note: Optional[str] = None


class Verdict(BaseModel):
    topic: Literal["delivery", "billing"]
    confidence: float = Field(ge=0.0, le=1.0)
    reason: str | None = Field(default=None, description="Short explanation")


@Graph(namespace="default", runtime=Runtime.LOCAL, params=TicketBatch)
def classify_batch() -> None:
    _triage = node.agent(
        "triage",
        harness=Harness.CODEX,
        prompt="Classify the ticket batch as delivery or billing.",
        inputs=[Input("data", PARAMS)],
        output_schema=Verdict,
    )
```

Передавайте в аргументы имя класса модели (`params=TicketBatch`). Экземпляры моделей отклоняются.

### Поддерживаемые типы полей

| Аннотация Python | Результирующая JSON Schema | Примечание |
| --- | --- | --- |
| `str` | `{"type": "string"}` | Строка UTF-8 |
| `int` | `{"type": "integer"}` | Целое число |
| `float` | `{"type": "number"}` | Конечное число JSON |
| `bool` | `{"type": "boolean"}` | Логическое значение |
| `list[T]` | `{"type": "array", "items": ...}` | Требует один явный тип элемента |
| `Literal[v1]` | `{"const": v1, "type": ...}` | Один конечный скаляр JSON |
| `Literal[v1, v2]` | `{"enum": [v1, v2], "type": ...}` | Несколько уникальных конечных скаляров JSON |
| `Optional[T]` или `T \| None` | `{"anyOf": [T, {"type": "null"}]}` | Поддерживается только объединение с `None` |
| `OtherModel` или `"OtherModel"` | Встроенная схема объекта | Вложенные модели разворачиваются напрямую без `$defs` и `$ref` |

### Поддерживаемые ограничения Field

| Аргумент | К каким типам применяется | Поле JSON Schema | Правила |
| --- | --- | --- | --- |
| `default` или первый позиционный аргумент | Любое поле | `default` | Только конечный скаляр JSON. Для обязательного поля используйте `Field(...)`. Совмещение позиционного аргумента с `default=` вызывает `DSL016`. |
| `description` | Любое поле | `description` | Обычная строка без нулевых байтов и шаблонных маркеров |
| `title` | Любое поле | `title` | Автоматические заголовки удаляются. Явно указанный `Field(title=...)` сохраняется. |
| `min_length`, `max_length` | `str`, `list[T]` | `minLength`/`maxLength`, `minItems`/`maxItems` | Целое число от `0` до `2^64 - 1` |
| `gt`, `ge`, `lt`, `le` | `int`, `float` | `exclusiveMinimum`, `minimum`, `exclusiveMaximum`, `maximum` | Работают и на `Optional` числовых полях. Для `int` вещественный литерал должен быть целым числом по модулю меньше `2^63`. Для `float` значение должно быть конечным double. |
| `multiple_of` | `int`, `float` | `multipleOf` | Должно быть строго больше нуля |

Если вещественная граница на поле `int` в JSON-записи изменила бы точное целое значение, компилятор записывает то же точное целое, которое использует Pydantic.

## Закрытые объекты, значения по умолчанию и null

Kora добавляет `"additionalProperties": false` к каждой схеме `BaseModel`, в том числе без настроек, с `ConfigDict(extra="forbid")` или `ConfigDict(extra="ignore")`. Компилятор сортирует ключи объектов и списки `required` по алфавиту, поэтому перестановка полей модели не меняет полученную схему.

Значение по умолчанию и допустимость `null` работают раздельно.

| Объявление | В списке `required` | Допускает `null` | Поле `default` в схеме |
| --- | --- | --- | --- |
| `note: str` | Да | Нет | Отсутствует |
| `note: str \| None` | Да | Да | Отсутствует |
| `note: str \| None = None` | Нет | Да | `null` |
| `retries: int = 0` | Нет | Нет | `0` |

Когда ограничения `Field(...)` заданы на поле `Optional[T]` или `T | None`, Kora переносит их в ненулевую ветку `anyOf`.

## <span id="литеральные-словари-json-schema"></span>Schema и Property

Добавьте `Schema`, `Property` и `JsonType` в существующий импорт из `kora.graph`. Передайте `Schema(...)` прямо в `params` или `output_schema`. Каждый `Property(name, schema)` описывает одно поле. Список `required` задаёт обязательные поля и сохраняет их порядок.

Наберите `JsonType.`, чтобы увидеть доступные типы, в том числе `JsonType.NUMBER` для чисел и `JsonType.BOOLEAN` для логических значений. Если поле допускает несколько типов, перечислите их в списке, например `type=[JsonType.INTEGER, JsonType.NULL]`. В `enum` укажите сами допустимые значения, как в примере с двумя темами ниже.

```python
output_schema=Schema(
    type=JsonType.OBJECT,
    properties=[
        Property("topic", Schema(type=JsonType.STRING, enum=["billing", "delivery"])),
        Property(
            "pair",
            Schema(
                type=JsonType.ARRAY,
                prefix_items=[Schema(type=JsonType.STRING)],
                items=Schema(type=JsonType.INTEGER),
            ),
        ),
    ],
    required=["topic"],
    additional_properties=False,
)
```

Здесь поле `topic` обязательно, а `pair` можно пропустить. Если в массиве есть первый элемент, он должен быть строкой. Все последующие элементы должны быть целыми числами. `additional_properties=False` запрещает другие поля.

Используйте именованные аргументы `min_length`, `prefix_items` и `any_of` для ключей JSON Schema `minLength`, `prefixItems` и `anyOf`. Для `$defs` укажите `defs=[Property(...)]`, а для `$ref` — `ref`. Ссылаться можно только на локальные определения или контракты артефактов. Kora не загружает схемы по сети.

Если указываете `schema` (`$schema`), задайте значение `"https://json-schema.org/draft/2020-12/schema"`. Ключ `$id` допустим только в корне. В обоих вариантах схемы запрещены `pattern`, `patternProperties`, `unevaluatedItems` и `unevaluatedProperties`.

## Защитные лимиты и отклоняемые конструкции

Kora применяет структурные ограничения и проверки имён при компиляции и выполнении.

- **Ограничения размера и вложенности.** Компилятор Pydantic ограничивает вложенность глубиной 16 и число развёрнутых узлов схемы значением 2 048, а также отклоняет прямую и взаимную рекурсию. Проверка параметров во время выполнения ограничивает размер значения 4 MiB, глубину 32 и целые числа 64 битами. Проверка выходов ограничивает размер 1 MiB и глубину 16. Агентные запуски дополнительно ограничивают канонический `params` 64 KiB, а персональные агенты — суммарный вход агента 64 KiB.
- **Имена полей и классов.** Приватные поля с префиксом `_` и переопределение защищённых методов `BaseModel` (`model_validate*`, `model_dump*`) отклоняются с ошибкой `DSL016`. Не называйте модели именами встроенных типов Python (`str`, `int`, `float`, `bool`, `list`), иначе Python свяжет последующие аннотации с этим классом, тогда как статический компилятор всё равно сгенерирует примитивный тип.

Следующие конструкции отклоняются компилятором с кодом `DSL016`.

```python
class BadModels(BaseModel):
    model_config = ConfigDict(extra="allow")
    raw: dict[str, int]
    mixed: int | str
    code: str = Field(pattern="^[a-z]+$")
    renamed: str = Field(alias="other")
    items: list[str] = Field(default_factory=list)
    _secret: str
```

Также отклоняются не-JSON типы (`Any`, нетипизированный `dict`, `set`, `tuple`, `datetime`, `Decimal`, `UUID`, `bytes`, `Path`), `Field(examples=...)`, `Field(exclude=True)`, любые другие ключи `model_config`, рекурсивные модели и экземпляры вроде `params=TicketBatch(...)`. О том, как Kora проверяет совместимость типов между входами и выходами трансформаций, читайте в разделе [поток данных](./data-flow.md).
