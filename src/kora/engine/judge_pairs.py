from dataclasses import dataclass
from typing import Literal, TypeAlias

from kora.engine.judge import JudgeRequest, ReviewModel

Choice: TypeAlias = Literal["first", "second", "tie"]


class BlindPair(ReviewModel):
    first: JudgeRequest
    second: JudgeRequest


def blind_orders(a: JudgeRequest, b: JudgeRequest) -> tuple[BlindPair, BlindPair]:
    if (
        a.answer is None
        or b.answer is None
        or a.model_dump(exclude={"answer"}) != b.model_dump(exclude={"answer"})
        or a.answer == b.answer
    ):
        raise ValueError("expected distinct answers to the same question")
    return (
        BlindPair(first=a, second=b),
        BlindPair(first=b, second=a),
    )


@dataclass(frozen=True)
class PairAudit:
    order_sensitive: bool
    longer_choices: int | None
    human_matches: int


def audit_pair(
    a: JudgeRequest, b: JudgeRequest, forward: Choice, reverse: Choice, human: Choice
) -> PairAudit:
    orders = blind_orders(a, b)
    normalized = {"first": "second", "second": "first", "tie": "tie"}[reverse]
    choices = (forward, normalized)
    lengths = tuple(len(order.first.model_dump_json()) for order in orders)
    longer = None
    if lengths[0] != lengths[1]:
        longer = choices.count("first" if lengths[0] > lengths[1] else "second")
    return PairAudit(forward != normalized, longer, choices.count(human))
