---
title: "Schemas and Pydantic models"
description: "Declare params and output_schema with literal JSON Schema dicts or Kora's static Pydantic BaseModel subset."
sidebar:
  label: "Schemas"
---

Kora validates run parameters (`params`) and structured node outputs (`output_schema`) against a Draft 2020-12 JSON Schema subset. You can write either a literal Python dict or a Pydantic `BaseModel` subclass. Both lower statically at compile time without executing author code.

## Where schemas apply

- `@graph(params=...)` is optional. Omitting `params` keeps the open `{"type": "object"}` schema. Any explicit root schema must allow a JSON object. Namespace readers can inspect the saved parameter schema via `kora launchable-graphs`, so keep descriptions, titles, and defaults free of private data.
- `output_schema=...` is required on personal agents and built-in transforms (`op=`). The root schema must have `"type": "object"`. The compiler automatically adds `"$schema": "https://json-schema.org/draft/2020-12/schema"` on `output_schema`.

Because `BaseModel` declarations use far fewer tokens than equivalent nested dicts, switching to Pydantic models is the primary way to stay under the 1,024-token file limit described in [the Python DSL reference](./dsl.md).

## Pydantic BaseModel subset

Import only the symbols your models need using unaliased `from` imports (`from pydantic import BaseModel, ConfigDict, Field` and `from typing import Literal, Optional`). Declare plain top-level classes inheriting directly from `BaseModel` before `@graph`, containing only typed field annotations, an optional `model_config`, or `pass`.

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

Pass the model class name (`params=TicketBatch`). Model instances are rejected.

### Supported field types

| Python annotation | Lowered JSON Schema | Notes |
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

| Keyword | Applies to | Lowered keyword | Rules |
| --- | --- | --- | --- |
| `default` or first positional arg | Any field | `default` | Finite JSON scalar only. Use `Field(...)` for a required field. Combining a positional argument with `default=` raises `DSL016`. |
| `description` | Any field | `description` | Plain string with no NUL bytes or template markers |
| `title` | Any field | `title` | Auto-generated titles are stripped. Explicit `Field(title=...)` is preserved. |
| `min_length`, `max_length` | `str`, `list[T]` | `minLength`/`maxLength`, `minItems`/`maxItems` | Integer from `0` through `2^64 - 1` |
| `gt`, `ge`, `lt`, `le` | `int`, `float` | `exclusiveMinimum`, `minimum`, `exclusiveMaximum`, `maximum` | Allowed on `Optional` numeric fields too. On `int`, float literals must be whole numbers with magnitude below `2^63`. On `float`, values must be finite doubles. |
| `multiple_of` | `int`, `float` | `multipleOf` | Must be strictly positive |

When a floating-point bound on an `int` field would lose its exact whole-number spelling in JSON, the compiler emits the exact integer value that Pydantic uses.

## Closed objects, defaults, and null

Every lowered `BaseModel` emits `"additionalProperties": false`. This applies to default `BaseModel`, `ConfigDict(extra="forbid")`, and `ConfigDict(extra="ignore")`. The compiler sorts object keys and `required` lists alphabetically, so reordering fields inside a class leaves the IR digest unchanged.

Default values and `None` annotations behave distinctly in JSON Schema.

| Declaration | In `required` | Accepts `null` | Lowered `default` |
| --- | --- | --- | --- |
| `note: str` | Yes | No | Omitted |
| `note: str \| None` | Yes | Yes | Omitted |
| `note: str \| None = None` | No | Yes | `null` |
| `retries: int = 0` | No | No | `0` |

When `Field(...)` constraints appear on an `Optional[T]` or `T | None` field, Kora attaches those constraints to the non-null branch of `anyOf`.

## Literal JSON Schema dicts

You can also pass a Draft 2020-12 JSON Schema dict literal directly to `params` or `output_schema`. Dict literals preserve author key order.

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

Standard schema validation rejects four keywords across both literal and lowered schemas (`pattern`, `patternProperties`, `unevaluatedItems`, and `unevaluatedProperties`). If you include `$schema`, it must equal `"https://json-schema.org/draft/2020-12/schema"`. Place `$id` only at the root schema. Keep `$ref` local to declared definitions or artifact contracts because Kora never fetches remote schemas.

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
