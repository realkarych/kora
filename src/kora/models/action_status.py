import re
from itertools import pairwise
from typing import Annotated, Literal, Self

from pydantic import Field, StrictBool, StrictInt, StrictStr, model_validator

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
from kora.protocols.identity import Instant
from kora.protocols.inbox import CommitSha, Key

ActionStatus = Literal[
    "pending_dispatch", "created", "observed", "refused", "unknown", "reconciled"
]
ActionReason = Literal[
    "draft_created",
    "draft_observed",
    "preexisting_draft",
    "reconciled_after_unknown",
    "candidate_moved",
    "vcs_ref_missing",
    "invalid_head_sha",
    "invalid_bound_commit",
    "identity_mismatch",
    "change_request_not_open",
    "draft_not_confirmed",
    "preexisting_not_draft",
    "create_not_acknowledged",
    "precreate_conflict",
    "create_conflict",
    "reconcile_conflict",
    "created_base_mismatch",
    "created_repository_mismatch",
    "observed_base_mismatch",
    "observed_repository_mismatch",
    "preexisting_base_mismatch",
    "preexisting_repository_mismatch",
    "reconciled_base_mismatch",
    "reconciled_repository_mismatch",
    "precreate_unresolved",
    "precreate_timeout",
    "head_check_timeout",
    "create_timeout",
    "create_outcome_unknown",
    "vcs_error",
    "vcs_remote_unreachable",
]
PULL_URL = re.compile(
    r"https://github\.com/[a-zA-Z0-9_-]{1,100}/([a-zA-Z0-9_.-]{1,100})/pull/([1-9][0-9]{0,9})"
)


def safe_draft_url(url: str, number: int | None) -> str | None:
    match = PULL_URL.fullmatch(url)
    if match is None or match[1] in {".", ".."} or int(match[2]) != number:
        return None
    return url


class ExternalActionItem(BoundaryModel):
    approval_id: Key
    node_instance_id: NodeIdentity
    step: NodePath
    bound_commit_sha: CommitSha
    observed_head_sha: CommitSha | None
    action_kind: Literal["draft_change_request"]
    status: ActionStatus
    confirmed_draft: StrictBool | None
    external_id: Annotated[StrictStr, Field(pattern=r"^[1-9][0-9]{0,18}$")] | None
    number: Annotated[StrictInt, Field(gt=0, le=2147483647)] | None
    url: Annotated[StrictStr, Field(max_length=256)] | None
    reason: ActionReason | None
    error_class: ErrorClass | None
    observed_at: Instant

    @model_validator(mode="after")
    def validate_evidence(self) -> Self:
        confirmed = self.status in ("created", "observed", "reconciled")
        if confirmed != (self.confirmed_draft is True) or (
            confirmed and self.observed_head_sha != self.bound_commit_sha
        ):
            raise ValueError("inconsistent draft confirmation")
        if self.status == "pending_dispatch" and any(
            value is not None
            for value in (
                self.confirmed_draft,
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
