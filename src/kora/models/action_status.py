from itertools import pairwise
from typing import Literal, Self

from pydantic import Field, StrictBool, model_validator

from kora.ir.node import ErrorClass
from kora.models.personal_inbox import NotificationStatus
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
from kora.protocols.publisher import (
    DedupKey,
    LogicalName,
    Provider,
    PublicationIntent,
    PublisherReply,
    RepositoryIdentity,
)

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
    dedup_key: DedupKey | None = None
    deduplicated: StrictBool = False
    dry_run: StrictBool = False
    personal_direct: StrictBool = False
    reason: (
        ActionReason
        | Literal[
            "unsupported_live_provider",
            "target_not_configured",
            "invalid_publication",
            "empty_patch",
            "verification_failed",
            "already_exists",
            "publication_uncertain",
            "target_refused",
        ]
        | None
    ) = None
    publication_status: (
        Literal[
            "reserved",
            "branch_published",
            "published",
            "reconciled",
            "reused",
            "skipped",
            "failed",
            "uncertain",
        ]
        | None
    ) = Field(default=None, exclude_if=lambda value: value is None)
    notification_status: NotificationStatus | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    notification_detail: str | None = Field(
        default=None, max_length=256, exclude_if=lambda value: value is None
    )

    @classmethod
    def from_reply(
        cls,
        intent: PublicationIntent,
        reply: PublisherReply,
        observed_at: Instant,
        *,
        deduplicated: bool = False,
    ) -> Self:
        reply = PublisherReply.model_validate(reply, strict=True)
        reply.verify(intent, reply.status, deduplicated=deduplicated)
        target = intent.target
        success = reply.status in ("created", "observed")
        return cls(
            action_kind=target.kind,
            destination=target.name,
            approval_id=intent.approval_id,
            personal_direct=target.personal_direct,
            node_instance_id="node_" + intent.node_id,
            step=intent.grant.step,
            bound_commit_sha=intent.commit,
            observed_head_sha=reply.head_sha if success else None,
            artifact_digest=intent.artifact_digest,
            intent_digest=reply.intent_digest,
            status="reconciled"
            if reply.status == "observed"
            else "unknown"
            if reply.status == "published"
            else reply.status,
            confirmed_draft=True if success and intent.commit else None,
            external_id=target.repository_id
            if success and isinstance(target, RepositoryIdentity)
            else None,
            number=reply.number,
            url=reply.url,
            observed_at=observed_at,
            dedup_key=intent.dedup_key,
            deduplicated=deduplicated,
            reason=reply.reason,
        )

    @model_validator(mode="after")
    def validate_result(self) -> Self:
        vcs = self.action_kind in ("github", "gitlab")
        success = self.status in ("created", "reconciled")
        prior_draft = (
            self.deduplicated
            and self.personal_direct
            and self.action_kind == "github"
            and self.status == "reconciled"
            and self.observed_head_sha is not None
        )
        if (
            self.personal_direct
            and self.approval_id is not None
            or self.action_kind != "telegram"
            and not self.personal_direct
            and self.approval_id is None
            or self.dry_run
            or self.deduplicated
            and (self.dedup_key is None or not success)
            or self.reason == "label_not_found"
            and (self.action_kind != "github_issue" or self.status != "refused")
            or self.action_kind == "telegram"
            and self.status == "reconciled"
            or vcs != (self.bound_commit_sha is not None)
            and not (
                self.personal_direct
                and vcs
                and self.status == "refused"
                and self.publication_status == "failed"
            )
            or (
                not prior_draft
                and self.observed_head_sha
                != (self.bound_commit_sha if success else None)
            )
            or self.confirmed_draft is not (True if vcs and success else None)
            or (success and (vcs or self.action_kind == "github_issue"))
            != (self.external_id is not None)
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
