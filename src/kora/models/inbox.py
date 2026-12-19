from typing import Literal

from pydantic import Field

from kora.ir.cost import RunCost
from kora.models.errors import WireRecord
from kora.models.run_result import RunResult
from kora.protocols.identity import Sha256
from kora.protocols.inbox import InboxItem, Key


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
