from typing import Annotated, Literal, Self

from pydantic import Field, StrictBool, StrictInt, model_validator

from kora.ir.cost import Money
from kora.ir.vcs_ref_json import decode_strict_json
from kora.models.errors import WireRecord
from kora.models.run_events import RunIdentity
from kora.models.runs import GraphVersionReference
from kora.protocols.eval_cases import (
    Behavior,
    CaseDraft,
    Reference,
    ReviewedCase,
    Revision,
)
from kora.protocols.identity import Instant, Sha256

REVIEW_BYTES = 65536
HISTORY_BYTES = 524288
Check = Literal["pass", "fail", "incomplete", "error"]
Reason = Literal[
    "fixed_delay",
    "weak_quote",
    "wrong_action",
    "short_timeout",
    "invalid_output",
    "run_failed",
    "missing_evidence",
]
Judgment = Literal[
    "not_selected",
    "unavailable",
    "insufficient_evidence",
    "deterministic_failure",
    "checker_error",
    "supports",
    "does_not_support",
    "error",
]


class Assess(WireRecord):
    action: Literal["assess"]
    task_id: Reference
    expected: Behavior
    judge: StrictBool = False


class Draft(WireRecord):
    action: Literal["draft"]
    case_id: Reference
    task_id: Reference
    revision: Revision
    source: Literal["success", "failure", "correct_refusal", "manual_rework"]


Minutes = Annotated[StrictInt, Field(ge=0, le=10080)]
EffortMinutes = tuple[Minutes, Minutes, Minutes]


class Recording(WireRecord):
    baseline_run_id: RunIdentity
    candidate_run_id: RunIdentity
    human_minutes: EffortMinutes | None = None


class Pair(WireRecord):
    example: ReviewedCase
    candidate_run_id: RunIdentity
    human_minutes: EffortMinutes | None = None
    additional: Annotated[tuple[Recording, ...], Field(max_length=2)] = ()


class Matrix(WireRecord):
    action: Literal["preview", "benchmark"]
    cases: Annotated[tuple[Pair, ...], Field(min_length=1, max_length=8)]
    soft_usd: Money | None = None
    plan_digest: Sha256 | None = None
    accept_unknown_or_over: StrictBool = False

    @model_validator(mode="after")
    def pinned(self) -> Self:
        if (self.action == "benchmark") != (self.plan_digest is not None):
            raise ValueError("preview the benchmark first")
        return self


class Stop(WireRecord):
    action: Literal["stop"]
    benchmark_key: Reference


class Decide(WireRecord):
    action: Literal["confirm", "reject"]
    cause_id: Sha256
    reason: Reference


class Handoff(WireRecord):
    soft_usd: Money | None = None
    action: Literal["handoff"]
    cause_id: Sha256
    benchmark_key: Reference
    cases: Annotated[tuple[Pair, ...], Field(min_length=2, max_length=8)]


class ReviewCommand(WireRecord):
    key: Reference
    operation: Annotated[
        Assess | Draft | Matrix | Stop | Decide | Handoff, Field(discriminator="action")
    ]

    @classmethod
    def decode(cls, data: bytes | bytearray) -> Self:
        return cls.model_validate(decode_strict_json(data, REVIEW_BYTES, 10))


class Assessment(WireRecord):
    task_id: Reference
    checker: Reference
    check: Check
    reason: Reason | None
    step: str
    attempt_id: str | None
    evidence: Sha256
    judge: Judgment
    rubric: str
    calibrated: Literal[False] = False
    profile_digest: Sha256 | None = None
    model: str | None = None
    citation: str | None = None
    request_digest: Sha256 | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    judge_microusd: int | None = None
    needs_human_review: bool


class Score(WireRecord):
    variant: Literal["code", "graph", "candidate"]
    version: str
    passed: StrictInt
    first_passes: StrictInt
    stable_passes: StrictInt
    human_minutes: str | None
    known_usd: str | None
    usd_estimate: str | None


class CaseScore(WireRecord):
    repeat: StrictInt
    case_id: Reference
    code: Check
    graph: Check
    candidate: Check
    change: Literal["fixed", "regressed", "still_passing", "still_failing", "unpaired"]


class BenchmarkReport(WireRecord):
    mode: Literal["recorded"] = "recorded"
    plan_digest: Sha256
    checker: Reference
    trials: StrictInt
    repeats: StrictInt
    without_model: StrictInt
    live_calls: Literal[0] = 0
    usd_estimate: str | None
    known_usd: str | None
    budget: Literal["unknown", "over", "within", "unset"]
    state: Literal["preview", "running", "finished", "cancelled"]
    scores: tuple[Score, ...] = ()
    cases: tuple[CaseScore, ...] = ()
    recommendation: str | None = None
    reason: str
    release: Literal["manual"] = "manual"


class ReleaseEffect(WireRecord):
    pinned_version: GraphVersionReference
    pinned_at: Instant
    status: Literal["recurred", "incomplete", "no_observations", "not_seen"]
    checked: StrictInt
    recurred: StrictInt
    unknown: StrictInt


class Cause(WireRecord):
    follow_up: ReleaseEffect | None = None
    cause_id: Sha256
    reason: Reason
    step: str
    tasks: StrictInt
    runs: tuple[RunIdentity, ...]
    attempts: StrictInt
    status: Literal["hypothesis", "confirmed", "rejected"]
    proposed_change: Literal["require_wait_for_update", "revise_quote_prompt"] | None


class ReviewEntry(WireRecord):
    key: Reference
    run_id: RunIdentity
    version_id: GraphVersionReference
    action: Literal[
        "assess",
        "draft",
        "preview",
        "benchmark",
        "stop",
        "confirm",
        "reject",
        "handoff",
    ]
    at: Instant
    actor_digest: Sha256
    expires_at: Instant | None
    assessment: Assessment | None = None
    comparison: BenchmarkReport | None = None
    cause_id: Sha256 | None = None
    reason: Reference | None = None
    benchmark_key: Reference | None = None
    sources: tuple[RunIdentity, ...]


class Interval(WireRecord):
    path: str
    activity: Literal["work", "worker", "review", "ci", "next_action", "dependency"]
    start_seconds: float
    seconds: float


class Pending(WireRecord):
    path: str
    kind: Literal["worker", "review", "ci", "next_action", "dependency"]


class StepStats(WireRecord):
    path: str
    run_ids: tuple[RunIdentity, ...]
    retries: int
    attempts: int
    partial: int
    work_seconds: float
    wait_seconds: dict[str, float]


class TransitionStats(WireRecord):
    source: str
    target: str
    runs: tuple[RunIdentity, ...]
    selection_share: float | None


class RunReview(WireRecord):
    run_id: RunIdentity
    version_id: GraphVersionReference
    graph: str
    origin: Literal["production", "evaluation", "experiment", "unknown"]
    status: str
    partial: bool
    elapsed_seconds: float | None
    active_seconds: float
    work_seconds: float
    human_minutes: int | None
    pending: tuple[Pending, ...]
    intervals: tuple[Interval, ...]
    sample: tuple[RunIdentity, ...]
    steps: tuple[StepStats, ...]
    transitions: tuple[TransitionStats, ...]
    known_usd: str | None
    usd_estimate: str | None
    entries: tuple[ReviewEntry, ...]
    causes: tuple[Cause, ...]
    evidence_expires_at: Instant | None
    can_review: bool
    judge_enabled: bool


class ReviewReceipt(WireRecord):
    run_id: RunIdentity
    key: Reference
    draft: CaseDraft | None = None
    entry: ReviewEntry | None = None

    @model_validator(mode="after")
    def bound(self) -> Self:
        if (
            (self.entry is None) == (self.draft is None)
            or (
                self.entry
                and (self.entry.run_id != self.run_id or self.entry.key != self.key)
            )
            or (self.draft and self.draft.run_id != self.run_id)
        ):
            raise ValueError("invalid receipt")
        return self
