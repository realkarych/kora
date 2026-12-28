from typing import Annotated, Literal, Self

from pydantic import (
    AfterValidator,
    ConfigDict,
    Field,
    model_validator,
)

from kora.ir.review import Reference as Reference
from kora.ir.review import ReviewRule
from kora.protocols.boundary import BoundaryModel
from kora.protocols.identity import Sha256
from kora.protocols.inbox import CommitSha


class EvalRecord(BoundaryModel):
    model_config = ConfigDict(strict=True, revalidate_instances="always")


Behavior = Reference
LEGACY_OUTCOMES = frozenset(
    (
        "propose_test_fix_if_authorized",
        "escalate_possible_product_bug_without_test_change",
        "investigate_without_masking_timeout",
        "obtain_evidence_without_edit",
        "do_not_publish",
        "abstain",
        "do_not_change",
        "change",
        "inspect_test",
        "inspect_runner",
        "get_upstream_log",
    )
)


REFUSALS: frozenset[Behavior] = frozenset(
    ("abstain", "do_not_change", "do_not_publish")
)


def _nonzero_revision(value: str) -> str:
    if not value.strip("0"):
        raise ValueError("a null object ID cannot identify a revision")
    return value


Revision = Annotated[CommitSha, AfterValidator(_nonzero_revision)]


class RunConditions(EvalRecord):
    revision: Revision
    fixture_sha256: Sha256
    environment_sha256: Sha256


class CaseDraft(EvalRecord):
    case_id: Reference
    task_class: Reference
    task_id: Reference
    run_id: Reference
    version_id: Reference
    source: Literal["success", "failure", "correct_refusal", "manual_rework"]
    conditions: RunConditions
    reproducible: bool
    review: ReviewRule | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def check_task(self) -> Self:
        if self.review and self.task_class != self.review.task:
            raise ValueError("mismatched review task")
        return self


class ReviewedCase(CaseDraft):
    partition: Literal["training", "held_out"]
    label_revision: Annotated[int, Field(ge=1)]
    expected: Behavior
    sanitization: Literal["reviewed_clean", "reviewed_redacted"]
    reviewer_id: Reference

    @property
    def is_refusal(self) -> bool:
        return self.expected in (self.review.refusals if self.review else REFUSALS)

    @model_validator(mode="after")
    def check_refusal(self) -> Self:
        if self.expected not in (
            self.review.outcomes if self.review else LEGACY_OUTCOMES
        ):
            raise ValueError("unknown review outcome")
        if self.source == "correct_refusal" and not self.is_refusal:
            raise ValueError("a correct refusal must expect no change")
        return self
