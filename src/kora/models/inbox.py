from typing import Literal, Self

from pydantic import MISSING, Field, model_validator

from kora.ir.cost import RunCost
from kora.models.errors import WireRecord
from kora.models.run_result import RunResult
from kora.protocols.identity import Sha256
from kora.protocols.inbox import (
    BoundApprovalItem,
    CommitSha,
    InboxItem,
    Key,
    QuoteFacts,
)


class InboxPage(WireRecord):
    items: tuple[InboxItem, ...] = Field(max_length=25)
    next_cursor: Key | None


class InboxReview(WireRecord):
    item: InboxItem
    revision: Sha256
    result: RunResult
    cost: RunCost
    evidence: QuoteFacts | MISSING = MISSING

    @model_validator(mode="after")
    def checked_evidence(self) -> Self:
        if self.evidence is MISSING:
            if self.item.proof is not MISSING:
                raise ValueError("Missing quote evidence")
        else:
            if self.item.proof != self.evidence.proof or not self.evidence.matched:
                raise ValueError("Invalid review evidence")
            self.evidence.verify(
                self.item.run_id, self.item.result_id, dict(self.result.output)
            )
        return self


class InboxReceipt(WireRecord):
    id: Key
    decision: Literal["approve", "reject"]
    run_status: Literal["succeeded", "failed"]


class BoundInboxPage(WireRecord):
    items: tuple[BoundApprovalItem, ...] = Field(max_length=25)
    next_cursor: Key | None


class BoundInboxReview(WireRecord):
    item: BoundApprovalItem
    revision: Sha256
    cost: RunCost | None


class BoundInboxReceipt(WireRecord):
    id: Key
    decision: Literal["approve", "reject"]
    status: Literal["approved", "rejected"]
    node_status: Literal["succeeded", "failed"]
    bound_commit_sha: CommitSha
    observed_head_sha: CommitSha | None
