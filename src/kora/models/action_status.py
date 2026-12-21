from itertools import pairwise
from typing import Literal, Self

from pydantic import Field, StrictBool, model_validator

from kora.ir.node import ErrorClass
from kora.models.run_cost import NodePath
from kora.models.run_events import (
    DEFAULT_LIMIT,
    EventCursor,
    EventLimit,
    NodeIdentity,
    RunIdentity,
)
from kora.protocols.boundary import BoundaryModel
from kora.protocols.draft_action import (
    ActionReason,
    PullNumber,
    PullUrl,
    RepositoryId,
    safe_draft_url,
)
from kora.protocols.identity import Instant
from kora.protocols.inbox import CommitSha, Key

ActionStatus = Literal[
    "pending_dispatch", "created", "observed", "refused", "unknown", "reconciled"
]


class ExternalActionItem(BoundaryModel):
    approval_id: Key
    node_instance_id: NodeIdentity
    step: NodePath
    bound_commit_sha: CommitSha
    observed_head_sha: CommitSha | None
    action_kind: Literal["draft_change_request"]
    status: ActionStatus
    confirmed_draft: StrictBool | None
    external_id: RepositoryId | None
    number: PullNumber | None
    url: PullUrl | None
    reason: ActionReason | None
    error_class: ErrorClass | None
    observed_at: Instant

    @model_validator(mode="after")
    def validate_evidence(self) -> Self:
        confirmed = self.status in ("created", "observed", "reconciled")
        expected = None if self.status in ("pending_dispatch", "unknown") else confirmed
        if self.confirmed_draft is not expected:
            raise ValueError("inconsistent draft confirmation")
        if confirmed and (
            self.observed_head_sha != self.bound_commit_sha
            or self.external_id is None
            or self.number is None
            or self.error_class is not None
        ):
            raise ValueError("incomplete draft evidence")
        if self.status == "refused" and self.reason is None:
            raise ValueError("missing refusal reason")
        if self.status == "pending_dispatch" and any(
            value is not None
            for value in (
                self.external_id,
                self.number,
                self.reason,
                self.error_class,
            )
        ):
            raise ValueError("unexpected evidence for pending dispatch")
        if self.url is not None and (
            not confirmed or safe_draft_url(self.url, self.number) is None
        ):
            raise ValueError("invalid draft link")
        return self


class ExternalActionPage(BoundaryModel):
    run_id: RunIdentity
    items: tuple[ExternalActionItem, ...] = Field(max_length=DEFAULT_LIMIT)
    observed_at: Instant
    next_cursor: EventCursor | None

    @model_validator(mode="after")
    def validate_order(self) -> Self:
        if any(a.approval_id >= b.approval_id for a, b in pairwise(self.items)):
            raise ValueError("action approval IDs must increase")
        return self


class ActionsQuery(BoundaryModel):
    limit: EventLimit = DEFAULT_LIMIT
    cursor: EventCursor | None = None
