import re
from hashlib import sha256
from typing import Annotated, ClassVar, Literal, Self

from pydantic import (
    MISSING,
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


class CriticalPair(IrRecord):
    model_config: ClassVar[ConfigDict] = ConfigDict(json_schema_extra=_closed_rule)

    expected: Reference
    observed: Reference

    @model_validator(mode="after")
    def check_pair(self) -> Self:
        if self.extensions or self.expected == self.observed:
            raise ValueError("expected a critical mismatch")
        return self


def _distinct(outcomes: tuple[str, ...]) -> tuple[str, ...]:
    if len(set(outcomes)) != len(outcomes):
        raise ValueError("duplicate review outcome")
    return outcomes


Outcomes = Annotated[
    tuple[Reference, ...],
    Field(min_length=1, max_length=32, json_schema_extra={"uniqueItems": True}),
    BeforeValidator(require_array),
    AfterValidator(_distinct),
]
CriticalPairs = Annotated[
    tuple[CriticalPair, ...],
    Field(min_length=1, max_length=32, json_schema_extra={"uniqueItems": True}),
    BeforeValidator(require_array),
]


def check_critical(outcomes: tuple[str, ...], critical: CriticalPairs) -> None:
    pairs = {(pair.expected, pair.observed) for pair in critical}
    if (
        len(pairs) != len(critical)
        or any(a not in outcomes or b not in outcomes for a, b in pairs)
        or (
            {"billing", "other"}.issubset(outcomes)
            and ("billing", "other") not in pairs
        )
    ):
        raise ValueError("invalid critical pairs")


class ReviewRule(IrRecord):
    model_config: ClassVar[ConfigDict] = ConfigDict(json_schema_extra=_closed_rule)

    kind: Literal["field_equals.v1"]
    task: Reference
    step: Annotated[NodeId, AfterValidator(_check_reference)]
    field: Reference
    outcomes: Outcomes
    refusals: Annotated[
        tuple[Reference, ...],
        Field(max_length=32, json_schema_extra={"uniqueItems": True}),
        BeforeValidator(require_array),
    ]
    baseline: Reference
    critical: CriticalPairs | MISSING = MISSING
    criterion: Annotated[str, Field(min_length=1, max_length=512)] | MISSING = Field(
        default=MISSING, repr=False
    )

    @model_validator(mode="after")
    def check_labels(self) -> Self:
        if (
            self.extensions
            or len(set(self.refusals)) != len(self.refusals)
            or not set(self.refusals).issubset(self.outcomes)
            or self.baseline not in self.outcomes
        ):
            raise ValueError("invalid review vocabulary")
        if self.critical is not MISSING:
            check_critical(self.outcomes, self.critical)
        if self.criterion is not MISSING and (
            not self.criterion.strip() or not self.criterion.isprintable()
        ):
            raise ValueError("invalid review criterion")
        return self

    @property
    def digest(self) -> str:
        return sha256(self.model_dump_json().encode()).hexdigest()
