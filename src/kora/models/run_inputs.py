from typing import Annotated, Self

from pydantic import Field, StrictBool, StrictInt, model_validator

from kora.ir.json import parse_json_object
from kora.ir.scalars import NodeId
from kora.models.artifacts import ARTIFACT_JSON_MAX_DEPTH, ARTIFACT_PREVIEW_MAX_BYTES
from kora.models.errors import WireRecord
from kora.models.graphs import OpaqueObject
from kora.models.run_events import RunIdentity
from kora.models.runs import GraphVersionReference

INPUTS_BYTES = 1024 * 1024


class RunInputs(WireRecord):
    run_id: RunIdentity
    graph: NodeId
    graph_version_id: GraphVersionReference
    graph_version_number: Annotated[StrictInt, Field(ge=1, le=2147483647)]
    truncated: StrictBool
    params: OpaqueObject | None = Field(repr=False)

    @model_validator(mode="after")
    def check_preview(self) -> Self:
        if self.truncated != (self.params is None):
            raise ValueError("Only truncated inputs omit the parameters.")
        if self.params is not None:
            parse_json_object(
                self.params,
                max_depth=ARTIFACT_JSON_MAX_DEPTH,
                max_bytes=ARTIFACT_PREVIEW_MAX_BYTES,
            )
        return self
