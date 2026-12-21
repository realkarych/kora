from typing import Annotated

from pydantic import Field, StrictInt, StrictStr, field_validator

from kora.ir.json import parse_json_object
from kora.models.errors import WireRecord
from kora.models.graphs import OpaqueObject
from kora.models.run_events import ULID_PATTERN, EventCursor, EventLimit

GRAPH_RESPONSE_BYTES = 1024 * 1024
GraphName = Annotated[StrictStr, Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")]
VersionId = Annotated[StrictStr, Field(pattern=f"^gv_{ULID_PATTERN}$")]


class GraphVersionQuery(WireRecord):
    graph_version: VersionId


class SetDefaultRequest(GraphVersionQuery):
    expected_graph_version: VersionId


class SetDefaultCommand(SetDefaultRequest):
    namespace: GraphName
    graph: GraphName


class LaunchableGraph(WireRecord):
    graph: GraphName
    graph_version_id: VersionId
    number: Annotated[StrictInt, Field(ge=1, le=9007199254740991)]


class LaunchableGraphDetails(LaunchableGraph):
    params_schema: OpaqueObject

    @field_validator("params_schema")
    @classmethod
    def checked_schema(cls, value: OpaqueObject) -> OpaqueObject:
        return OpaqueObject(parse_json_object(value, max_depth=32))


class LaunchableGraphs(WireRecord):
    items: tuple[LaunchableGraph, ...] = Field(max_length=100)
    next_cursor: EventCursor | None


class LaunchableGraphsQuery(WireRecord):
    limit: EventLimit = 100
    cursor: EventCursor | None = None
