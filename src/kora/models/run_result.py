from typing import Annotated, Literal

from pydantic import Field, StrictStr, field_validator

from kora.ir.cost import UsageCoverage, UsageRow, bounded_sequence, refusal
from kora.ir.json import parse_json_object
from kora.models.errors import WireRecord
from kora.models.graphs import OpaqueObject
from kora.models.run_events import ULID_PATTERN
from kora.models.runs import GraphVersionReference, RunReference

RESULT_BYTES: int = 1024 * 1024


class RunResult(WireRecord):
    run_id: RunReference
    graph_version_id: GraphVersionReference
    node_path: Annotated[StrictStr, Field(pattern=r"^[\x21-\x7e]{1,1024}$")]
    attempt_id: Annotated[StrictStr, Field(pattern=f"^{ULID_PATTERN}$")]
    status: Literal["succeeded"]
    output: OpaqueObject
    usage: tuple[UsageRow, ...] = Field(max_length=64)
    usage_coverage: UsageCoverage

    @field_validator("output")
    @classmethod
    def checked_output(cls, value: OpaqueObject) -> OpaqueObject:
        return OpaqueObject(parse_json_object(value, max_bytes=RESULT_BYTES))

    @field_validator("usage", mode="before")
    @classmethod
    def bound_rows(cls, value: object) -> object:
        return bounded_sequence(value, 64)

    @field_validator("usage")
    @classmethod
    def public_usage(cls, rows: tuple[UsageRow, ...]) -> tuple[UsageRow, ...]:
        if any(row.source for row in rows):
            raise refusal()
        return rows
