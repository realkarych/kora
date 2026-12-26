---
title: "Схемы и модели Pydantic"
description: "Объявление params и output_schema с помощью словарей JSON Schema или статического подмножества Pydantic BaseModel."
sidebar:
  label: "Схемы"
---

Kora проверяет входные параметры запуска (`params`) и структурированные выходы узлов (`output_schema`) по подмножеству JSON Schema Draft 2020-12. Схему можно описать литеральным словарем Python или классом `BaseModel` из Pydantic. Оба варианта разбираются статически на этапе компиляции без запуска кода автора.

## Где применяются схемы

- Аргумент `@graph(params=...)` необязателен. Если его опустить, сохраняется открытая схема `{"type": "object"}`. Любая явно заданная корневая схема должна допускать JSON-объект. Читатели пространства имен видят сохраненную схему параметров через `kora launchable-graphs`, поэтому не помещайте в описания, заголовки и значения по умолчанию приватные данные.
- Аргумент `output_schema=...` обязателен для персональных агентов и встроенных трансформаций (`op=`). Корневая схема обязана иметь `"type": "object"`. Компилятор автоматически добавляет `"$schema": "https://json-schema.org/draft/2020-12/schema"` в `output_schema`.

Классы `BaseModel` расходуют заметно меньше токенов, чем эквивалентные вложенные словари, поэтому переход на Pydantic помогает уложиться в лимит 1 024 токена на файл из [спецификации Python DSL](./dsl.md).

## Подмножество Pydantic BaseModel

Импортируйте только нужные символы через абсолютный `from` без псевдонимов (`from pydantic import BaseModel, ConfigDict, Field` и `from typing import Literal, Optional`). Объявляйте обычные классы верхнего уровня с прямым наследованием от `BaseModel` до функции `@graph`. Внутри тела класса допускаются только типизированные поля, необязательный `model_config` или `pass`.

```python title="graph.py"
from typing import Literal, Optional

from kora import graph, node
from pydantic import BaseModel, ConfigDict, Field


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


@graph(namespace="default", runtime="local", params=TicketBatch)
def classify_batch():
    triage = node.agent(
        "triage",
        harness="codex",
        prompt="Classify the ticket batch as delivery or billing.",
        inputs={"data": "$params"},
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

Любой скомпилированный `BaseModel` получает `"additionalProperties": false`. Это правило действует для обычного `BaseModel`, для `ConfigDict(extra="forbid")` и для `ConfigDict(extra="ignore")`. Компилятор сортирует ключи объектов и списки `required` по алфавиту, поэтому перестановка полей внутри класса не меняет хеш IR.

Значение по умолчанию и допустимость `null` работают раздельно.

| Объявление | В списке `required` | Допускает `null` | Поле `default` в схеме |
| --- | --- | --- | --- |
| `note: str` | Да | Нет | Отсутствует |
| `note: str \| None` | Да | Да | Отсутствует |
| `note: str \| None = None` | Нет | Да | `null` |
| `retries: int = 0` | Нет | Нет | `0` |

Когда ограничения `Field(...)` заданы на поле `Optional[T]` или `T | None`, Kora переносит их в ненулевую ветку `anyOf`.

## Литеральные словари JSON Schema

В `params` и `output_schema` можно передать литеральный словарь Draft 2020-12 напрямую. В этом случае сохраняется авторский порядок ключей.

```python
output_schema={
    "type": "object",
    "properties": {
        "topic": {"type": "string", "enum": ["billing", "delivery"]},
        "pair": {
            "type": "array",
            "prefixItems": [{"type": "string"}],
            "items": {"type": "integer"},
        },
    },
    "required": ["topic"],
    "additionalProperties": False,
}
```

Стандартный валидатор схем запрещает четыре ключевых слова как в словарях, так и в скомпилированных моделях (`pattern`, `patternProperties`, `unevaluatedItems` и `unevaluatedProperties`). Если указано `$schema`, оно обязано совпадать с `"https://json-schema.org/draft/2020-12/schema"`. Ключ `$id` допускается только в корне схемы. Ссылки `$ref` могут вести только на локальные определения или объявленные контракты артефактов, внешние схемы по сети не загружаются.

## Защитные лимиты и отклоняемые конструкции

Kora применяет структурные ограничения и проверки имен при компиляции и выполнении.

- **Пределы развертывания.** Компилятор Pydantic ограничивает вложенность глубиной 16 и число развернутых узлов схемы значением 2 048, а также отклоняет прямую и взаимную рекурсию. Проверка параметров во время выполнения ограничивает размер значения 4 MiB, глубину 32 и целые числа 64 битами. Проверка выходов ограничивает размер 1 MiB и глубину 16. Агентные запуски дополнительно ограничивают канонический `params` 64 KiB, а персональные агенты — суммарный вход агента 64 KiB.
- **Имена полей и классов.** Приватные поля с префиксом `_` и переопределение защищенных методов `BaseModel` (`model_validate*`, `model_dump*`) отклоняются с ошибкой `DSL016`. Не называйте модели именами встроенных типов Python (`str`, `int`, `float`, `bool`, `list`), иначе Python свяжет последующие аннотации с этим классом, тогда как статический компилятор все равно сгенерирует примитивный тип.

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
