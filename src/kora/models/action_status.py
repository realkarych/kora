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
    valid_publication_url,
)
from kora.protocols.identity import Instant, Sha256
from kora.protocols.inbox import CommitSha, Key
from kora.protocols.publisher import LogicalName, Provider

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


class DryRunReceipt(BoundaryModel):
    dry_run: Literal[True]
    destination: LogicalName
    status: Literal["created", "reconciled", "refused", "unknown"]
    intent_digest: Sha256


class DryRunAction(DryRunReceipt):
    action_kind: Literal["dry_run"]
    run_id: RunIdentity
    approval_id: None = None
    bound_commit_sha: None = None
    confirmed_draft: None = None
    external_id: None = None
    number: None = None
    url: None = None
    node_instance_id: NodeIdentity
    step: NodePath


class PublicationAction(BoundaryModel):
    action_kind: Provider
    destination: LogicalName
    approval_id: Key | None
    node_instance_id: NodeIdentity
    step: NodePath
    bound_commit_sha: CommitSha | None
    observed_head_sha: CommitSha | None
    artifact_digest: Sha256
    intent_digest: Sha256
    status: Literal["created", "reconciled", "refused", "unknown"]
    confirmed_draft: StrictBool | None
    external_id: RepositoryId | None
    number: PullNumber | None
    url: PullUrl | None
    observed_at: Instant

    @model_validator(mode="after")
    def validate_result(self) -> Self:
        vcs = self.action_kind in ("github", "gitlab")
        success = self.status in ("created", "reconciled")
        if (
            self.action_kind != "telegram"
            and self.approval_id is None
            or self.action_kind == "telegram"
            and self.status == "reconciled"
            or vcs != (self.bound_commit_sha is not None)
            or self.observed_head_sha != (self.bound_commit_sha if success else None)
            or self.confirmed_draft is not (True if vcs and success else None)
            or (success and vcs) != (self.external_id is not None)
            or success != (self.number is not None)
            or (self.number is None and self.url is not None)
            or self.number is not None
            and not valid_publication_url(self.action_kind, self.url, self.number)
        ):
            raise ValueError("invalid publication receipt")
        return self


def action_key(item: ExternalActionItem | PublicationAction | DryRunAction) -> str:
    if isinstance(item, PublicationAction | DryRunAction):
        return item.node_instance_id.removeprefix("node_")
    return item.approval_id


class ExternalActionPage(BoundaryModel):
    run_id: RunIdentity
    items: tuple[ExternalActionItem | PublicationAction | DryRunAction, ...] = Field(
        max_length=DEFAULT_LIMIT
    )
    observed_at: Instant
    next_cursor: EventCursor | None

    @model_validator(mode="after")
    def validate_order(self) -> Self:
        if any(action_key(a) >= action_key(b) for a, b in pairwise(self.items)):
            raise ValueError("action IDs must increase")
        return self


class ActionsQuery(BoundaryModel):
    lookup: Sha256 | None = None
    limit: EventLimit = DEFAULT_LIMIT
    cursor: EventCursor | None = None
