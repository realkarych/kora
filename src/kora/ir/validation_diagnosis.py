from fractions import Fraction
from typing import Annotated, ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field

JsonType = Literal["string", "number", "integer", "boolean", "null", "array", "object"]
ValidationRule = Literal[
    "invalid_json",
    "type",
    "required",
    "enum",
    "const",
    "maxLength",
    "minLength",
    "minimum",
    "maximum",
    "exclusiveMaximum",
    "exclusiveMinimum",
    "multipleOf",
    "minItems",
    "maxItems",
    "uniqueItems",
    "minProperties",
    "maxProperties",
    "anyOf",
    "oneOf",
    "additionalProperties",
    "missing_input",
    "size_limit",
    "depth_limit",
    "schema_mismatch",
    "missing_output",
    "expected_one_active_input",
]
Position = Annotated[int, Field(ge=1, le=1048577)]


class ValidationDiagnosis(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(
        frozen=True, extra="forbid", strict=True, hide_input_in_errors=True
    )

    stage: Literal[
        "input_selection", "parse", "schema", "projection", "policy", "harness"
    ]
    rule: ValidationRule
    instance_path: (
        Annotated[str, Field(max_length=256, pattern=r"^(?:/(?:[ -.0-}]|~[01])*)*$")]
        | None
    ) = None
    expected: (
        Annotated[
            str,
            Field(
                max_length=128,
                pattern=(
                    r"^(?:string|number|integer|boolean|null|array|object)"
                    r"(?: \((?:maxLength|minLength|minimum|maximum|exclusiveMinimum|"
                    r"exclusiveMaximum|multipleOf|minItems|maxItems|minProperties|"
                    r"maxProperties) -?[0-9]+(?:\.[0-9]+)?(?:e[+-]?[0-9]+)?\))?$"
                ),
            ),
        ]
        | None
    ) = None
    actual: JsonType | None = None
    line: Position | None = None
    column: Position | None = None


def json_type(value: object) -> JsonType | None:
    if value is None:
        return "null"
    if type(value) is bool:
        return "boolean"
    if type(value) is int:
        return "integer"
    if type(value) in (float, Fraction):
        return "number"
    if type(value) is str:
        return "string"
    if type(value) is list:
        return "array"
    if type(value) is dict:
        return "object"
    return None


def root_object_mismatch(value: object) -> ValidationDiagnosis:
    return ValidationDiagnosis(
        stage="schema",
        rule="type",
        instance_path="",
        expected="object",
        actual=json_type(value),
    )


def pointer_child(path: str, field: str) -> str | None:
    if len(field) > 255 or not field.isascii() or not field.isprintable():
        return None
    child = path + "/" + field.replace("~", "~0").replace("/", "~1")
    return child if len(child) <= 256 else None
