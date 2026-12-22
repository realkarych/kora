import json
from typing import Annotated, Literal, Self

from pydantic import Field, StrictInt, StrictStr, field_validator, model_validator

from kora.ir.json import DEFAULT_MAX_DEPTH, parse_json_object
from kora.ir.vcs_ref_json import (
    canonical_bytes,
    lexical_depth_valid,
    parameter_float,
    refuse_constant,
    unique_object,
)
from kora.models.errors import WireRecord
from kora.models.graphs import OpaqueObject
from kora.models.launchable_graphs import GraphName, VersionId
from kora.models.run_events import RunIdentity

MAX_CASES = 8
REQUEST_BYTES = 64 * 1024
EXPECTED_BYTES = 16 * 1024
REPORT_BYTES = 8 * 1024
INVALID_REQUEST = (
    "Use up to 64 KiB of JSON with distinct pinned versions, 1-8 unique cases, "
    "unique run IDs and an expected object of at most 16 KiB per case."
)
CaseId = Annotated[StrictStr, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")]
Count = Annotated[StrictInt, Field(ge=0, le=MAX_CASES)]
Outcome = Literal[
    "pass",
    "fail",
    "pending",
    "running",
    "failed",
    "cancelled",
    "missing",
    "unavailable",
]
Change = Literal["fixed", "regressed", "still_passing", "still_failing", "incomplete"]


class EvalPair(WireRecord):
    id: CaseId
    baseline_run_id: RunIdentity
    candidate_run_id: RunIdentity


class EvalCase(EvalPair):
    expected: OpaqueObject = Field(repr=False)

    @field_validator("expected")
    @classmethod
    def checked_expected(cls, value: OpaqueObject) -> OpaqueObject:
        return OpaqueObject(parse_json_object(value, max_bytes=EXPECTED_BYTES))


class EvalCompareRequest(WireRecord):
    baseline_version_id: VersionId
    candidate_version_id: VersionId
    cases: tuple[EvalCase, ...] = Field(min_length=1, max_length=MAX_CASES)

    @model_validator(mode="after")
    def check_pairs(self) -> Self:
        runs = {
            run
            for case in self.cases
            for run in (case.baseline_run_id, case.candidate_run_id)
        }
        if (
            self.baseline_version_id == self.candidate_version_id
            or len({case.id for case in self.cases}) != len(self.cases)
            or len(runs) != 2 * len(self.cases)
            or len(canonical_bytes(self.model_dump(mode="json"))) > REQUEST_BYTES
        ):
            raise ValueError(INVALID_REQUEST)
        return self

    @classmethod
    def decode(cls, payload: bytes | bytearray) -> Self:
        if len(payload) > REQUEST_BYTES or not lexical_depth_valid(
            payload, DEFAULT_MAX_DEPTH + 3
        ):
            raise ValueError(INVALID_REQUEST)
        return cls.model_validate(
            json.loads(
                payload.decode("utf-8"),
                object_pairs_hook=unique_object,
                parse_constant=refuse_constant,
                parse_float=parameter_float,
            )
        )


def case_change(baseline: Outcome, candidate: Outcome) -> Change:
    if baseline not in ("pass", "fail") or candidate not in ("pass", "fail"):
        return "incomplete"
    if baseline == "pass":
        return "still_passing" if candidate == "pass" else "regressed"
    return "fixed" if candidate == "pass" else "still_failing"


class EvalCaseResult(EvalPair):
    baseline: Outcome
    candidate: Outcome
    change: Change

    @model_validator(mode="after")
    def check_change(self) -> Self:
        if self.change != case_change(self.baseline, self.candidate):
            raise ValueError("Inconsistent comparison outcome.")
        return self


class EvalCounts(WireRecord):
    total: Count
    baseline_passed: Count
    candidate_passed: Count
    fixed: Count
    regressed: Count
    still_passing: Count
    still_failing: Count
    incomplete: Count

    @classmethod
    def from_cases(cls, cases: tuple[EvalCaseResult, ...]) -> Self:
        changes = [case.change for case in cases]
        return cls(
            total=len(cases),
            baseline_passed=sum(case.baseline == "pass" for case in cases),
            candidate_passed=sum(case.candidate == "pass" for case in cases),
            fixed=changes.count("fixed"),
            regressed=changes.count("regressed"),
            still_passing=changes.count("still_passing"),
            still_failing=changes.count("still_failing"),
            incomplete=changes.count("incomplete"),
        )


class EvalReport(WireRecord):
    graph: GraphName
    baseline_version_id: VersionId
    candidate_version_id: VersionId
    cases: tuple[EvalCaseResult, ...] = Field(min_length=1, max_length=MAX_CASES)
    counts: EvalCounts

    @model_validator(mode="after")
    def check_counts(self) -> Self:
        if self.counts != EvalCounts.from_cases(self.cases):
            raise ValueError("Inconsistent comparison counts.")
        return self
