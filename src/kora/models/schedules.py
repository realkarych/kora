from typing import Annotated, Literal, Self

from pydantic import Field, StrictBool, StrictInt, StrictStr, model_validator

from kora.models.errors import WireRecord
from kora.models.graphs import OpaqueObject
from kora.models.runs import GraphVersionReference, RunReference
from kora.protocols.identity import Instant

Weekday = Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
LocalTime = Annotated[StrictStr, Field(pattern=r"^([01][0-9]|2[0-3]):[0-5][0-9]$")]
Zone = Annotated[StrictStr, Field(min_length=1, max_length=128)]
Action = Literal["set", "show", "pause", "resume"]


class Weekly(WireRecord):
    graph_version: GraphVersionReference
    day: Weekday
    time: LocalTime
    timezone: Zone


class WeeklyRequest(Weekly):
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


class WeeklyView(Weekly):
    name: Literal["weekly"] = "weekly"
    paused: StrictBool
    next_fire_at: Instant | None
    last: Occurrence | None


class ScheduleResponse(WireRecord):
    items: tuple[WeeklyView, ...] = Field(max_length=1)


class ScheduleCommand(WireRecord):
    namespace: StrictStr
    graph: StrictStr
    action: Action
    graph_version: GraphVersionReference | None = None
    day: Weekday | None = None
    time: LocalTime | None = None
    timezone: Zone | None = None
    params: OpaqueObject | None = None

    @model_validator(mode="after")
    def selectors(self) -> Self:
        supplied = self.model_fields_set - {"namespace", "graph", "action"}
        if self.action == "set":
            self.body()
        elif supplied:
            raise ValueError("Only set takes schedule settings.")
        return self

    def body(self) -> WeeklyRequest:
        return WeeklyRequest.model_validate(
            {
                "graph_version": self.graph_version,
                "day": self.day,
                "time": self.time,
                "timezone": self.timezone,
                "params": self.params if self.params is not None else {},
            }
        )
