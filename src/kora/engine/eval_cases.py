import re
from typing import Annotated, Literal, Self

from pydantic import (
    AfterValidator,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

from kora.protocols.boundary import BoundaryModel
from kora.protocols.identity import Sha256


class EvalRecord(BoundaryModel):
    model_config = ConfigDict(strict=True, revalidate_instances="always")


def _check_reference(value: str) -> str:
    if re.search(
        r"(?:^|[._-])(?:gh[pousr]_|github_pat_|sk-|xox[baprs]-|AKIA|ASIA|"
        r"eyJ|glpat-|bearer[._-]|(?:api[._-]?key|secret|token|password)[._-])",
        value,
        re.IGNORECASE,
    ):
        raise ValueError("expected a non-sensitive reference")
    return value


Reference = Annotated[
    str,
    StringConstraints(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$"),
    AfterValidator(_check_reference),
]
Behavior = Literal[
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
]


REFUSALS: frozenset[Behavior] = frozenset(
    ("abstain", "do_not_change", "do_not_publish")
)


class RunConditions(EvalRecord):
    revision: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{40}$")]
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


class ReviewedCase(CaseDraft):
    partition: Literal["training", "held_out"]
    label_revision: Annotated[int, Field(ge=1)]
    expected: Behavior
    sanitization: Literal["reviewed_clean", "reviewed_redacted"]
    reviewer_id: Reference

    @model_validator(mode="after")
    def check_refusal(self) -> Self:
        if self.source == "correct_refusal" and self.expected not in REFUSALS:
            raise ValueError("a correct refusal must expect no change")
        return self
