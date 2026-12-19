from typing import Literal

from pydantic import Field

from kora.ir.cost import RunCost
from kora.models.errors import WireRecord
from kora.models.run_result import RunResult
from kora.protocols.identity import Sha256
from kora.protocols.inbox import BoundApprovalItem, CommitSha, InboxItem, Key


class InboxPage(WireRecord):
    items: tuple[InboxItem, ...] = Field(max_length=25)
    next_cursor: Key | None


class InboxReview(WireRecord):
    item: InboxItem
    revision: Sha256
    result: RunResult
    cost: RunCost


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
