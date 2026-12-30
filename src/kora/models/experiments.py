from typing import Annotated, Literal, Self

from pydantic import MISSING, Field, StrictBool, StrictInt, StrictStr, model_validator

from kora.ir.checked_review import TOPICS
from kora.ir.cost import RunCost
from kora.ir.review import CriticalPairs, Outcomes, check_critical
from kora.models.errors import WireRecord
from kora.models.eval_compare import CaseId
from kora.models.evaluations import (
    Classification,
    Message,
    PlanId,
    Reason,
    Target,
    fingerprint,
)
from kora.models.graphs import Sha256Hex
from kora.models.launchable_graphs import VersionId
from kora.models.run_events import RunIdentity
from kora.models.team_admin import UlidId
from kora.protocols.identity import Instant

Action = Literal["authorize", "deliver", "pause", "resume", "stop", "label", "finalize"]
Role = Literal["required", "descriptive"]
Arm = Literal["A", "B"]
SeriesState = Literal[
    "open", "paused", "full", "stopped", "critical", "stale", "limit", "closed"
]
Pair = tuple[float, float]
Code = Annotated[StrictStr, Field(pattern="^[0-9a-f]{32}$")]
MAX_TICKETS = 48
MAX_ACTIONS = 256
MAX_TOGGLES = (MAX_ACTIONS - 4 * MAX_TICKETS - 3) // 2 * 2


class ExperimentCommand(WireRecord):
    action: Action
    key: CaseId
    plan_id: PlanId | None = None
    digest: Sha256Hex | None = None
    report_digest: Sha256Hex | None = None
    reviewer_id: UlidId | None = None
    role: Role | None = None
    hypothesis: Reason | None = Field(default=None, repr=False)
    minutes: Annotated[StrictInt, Field(ge=1, le=10080)] | None = None
    cohort: tuple[Message, ...] | None = Field(
        default=None, min_length=2, max_length=MAX_TICKETS, repr=False
    )
    ticket: Code | None = Field(default=None, repr=False)
    source: Message | None = Field(default=None, repr=False)
    item: UlidId | None = None
    revision: Annotated[StrictInt, Field(ge=0, le=2)] | None = None
    label: Classification | None = Field(default=None, repr=False)

    @model_validator(mode="after")
    def shape(self) -> Self:
        expected = {"action", "key", "plan_id", "digest"}
        if self.action == "authorize":
            expected.update(
                (
                    "report_digest",
                    "reviewer_id",
                    "role",
                    "hypothesis",
                    "minutes",
                    "cohort",
                )
            )
        if self.action == "deliver":
            expected.update(("ticket", "source"))
        if self.action == "label":
            expected = {"action", "key", "item", "revision", "label"}
            if self.item is None or self.revision is None or self.label is None:
                raise ValueError(
                    "A label action requires item, revision and label with a topic."
                )
        if (
            set(self.model_dump(exclude_none=True)) != expected
            or self.ticket == self.key
            or (self.hypothesis is not None and not self.hypothesis.strip())
            or (self.source is not None and not self.source.message.strip())
            or (self.cohort and (any(not item.message.strip() for item in self.cohort)))
        ):
            raise ValueError("Invalid experiment action")
        return self


class Series(WireRecord):
    plan_id: PlanId
    plan_digest: Sha256Hex
    report_digest: Sha256Hex
    qualification_digest: Sha256Hex
    maker_id: UlidId
    reviewer_id: UlidId
    baseline: Target
    trial: Target
    selection_revision: StrictInt
    account_revision: StrictInt
    profile_digest: Sha256Hex
    role: Role
    hypothesis: Reason = Field(repr=False)
    sources: tuple[Sha256Hex, ...] = Field(min_length=2, max_length=MAX_TICKETS)
    opened_at: Instant
    intake_until: Instant
    cutoff: Instant
    expires_at: Instant
    environment: Literal["recorded_staging"] = "recorded_staging"
    eligibility: Literal["synthetic_first_message_in_order"] = (
        "synthetic_first_message_in_order"
    )
    metric: Literal["correct_on_time_per_assigned"] = "correct_on_time_per_assigned"
    outcomes: Outcomes | MISSING = MISSING
    critical: Literal["billing_as_other"] | CriticalPairs = "billing_as_other"
    allocation: Literal["independent_ticket_50_50"] = "independent_ticket_50_50"
    response_seconds: Literal[600] = 600
    label_seconds: Literal[86400] = 86400
    attempts_per_run: Literal[1] = 1
    events_per_run: Literal[32] = 32
    concurrent_runs: Literal[1] = 1
    turn_seconds: Literal[30] = 30

    @property
    def topics(self) -> tuple[str, ...]:
        return TOPICS if self.outcomes is MISSING else self.outcomes

    @model_validator(mode="after")
    def check_contract(self) -> Self:
        if self.critical == "billing_as_other":
            if self.outcomes is not MISSING:
                raise ValueError("Unexpected experiment outcomes")
        elif self.outcomes is MISSING:
            raise ValueError("Missing experiment outcomes")
        else:
            check_critical(self.outcomes, self.critical)
        return self


class ExperimentReceipt(WireRecord):
    action: Action
    plan_id: PlanId
    digest: Sha256Hex
    actor_id: UlidId
    at: Instant
    item: UlidId | None = None
    revision: StrictInt | None = None
    run_id: RunIdentity | None = None
    version: VersionId | None = None
    source_digest: Sha256Hex | None = None
    ticket_digest: Sha256Hex | None = None
    arm: Arm | None = None
    label: Classification | None = Field(default=None, repr=False)
    report_digest: Sha256Hex | None = None

    @model_validator(mode="after")
    def check_label(self) -> Self:
        if self.action == "label":
            if self.label is None or self.revision not in (1, 2, 3):
                raise ValueError("Invalid label receipt")
        elif self.label is not None or self.revision is not None:
            raise ValueError("Unexpected label")
        return self


class LabelReceipt(WireRecord):
    action: Literal["label"] = "label"
    item: UlidId
    revision: StrictInt
    at: Instant


class BlindItem(WireRecord):
    item: UlidId
    source: Message = Field(repr=False)
    revision: StrictInt
    deadline: Instant


class ArmResult(WireRecord):
    assigned: StrictInt
    labeled: StrictInt
    correct: StrictInt
    incorrect: StrictInt
    unknown: StrictInt
    late: StrictInt
    cancelled: StrictInt
    failed: StrictInt
    unverified: StrictInt
    rate_bounds: Pair | None
    mean_response_seconds: float | None
    cost: RunCost
    usd_per_correct: float | None


class ExperimentReport(WireRecord):
    cutoff: Instant
    planned: StrictInt
    unassigned: StrictInt
    baseline: ArmResult
    trial: ArmResult
    difference_bounds: Pair | None
    difference: float | None
    interval95: Pair | None
    imbalance_p: float | None
    blockers: tuple[CaseId, ...]
    recommend_b: StrictBool
    release_allowed: StrictBool
    evidence_digest: Sha256Hex


class BlindQueue(WireRecord):
    instructions: StrictStr
    outcomes: Outcomes | MISSING = MISSING
    items: tuple[BlindItem, ...] = Field(repr=False, max_length=MAX_TICKETS)


class ExperimentView(WireRecord):
    series: Series | None = Field(default=None, repr=False)
    plan_id: PlanId | None = None
    digest: Sha256Hex | None = None
    state: SeriesState | None = None
    assigned: StrictInt | None = None
    planned: StrictInt | None = None
    actions: tuple[Action, ...] = ()
    report: ExperimentReport | None = None
    history: tuple[ExperimentReceipt, ...] | None = Field(
        default=None, repr=False, max_length=MAX_ACTIONS
    )

    @model_validator(mode="after")
    def check_history(self) -> Self:
        if self.history is not None:
            if (
                self.series is None
                or self.report is None
                or not self.history
                or self.history[-1].action != "finalize"
                or self.history[-1].report_digest != fingerprint(self.report)
            ):
                raise ValueError("Unbound experiment history")
            for entry in self.history:
                if (
                    entry.plan_id != self.series.plan_id
                    or entry.digest != self.digest
                    or (entry.label and entry.label.topic not in self.series.topics)
                ):
                    raise ValueError("Inconsistent experiment history")
        return self
