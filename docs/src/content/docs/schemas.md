---
title: "Schemas and Pydantic models"
description: "Define run parameters and step outputs with Pydantic models or Schema and Property from kora.graph."
sidebar:
  label: "Schemas"
---

Use a Pydantic `BaseModel` subclass or a `Schema` from `kora.graph` for run parameters (`params`) and structured step results (`output_schema`). Kora reads these declarations without running your code and checks the data against a subset of JSON Schema Draft 2020-12.

## Where schemas apply

- In a personal graph, omitting `params` from `@Graph` allows any JSON object, just like `Schema(type=JsonType.OBJECT)`.
- In a Git graph, omitting `params` allows only the empty object `{}`. Candidate selection accepts an explicit `params` schema. CLI approval graphs reject the `params` argument.
- An explicit parameter schema must allow an object at the root. Namespace readers can see the saved schema through `kora launchable-graphs`, so keep private data out of descriptions, titles, and defaults.
- Personal agents and built-in transforms require `output_schema`. Use a model class or `Schema(type=JsonType.OBJECT)` at the root. Kora adds `"$schema": "https://json-schema.org/draft/2020-12/schema"` to the compiled output schema.

Start with `BaseModel` for ordinary records. It keeps nested schemas short and helps you stay within the [1,024-token file limit](./dsl.md). Use `Schema` for details such as different types at different array positions.

## Pydantic BaseModel subset

Import only the symbols your models need using unaliased `from` imports (`from pydantic import BaseModel, ConfigDict, Field` and `from typing import Literal, Optional`). Declare plain top-level classes inheriting directly from `BaseModel` before `@Graph`, containing only typed field annotations, an optional `model_config`, or `pass`.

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

Pass the model class name (`params=TicketBatch`). Model instances are rejected.

### Supported field types

| Python annotation | Compiled JSON Schema | Notes |
| --- | --- | --- |
| `str` | `{"type": "string"}` | Plain UTF-8 string |
| `int` | `{"type": "integer"}` | Integer scalar |
| `float` | `{"type": "number"}` | Finite JSON number |
| `bool` | `{"type": "boolean"}` | Boolean scalar |
| `list[T]` | `{"type": "array", "items": ...}` | Requires one explicit element type |
| `Literal[v1]` | `{"const": v1, "type": ...}` | Single unique finite JSON scalar |
| `Literal[v1, v2]` | `{"enum": [v1, v2], "type": ...}` | Multiple unique finite JSON scalars |
| `Optional[T]` or `T \| None` | `{"anyOf": [T, {"type": "null"}]}` | Only `T` with `None` is supported |
| `OtherModel` or `"OtherModel"` | Inlined object schema | Nested models inline directly with no `$defs` or `$ref` |

### Supported Field constraints

| Keyword | Applies to | JSON Schema keyword | Rules |
| --- | --- | --- | --- |
| `default` or first positional arg | Any field | `default` | Finite JSON scalar only. Use `Field(...)` for a required field. Combining a positional argument with `default=` raises `DSL016`. |
| `description` | Any field | `description` | Plain string with no NUL bytes or template markers |
| `title` | Any field | `title` | Auto-generated titles are stripped. Explicit `Field(title=...)` is preserved. |
| `min_length`, `max_length` | `str`, `list[T]` | `minLength`/`maxLength`, `minItems`/`maxItems` | Integer from `0` through `2^64 - 1` |
| `gt`, `ge`, `lt`, `le` | `int`, `float` | `exclusiveMinimum`, `minimum`, `exclusiveMaximum`, `maximum` | Allowed on `Optional` numeric fields too. On `int`, float literals must be whole numbers with magnitude below `2^63`. On `float`, values must be finite doubles. |
| `multiple_of` | `int`, `float` | `multipleOf` | Must be strictly positive |

When a floating-point bound on an `int` field would lose its exact whole-number spelling in JSON, the compiler emits the exact integer value that Pydantic uses.

## Closed objects, defaults, and null

Kora adds `"additionalProperties": false` to every `BaseModel` schema, including models with no configuration, `ConfigDict(extra="forbid")`, or `ConfigDict(extra="ignore")`. It sorts object keys and `required` lists alphabetically, so reordering model fields leaves the compiled schema unchanged.

Default values and `None` annotations behave distinctly in JSON Schema.

| Declaration | In `required` | Accepts `null` | JSON Schema `default` |
| --- | --- | --- | --- |
| `note: str` | Yes | No | Omitted |
| `note: str \| None` | Yes | Yes | Omitted |
| `note: str \| None = None` | No | Yes | `null` |
| `retries: int = 0` | No | No | `0` |

When `Field(...)` constraints appear on an `Optional[T]` or `T | None` field, Kora attaches those constraints to the non-null branch of `anyOf`.

## <span id="literal-json-schema-dicts"></span>Schema and Property

Add `Schema`, `Property`, and `JsonType` to your existing `kora.graph` import. Write `Schema(...)` directly in `params` or `output_schema`. Each `Property(name, schema)` describes a field. The `required` list decides which fields must be present and keeps the order you give it.

Type `JsonType.` to see the available types, including `JsonType.NUMBER` for numbers and `JsonType.BOOLEAN` for true or false. For a field that accepts several types, use a list such as `type=[JsonType.INTEGER, JsonType.NULL]`. In `enum`, list the actual values your data may contain, such as the two topic labels below.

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

Here `topic` is required and `pair` is optional. If the array has a first item, it must be a string. Any later items must be integers. `additional_properties=False` rejects other fields.

Use named arguments such as `min_length`, `prefix_items`, and `any_of` for JSON Schema's `minLength`, `prefixItems`, and `anyOf`. Use `defs=[Property(...)]` for `$defs` and `ref` for `$ref`. References must point to local definitions or artifact contracts. Kora never fetches remote schemas.

If you set `schema` (`$schema`), use `"https://json-schema.org/draft/2020-12/schema"`. Put `$id` only at the root. Both forms of schema reject `pattern`, `patternProperties`, `unevaluatedItems`, and `unevaluatedProperties`.

## Protections and refused forms

Kora enforces structural and naming protections statically and at runtime.

- **Expansion bounds.** Pydantic lowering caps nesting at depth 16 and expanded schema nodes at 2,048, and rejects direct or mutual recursion. Runtime parameter validation enforces a 4 MiB value cap, depth 32, and 64-bit integers. Runtime output validation enforces a 1 MiB value cap and depth 16. Agent runs also cap canonical `params` at 64 KiB, and personal agents cap combined agent inputs at 64 KiB.
- **Field and class naming.** Private `_`-prefixed fields and overrides of protected `BaseModel` methods (`model_validate*`, `model_dump*`) fail with `DSL016`. Avoid naming a model after a Python built-in such as `str`, `int`, `float`, `bool`, or `list` because Python resolves later annotations to that class while Kora still lowers the built-in primitive.

The fragments below are all refused during compilation with `DSL016`.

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

Non-JSON types (`Any`, untyped `dict`, `set`, `tuple`, `datetime`, `Decimal`, `UUID`, `bytes`, `Path`), `Field(examples=...)`, `Field(exclude=True)`, other `model_config` keys, recursive models, and model instances like `params=TicketBatch(...)` are also refused. For how Kora checks schema overlap across transform inputs and outputs, see [data flow](./data-flow.md).
