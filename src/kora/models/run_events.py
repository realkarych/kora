from enum import StrEnum
from typing import Annotated, Literal, Self

from pydantic import Field, StrictInt, StrictStr, model_validator

from kora.ir.node import EventReason as EventReason
from kora.ir.scalars import BranchTarget, NodeId
from kora.models.errors import WireRecord
from kora.models.runs import GraphVersionReference
from kora.protocols.identity import Identifier, Instant

PAGE_BYTES: int = 1024 * 1024
CURSOR_BYTES: int = 8192
DEFAULT_LIMIT: int = 100
ULID_PATTERN: str = r"[0-7][0-9A-HJKMNP-TV-Z]{25}"
CURSOR_PATTERN: str = r"^[A-Za-z0-9_-]+$"

EventIdentity = Annotated[StrictStr, Field(pattern=f"^event_{ULID_PATTERN}$")]
RunIdentity = Annotated[StrictStr, Field(pattern=f"^run_{ULID_PATTERN}$")]
NodeIdentity = Annotated[StrictStr, Field(pattern=f"^node_{ULID_PATTERN}$")]
AttemptIdentity = Annotated[StrictStr, Field(pattern=f"^att_{ULID_PATTERN}$")]
EventLimit = Annotated[StrictInt, Field(ge=1, le=DEFAULT_LIMIT)]
EventCursor = Annotated[
    StrictStr, Field(max_length=CURSOR_BYTES, pattern=CURSOR_PATTERN)
]


class SystemEventActor(WireRecord):
    kind: Literal["system"]
    component: Literal["scheduler"]


class TokenEventActor(WireRecord):
    kind: Literal["user", "service"]
    owner: Identifier
    token_id: Identifier


EventTargets = Annotated[tuple[BranchTarget, ...], Field(max_length=64)]
EventNodePath = Annotated[
    StrictStr,
    Field(pattern=r"^[a-z][a-z0-9_]{0,63}(?:@[1-9][0-9]{0,2}\.[a-z][a-z0-9_]{0,63})?$"),
]


class AdmissionWaitReason(StrEnum):
    CONCURRENCY_LIMIT = "concurrency_limit"
    EXECUTION_RECOVERY = "execution_recovery"


class RunEvent(WireRecord):
    id: EventIdentity
    kind: Annotated[StrictStr, Field(min_length=1, max_length=255)]
    at: Instant
    actor: Annotated[SystemEventActor | TokenEventActor, Field(discriminator="kind")]
    run_id: RunIdentity
    node_instance_id: NodeIdentity | None
    attempt_id: AttemptIdentity | None
    node_path: EventNodePath | None = None
    selected_targets: EventTargets | None = None
    reason: EventReason | AdmissionWaitReason | None = Field(
        default=None,
        description=(
            "On node.waiting, concurrency_limit or execution_recovery records "
            "why the wait started. The cause may have changed since then. "
            "A missing or null reason leaves the cause unknown."
        ),
    )

    @property
    def can_report_wait_reason(self) -> bool:
        return (
            self.kind == "node.waiting"
            and self.node_instance_id is not None
            and self.attempt_id is None
            and isinstance(self.actor, SystemEventActor)
        )

    @property
    def failure_reason(self) -> EventReason | None:
        return None if isinstance(self.reason, AdmissionWaitReason) else self.reason

    @model_validator(mode="after")
    def check_details(self) -> Self:
        if self.selected_targets is not None and self.kind != "branch.selected":
            raise ValueError("Only branch selections have targets.")
        if isinstance(self.reason, AdmissionWaitReason):
            if not self.can_report_wait_reason:
                raise ValueError("Only scheduler node waits have admission reasons.")
        elif self.kind == "node.waiting" and self.reason is not None:
            raise ValueError("A node wait cannot have a failure reason.")
        return self


class RunEventPage(WireRecord):
    graph: NodeId
    graph_version_id: GraphVersionReference
    graph_version_number: Annotated[StrictInt, Field(ge=1, le=2147483647)]
    items: tuple[RunEvent, ...] = Field(max_length=DEFAULT_LIMIT)
    next_cursor: EventCursor | None
    observed_at: Instant


class RunEventsQuery(WireRecord):
    limit: EventLimit = DEFAULT_LIMIT
    cursor: EventCursor | None = None
    follow: Literal[False] = Field(default=False, description="true returns API003.")
