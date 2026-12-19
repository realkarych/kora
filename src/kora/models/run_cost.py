from typing import Annotated, Literal

from pydantic import Field, StrictBool, StrictInt, StrictStr

from kora.ir.cost import RunCost, Sum, TokenField
from kora.models.errors import WireRecord
from kora.models.run_events import AttemptIdentity, NodeIdentity, RunIdentity

COST_BYTES = 1024 * 1024
NodePath = Annotated[StrictStr, Field(pattern=r"^[\x21-\x7e]{1,2048}$")]


class TokenTotals(WireRecord):
    input_tokens: Sum
    cached_input_tokens: Sum
    cache_creation_tokens: Sum
    output_tokens: Sum
    reasoning_tokens: Sum
    unknown_token_fields: tuple[TokenField, ...] = Field(max_length=5)


class AttemptCost(WireRecord):
    node_instance_id: NodeIdentity
    node_path: NodePath
    attempt_id: AttemptIdentity
    number: Annotated[StrictInt, Field(ge=1, le=2147483647)]
    status: Literal[
        "created",
        "claimed",
        "submitted",
        "running",
        "finishing",
        "succeeded",
        "failed",
        "cancelled",
        "lost",
    ]
    cancel_cause: Literal["cancel", "clear", "supersede", "timeout", "stop"] | None
    unsettled: StrictBool
    cost: RunCost


class NodeCost(WireRecord):
    node_path: NodePath
    cost: RunCost
    attempts: tuple[AttemptCost, ...] = Field(min_length=1, max_length=2048)


class RunCostTree(WireRecord):
    run_id: RunIdentity
    cost: RunCost
    token_totals: TokenTotals
    nodes: tuple[NodeCost, ...] = Field(max_length=2048)
