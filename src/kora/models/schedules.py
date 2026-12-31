from typing import Annotated, Literal, Self

from pydantic import Field, StrictBool, StrictInt, StrictStr, model_validator

from kora.models.errors import WireRecord
from kora.models.graphs import OpaqueObject
from kora.models.runs import GraphVersionReference, RunReference
from kora.protocols.identity import Instant

Cron = Annotated[
    StrictStr,
    Field(
        max_length=1024,
        pattern=(
            r"^[ \t]*(?:@[a-z]+|[0-9a-zA-Z*/,-]+"
            r"(?:[ \t]+[0-9a-zA-Z*/,-]+){4})[ \t]*$"
        ),
    ),
]
Misfire = Literal["skip", "fire_once"]
GraceSeconds = Annotated[StrictInt, Field(ge=60, le=86400)]
Zone = Annotated[StrictStr, Field(min_length=1, max_length=128)]
Action = Literal["set", "show", "pause", "resume"]


class Schedule(WireRecord):
    graph_version: GraphVersionReference
    cron: Cron
    timezone: Zone
    misfire: Misfire = "skip"
    misfire_grace_seconds: GraceSeconds = 300


class ScheduleRequest(Schedule):
    params: OpaqueObject


class Occurrence(WireRecord):
    scheduled_at: Instant
    at: Instant
    graph_version: GraphVersionReference
    outcome: Literal["accepted", "skipped", "rejected"]
    run_id: RunReference | None
    reason: (
        Literal["overlap", "run_backlog_full", "deadline", "forbidden", "unavailable"]
        | None
    )
    limit: StrictInt | None
    used: StrictInt | None


class ScheduleView(Schedule):
    name: Literal["cron"] = "cron"
    paused: StrictBool
    next_fire_at: Instant | None
    last: Occurrence | None


class ScheduleResponse(WireRecord):
    items: tuple[ScheduleView, ...] = Field(max_length=1)


class ScheduleCommand(WireRecord):
    namespace: StrictStr
    graph: StrictStr
    action: Action
    graph_version: GraphVersionReference | None = None
    cron: Cron | None = None
    timezone: Zone | None = None
    misfire: Misfire = "skip"
    misfire_grace_seconds: GraceSeconds = 300
    params: OpaqueObject | None = None

    @model_validator(mode="after")
    def selectors(self) -> Self:
        supplied = self.model_fields_set - {"namespace", "graph", "action"}
        if self.action == "set":
            self.body()
        elif supplied:
            raise ValueError("Only set takes schedule settings.")
        return self

    def body(self) -> ScheduleRequest:
        return ScheduleRequest.model_validate(
            {
                "graph_version": self.graph_version,
                "cron": self.cron,
                "misfire": self.misfire,
                "misfire_grace_seconds": self.misfire_grace_seconds,
                "timezone": self.timezone,
                "params": self.params if self.params is not None else {},
            }
        )
