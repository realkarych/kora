import re
from datetime import datetime
from typing import Annotated, Literal, Self

from pydantic import Field, StrictInt, StrictStr, field_validator, model_validator

from kora.models.launchable_graphs import GraphName, VersionId
from kora.models.run_events import ULID_PATTERN, EventCursor, RunIdentity
from kora.protocols.boundary import BoundaryModel
from kora.protocols.identity import Identifier, Instant
from kora.protocols.run_status import RunStatus as RunStatus

RUN_LIST_BYTES = 1024 * 1024
RUN_LIST_DEFAULT = 50
RUN_LIST_MAX = 100
RunLimit = Annotated[StrictInt, Field(ge=1, le=RUN_LIST_MAX)]
TargetKey = Annotated[
    StrictStr,
    Field(
        max_length=256,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*([:/][A-Za-z0-9][A-Za-z0-9._-]*)*$",
    ),
]
UtcFilter = Annotated[
    StrictStr,
    Field(
        pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,6})?(Z|\+00:00)$"
    ),
]


class RunInitiator(BoundaryModel):
    kind: Literal["user", "service"]
    owner: Identifier


class RunSummaryItem(BoundaryModel):
    run_id: RunIdentity
    graph: GraphName
    graph_version_id: VersionId
    status: RunStatus
    target_key: TargetKey | None
    initiator: RunInitiator | None
    graph_account_id: Annotated[StrictStr, Field(pattern=f"^{ULID_PATTERN}$")] | None
    graph_account_revision: Annotated[StrictInt, Field(ge=1, le=2**31 - 1)] | None
    created_at: Instant
    started_at: Instant | None
    finished_at: Instant | None

    @model_validator(mode="after")
    def check_binding(self) -> Self:
        if (self.graph_account_id is None) != (self.graph_account_revision is None):
            raise ValueError("Incomplete run account binding.")
        return self


class RunListPage(BoundaryModel):
    items: tuple[RunSummaryItem, ...] = Field(max_length=RUN_LIST_MAX)
    observed_at: Instant
    next_cursor: EventCursor | None


class RunListFilters(BoundaryModel):
    graph: GraphName | None = None
    target: TargetKey | None = None
    status: RunStatus | None = None
    since: UtcFilter | None = None
    until: UtcFilter | None = None
    limit: RunLimit = RUN_LIST_DEFAULT

    @field_validator("since", "until")
    @classmethod
    def check_timestamp(cls, value: str | None) -> str | None:
        if value is not None:
            datetime.fromisoformat(value)
        return value

    @model_validator(mode="after")
    def check_interval(self) -> Self:
        start, end = self.start, self.end
        if start is not None and end is not None and start >= end:
            raise ValueError("The run interval must be nonempty.")
        return self

    @property
    def start(self) -> datetime | None:
        return None if self.since is None else datetime.fromisoformat(self.since)

    @property
    def end(self) -> datetime | None:
        return None if self.until is None else datetime.fromisoformat(self.until)


class RunListQuery(RunListFilters):
    cursor: EventCursor | None = None

    @classmethod
    def from_parameters(cls, values: dict[str, str]) -> Self:
        limit = values.get("limit", str(RUN_LIST_DEFAULT))
        if not re.fullmatch(r"[1-9][0-9]{0,2}", limit):
            raise ValueError("Invalid run page size.")
        return cls.model_validate({**values, "limit": int(limit)})
