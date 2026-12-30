import json
from hashlib import sha256
from typing import Annotated, Literal, Self

from pydantic import MISSING, Field, StrictBool, StrictInt, StrictStr, model_validator

from kora.ir.checked_review import TOPICS
from kora.ir.cost import RunCost
from kora.ir.review import CriticalPairs, Outcomes, Reference, check_critical
from kora.models.candidates import Candidate, Revision
from kora.models.errors import WireRecord
from kora.models.eval_compare import CaseId, Change
from kora.models.graphs import Sha256Hex
from kora.models.launchable_graphs import VersionId
from kora.models.run_events import ULID_PATTERN, AttemptIdentity, RunIdentity
from kora.models.team_admin import UlidId
from kora.protocols.identity import Instant
from kora.protocols.inbox import QuoteFacts

PlanId = Annotated[StrictStr, Field(pattern=f"^ev_{ULID_PATTERN}$")]
CandidateId = Annotated[StrictStr, Field(pattern=f"^rc_{ULID_PATTERN}$")]
Reason = Annotated[
    StrictStr, Field(min_length=1, max_length=256, pattern=r"^[^\x00-\x1f\x7f]+$")
]
Action = Literal["propose", "confirm", "start", "stop", "reject", "release", "rollback"]
State = Literal[
    "proposed",
    "confirmed",
    "running",
    "stopping",
    "finished",
    "rejected",
    "released",
    "rolled_back",
]
Stop = Literal["cancelled", "timeout", "stale", "limit"]
Outcome = Literal[
    "unstarted",
    "pending",
    "running",
    "cancelled",
    "failed",
    "unavailable",
    "changed",
    "missing",
    "pass",
    "fail",
    "timeout",
    "limit",
]
HISTORY = 32
COMMAND_BYTES = 32768
EVALUATION_BYTES = 262144


def fingerprint(value: WireRecord) -> str:
    text = (
        json.dumps(
            value.model_dump(mode="json"), sort_keys=True, indent=2, ensure_ascii=False
        )
        + "\n"
    )
    return sha256(text.encode()).hexdigest()


class Message(WireRecord):
    message: Annotated[
        StrictStr, Field(min_length=1, max_length=512, pattern=r"^[^\x00]+$")
    ]


class Classification(WireRecord):
    topic: Reference


class QuotedClassification(WireRecord):
    topic: Literal["delivery", "billing", "other"]
    quote: Annotated[StrictStr, Field(min_length=1, max_length=160, repr=False)]


class TopicCase(WireRecord):
    id: CaseId
    params: Message
    expected: Classification
    rule: Reason


class TopicSuite(WireRecord):
    name: CaseId
    cases: tuple[TopicCase, ...] = Field(min_length=1, max_length=4)

    @model_validator(mode="after")
    def distinct(self) -> Self:
        if len({case.id for case in self.cases}) != len(self.cases):
            raise ValueError("Duplicate case")
        return self


Checker = Literal["support_topic.exact.v1", "support_topic.quote.v1", "review.exact.v1"]


class EvaluationRules(WireRecord):
    check: Checker
    repeats: Annotated[StrictInt, Field(ge=1, le=2)]
    seconds: Annotated[StrictInt, Field(ge=10, le=600)]
    require_price: StrictBool

    @property
    def checker_digest(self) -> str:
        path = (
            "classify.summary.topic:quote_in_input.v1"
            if self.check == "support_topic.quote.v1"
            else "classify.summary:full-json"
        )
        return sha256(f"kora.{self.check}:{path}:all-repeats".encode()).hexdigest()


class Target(WireRecord):
    version: VersionId
    number: Revision
    ir_digest: Sha256Hex
    contract_digest: Sha256Hex
    deployment_digest: Sha256Hex
    source_digest: Sha256Hex
    prompt_digest: Sha256Hex


class EvaluationPlan(WireRecord):
    id: PlanId
    graph_id: UlidId
    namespace_id: UlidId
    namespace: CaseId
    revision: Revision
    account_revision: Revision
    baseline: Target
    trial: Target
    candidate: Candidate
    suite: TopicSuite
    rules: EvaluationRules
    suite_author: UlidId
    submitted_by: UlidId
    created_at: Instant
    expires_at: Instant
    settings_digest: Sha256Hex
    suite_digest: Sha256Hex
    rules_digest: Sha256Hex
    checker_digest: Sha256Hex
    profile_digest: Sha256Hex
    policy_digest: Sha256Hex
    max_runs: Annotated[StrictInt, Field(ge=2, le=16)]
    attempts_per_run: Literal[1] = 1
    concurrent_runs: Literal[1] = 1
    events_per_run: Literal[32] = 32
    turn_seconds: Literal[30] = 30
    environment: Literal["recorded_staging"] = "recorded_staging"
    outcomes: Outcomes | MISSING = MISSING
    critical: CriticalPairs | MISSING = MISSING

    @property
    def topics(self) -> tuple[str, ...]:
        return TOPICS if self.outcomes is MISSING else self.outcomes

    @model_validator(mode="after")
    def check_contract(self) -> Self:
        if (
            (self.rules.check == "review.exact.v1") != (self.outcomes is not MISSING)
            or self.checker_digest != self.rules.checker_digest
            or self.suite_digest != fingerprint(self.suite)
            or self.rules_digest != fingerprint(self.rules)
            or self.max_runs != 2 * self.rules.repeats * len(self.suite.cases)
            or any(case.expected.topic not in self.topics for case in self.suite.cases)
        ):
            raise ValueError("Inconsistent evaluation contract")
        if self.critical is not MISSING:
            if self.outcomes is MISSING:
                raise ValueError("Unexpected critical pairs")
            check_critical(self.outcomes, self.critical)
        return self


class EvaluationCommand(WireRecord):
    acknowledge_uncertainty: StrictBool | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    action: Action
    key: CaseId
    expected_revision: Revision
    candidate_id: CandidateId | None = None
    suite: TopicSuite | None = Field(default=None, repr=False)
    rules: EvaluationRules | None = None
    plan_id: PlanId | None = None
    plan_digest: Sha256Hex | None = None
    report_digest: Sha256Hex | None = None
    previous_version: VersionId | None = None
    reason: Reason | None = Field(default=None, repr=False)

    @model_validator(mode="after")
    def shape(self) -> Self:
        fields = {"action", "key", "expected_revision"}
        if self.action == "release" and self.acknowledge_uncertainty is True:
            fields.add("acknowledge_uncertainty")
        if self.action == "propose":
            fields.update(("candidate_id", "suite", "rules"))
            if (
                self.rules
                and self.suite
                and self.rules.check != "review.exact.v1"
                and any(case.expected.topic not in TOPICS for case in self.suite.cases)
            ):
                raise ValueError("Unknown support topic")
        else:
            fields.update(("plan_id", "plan_digest"))
        if self.action in ("release", "reject"):
            fields.add("report_digest")
        if self.action == "rollback":
            fields.add("previous_version")
        if self.action in ("confirm", "release", "reject", "stop", "rollback"):
            fields.add("reason")
        if (self.reason is not None and not self.reason.strip()) or set(
            self.model_dump(exclude_none=True)
        ) != fields:
            raise ValueError("Invalid evaluation action")
        return self


class EvaluationReceipt(WireRecord):
    experiment_decision: CaseId | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    environment: Literal["recorded_staging"] = "recorded_staging"
    action: Action
    plan_id: PlanId
    plan_digest: Sha256Hex
    report_digest: Sha256Hex | None
    actor_id: UlidId
    at: Instant
    revision: Revision
    baseline: VersionId
    trial: VersionId
    selected: VersionId
    reason: Reason | None = Field(repr=False)


class Observation(WireRecord):
    outcome: Outcome
    run_id: RunIdentity | None = None
    attempts: tuple[AttemptIdentity, ...] = Field(default=(), max_length=2)
    output: QuotedClassification | Classification | None = None
    evidence: QuoteFacts | MISSING = MISSING
    summary_id: UlidId | None = None
    session_id: UlidId | None = None
    evidence_digest: Sha256Hex | None = None
    model: Annotated[StrictStr, Field(max_length=256)] | None = None
    events: Annotated[StrictInt, Field(ge=0, le=33)] = 0
    cost: RunCost | None = None

    @model_validator(mode="after")
    def checked_evidence(self) -> Self:
        if (self.outcome in ("pass", "fail")) != (self.output is not None):
            raise ValueError("Inconsistent evaluation outcome")
        if isinstance(self.output, QuotedClassification):
            if (
                self.evidence is MISSING
                or not self.run_id
                or not self.summary_id
                or not self.session_id
                or not self.evidence_digest
                or len(self.attempts) != 1
            ):
                raise ValueError("Missing quote evidence")
            self.evidence.verify(self.run_id, self.summary_id, self.output.model_dump())
        elif self.evidence is not MISSING:
            raise ValueError("Unexpected quote evidence")
        return self


class TopicPair(WireRecord):
    case_id: CaseId
    repeat: Revision
    baseline: Observation
    candidate: Observation
    change: Change


class Scores(WireRecord):
    planned: StrictInt
    complete: StrictInt
    baseline: StrictInt
    candidate: StrictInt
    baseline_paired: StrictInt
    candidate_paired: StrictInt
    regressions: StrictInt
    fixed: StrictInt
    baseline_cost: RunCost
    candidate_cost: RunCost


class EvaluationReport(WireRecord):
    experiment_decision: CaseId | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    plan: EvaluationPlan
    reviewer_id: UlidId | None
    operator_id: UlidId | None
    started_at: Instant | None
    finished_at: Instant | None
    stop_reason: Stop | None
    state: State
    pairs: tuple[TopicPair, ...] = Field(max_length=8)
    scores: Scores
    blockers: tuple[CaseId, ...] = Field(max_length=24)
    report_digest: Sha256Hex
    eligible: StrictBool
    actions: tuple[Action, ...] = Field(max_length=4)
    history: tuple[EvaluationReceipt, ...] = Field(max_length=7)

    @model_validator(mode="after")
    def bound_pairs(self) -> Self:
        cases = self.plan.suite.cases
        planned = len(cases) * self.plan.rules.repeats
        digest = fingerprint(self.plan)
        if not self.history or any(
            entry.plan_id != self.plan.id or entry.plan_digest != digest
            for entry in self.history
        ):
            raise ValueError("Unbound evaluation history")
        if (
            len(self.pairs) != planned
            or self.scores.planned != planned
            or self.plan.max_runs != 2 * planned
        ):
            raise ValueError("Inconsistent evaluation size")
        quoted = self.plan.rules.check == "support_topic.quote.v1"
        for index, pair in enumerate(self.pairs):
            repeat, case_index = divmod(index, len(cases))
            case = cases[case_index]
            if pair.case_id != case.id or pair.repeat != repeat + 1:
                raise ValueError("Unexpected evaluation pair")
            for observation, target in (
                (pair.baseline, self.plan.baseline),
                (pair.candidate, self.plan.trial),
            ):
                if observation.output is None:
                    continue
                if (
                    isinstance(observation.output, QuotedClassification) != quoted
                    or observation.output.topic not in self.plan.topics
                ):
                    raise ValueError("Incompatible evaluation output")
                evidence = observation.evidence
                if quoted and (
                    evidence is MISSING
                    or evidence.message != case.params.message
                    or evidence.proof.prompt_digest != target.prompt_digest
                    or evidence.proof.execution_contract != target.contract_digest
                ):
                    raise ValueError("Unbound evaluation evidence")
                passed = observation.output.topic == case.expected.topic and (
                    evidence is MISSING or evidence.matched
                )
                if (observation.outcome == "pass") != passed:
                    raise ValueError("Inconsistent evaluation result")
        return self


class EvaluationSummary(WireRecord):
    plan_id: PlanId
    number: Revision
    revision: Revision
    candidate_id: CandidateId
    state: State
    plan_digest: Sha256Hex
    operator_action: Literal["start", "stop"] | None


class Rollback(WireRecord):
    plan_id: PlanId
    plan_digest: Sha256Hex
    previous_version: VersionId
    previous_number: Revision
    can_rollback: StrictBool


class Evaluations(WireRecord):
    environment: Literal["recorded_staging"] = "recorded_staging"
    revision: Revision
    selected: VersionId
    selected_number: Revision
    can_propose: StrictBool
    can_read: StrictBool
    available: StrictBool
    rollback: Rollback | None
    items: tuple[EvaluationSummary, ...] = Field(max_length=HISTORY)
    report: EvaluationReport | None = Field(repr=False)
