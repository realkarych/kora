import re
from hashlib import sha256
from typing import Annotated, ClassVar, Literal, Self

from pydantic import (
    AfterValidator,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)
from pydantic.config import JsonDict

from kora.ir.record import IrRecord, require_array
from kora.ir.scalars import NodeId


def _check_reference(value: str) -> str:
    if re.search(
        r"(?:^|[._-])(?:gh[pousr]_|github_pat_|sk[-_]|xox[a-z0-9]+[-_]|"
        r"AKIA|ASIA|eyJ|glpat[-_]|bearer[._-])",
        value,
        re.IGNORECASE,
    ):
        raise ValueError("expected a non-sensitive reference")
    return value


Reference = Annotated[
    str,
    StringConstraints(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$"),
    AfterValidator(_check_reference),
]


def _closed_rule(schema: JsonDict) -> None:
    properties = schema.get("properties")
    if isinstance(properties, dict):
        properties.pop("extensions", None)


class ReviewRule(IrRecord):
    model_config: ClassVar[ConfigDict] = ConfigDict(json_schema_extra=_closed_rule)

    kind: Literal["field_equals.v1"]
    task: Reference
    step: Annotated[NodeId, AfterValidator(_check_reference)]
    field: Reference
    outcomes: Annotated[
        tuple[Reference, ...],
        Field(min_length=1, max_length=32, json_schema_extra={"uniqueItems": True}),
        BeforeValidator(require_array),
    ]
    refusals: Annotated[
        tuple[Reference, ...],
        Field(max_length=32, json_schema_extra={"uniqueItems": True}),
        BeforeValidator(require_array),
    ]
    baseline: Reference

    @model_validator(mode="after")
    def check_labels(self) -> Self:
        if (
            self.extensions
            or len(set(self.outcomes)) != len(self.outcomes)
            or len(set(self.refusals)) != len(self.refusals)
            or not set(self.refusals).issubset(self.outcomes)
            or self.baseline not in self.outcomes
        ):
            raise ValueError("invalid review vocabulary")
        return self

    @property
    def digest(self) -> str:
        return sha256(self.model_dump_json().encode()).hexdigest()
