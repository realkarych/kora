from dataclasses import dataclass
from typing import Annotated

from pydantic import StringConstraints

from kora.engine.deterministic_eval import Check, DeterministicEvaluator
from kora.protocols.boundary import BoundaryModel
from kora.protocols.identity import Identifier


class CiObservation(BoundaryModel):
    job: Identifier
    log: Annotated[str, StringConstraints(strict=True, max_length=8192)]


class Answer(BoundaryModel):
    next_action: Identifier
    quote: Annotated[str, StringConstraints(strict=True, max_length=512)]


@dataclass(frozen=True)
class CiSample:
    observation: CiObservation
    answer: Answer
    reference_action: str


def check_ci(sample: CiSample) -> Check:
    if sample.answer.next_action != sample.reference_action:
        return "fail"
    if not sample.observation.log.strip():
        return "incomplete"
    quote = sample.answer.quote
    if not quote.strip() or quote not in sample.observation.log:
        return "fail"
    return "pass"


CI_DECISION = DeterministicEvaluator("ci_decision.v1", check_ci)
