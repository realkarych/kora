from typing import Annotated, Literal, Self

from pydantic import Field, StrictBool, StrictStr, model_validator

from kora.models.run_events import AttemptIdentity, NodeIdentity, RunIdentity
from kora.protocols.boundary import BoundaryModel
from kora.protocols.identity import Count, Sha256

PAGE_SIZE = 50
CancellationCursor = Annotated[
    StrictStr, Field(pattern=r"^[0-9a-f]{64}\.[1-9][0-9]{0,18}$")
]
CancellationReason = Annotated[
    StrictStr, Field(min_length=1, max_length=2048, pattern=r"^[^\x00]*$")
]


class CancellationPreview(BoundaryModel):
    run_id: RunIdentity
    run_status: Literal["pending", "running", "succeeded", "failed", "cancelled"]
    cancellable: StrictBool
    revision: Sha256
    affected_nodes: Count
    affected_attempts: Count
    outstanding_attempts: Count
    offset: Count
    node_ids: tuple[NodeIdentity, ...] = Field(max_length=PAGE_SIZE)
    attempt_ids: tuple[AttemptIdentity, ...] = Field(max_length=PAGE_SIZE)
    next_cursor: CancellationCursor | None

    @model_validator(mode="after")
    def consistent(self) -> Self:
        total = self.affected_nodes + self.affected_attempts
        end = min(self.offset + PAGE_SIZE, total)
        nodes = max(0, min(end, self.affected_nodes) - self.offset)
        if (
            self.offset % PAGE_SIZE
            or (self.offset and self.offset >= total)
            or len(self.node_ids) != nodes
            or len(self.attempt_ids) != end - self.offset - nodes
            or tuple(sorted(set(self.node_ids))) != self.node_ids
            or tuple(sorted(set(self.attempt_ids))) != self.attempt_ids
            or self.next_cursor != (f"{self.revision}.{end}" if end < total else None)
            or self.affected_attempts > self.outstanding_attempts
            or (self.cancellable and self.run_status not in ("pending", "running"))
            or (total and (not self.cancellable or self.run_status != "running"))
        ):
            raise ValueError("inconsistent cancellation preview")
        return self


class CancelRunRequest(BoundaryModel):
    revision: Sha256
    reason: CancellationReason | None = None


class CancellationReceipt(BoundaryModel):
    run_id: RunIdentity
    status: Literal["cancelled", "cancellation_requested"]
    outstanding_attempts: Count

    @model_validator(mode="after")
    def consistent(self) -> Self:
        if (self.status == "cancelled") != (self.outstanding_attempts == 0):
            raise ValueError("inconsistent cancellation outcome")
        return self
