from typing import Annotated, Literal, Self

from pydantic import (
    MISSING,
    Field,
    StrictBool,
    StrictInt,
    ValidationError,
    model_validator,
)

from kora.ir.cost import Money
from kora.ir.diagnostics import Diagnostic
from kora.ir.vcs_ref_json import JsonRefusal, decode_strict_json
from kora.models.errors import WireRecord
from kora.models.improvement import (
    Finding,
    GraphDraft,
    GraphPullRequest,
    Pair,
    Proposal,
    Propose,
    Remark,
    ReviewRemark,
)
from kora.models.improvement import Recording as Recording
from kora.models.judge import (
    ConfigureJudge,
    JudgeCalibrate,
    JudgeOutcome,
    JudgePreflight,
    JudgeReport,
    JudgeRun,
    JudgeSettings,
)
from kora.models.live_benchmark import MatrixProfile, MatrixReport, MatrixRequest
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
from kora.protocols.improvement import GraphEdit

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
    judge: StrictBool | MISSING = MISSING
    judge_revision: Sha256 | MISSING = MISSING
    example: ReviewedCase | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def check_example(self) -> Self:
        if self.judge is not MISSING and self.judge_revision is not MISSING:
            raise ValueError("select one judge mode")
        if self.example and (
            not self.example.reproducible
            or self.example.task_id != self.task_id
            or self.example.expected != self.expected
        ):
            raise ValueError("assessment does not match the reviewed case")
        return self


class Draft(WireRecord):
    action: Literal["draft"]
    case_id: Reference
    task_id: Reference
    revision: Revision
    source: Literal["success", "failure", "correct_refusal", "manual_rework"]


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


class ReviewInputError(ValueError):
    def __init__(self, path: tuple[str | int, ...], message: str) -> None:
        super().__init__(message)
        self.finding = Diagnostic(code="API003", message=message, path=path)


def review_size_error() -> ReviewInputError:
    return ReviewInputError(("command",), "Review commands cannot exceed 64 KiB.")


def _command_error(error: ValidationError) -> ReviewInputError:
    issues = error.errors(include_input=False, include_context=False, include_url=False)
    issue = issues[0]
    path = issue["loc"]
    if issue["type"] == "extra_forbidden":
        path = path[:-1]
    if path[:1] == ("operation",):
        path = ("operation", *path[2:])
        if issue["type"] in ("union_tag_invalid", "union_tag_not_found"):
            return ReviewInputError(
                ("operation", "action"),
                "Set operation.action to assess, draft, preview, benchmark, "
                "matrix_preview, matrix_run, stop, confirm, reject, handoff, "
                "remark, propose, graph_draft, judge_settings, judge_preflight, "
                "judge or judge_calibrate.",
            )
    if not path:
        return ReviewInputError(
            ("command",), "Supply a JSON object with only key and operation."
        )
    field = ".".join(map(str, path))
    if issue["type"] == "missing":
        if path == ("key",) and len(issues) == 2 and issues[1]["type"] == "missing":
            return ReviewInputError(path, "Missing review fields key and operation.")
        return ReviewInputError(path, f"Missing required review field {field}.")
    if issue["type"] in ("extra_forbidden", "diagnostic_field_unknown"):
        return ReviewInputError(path, f"Remove unsupported fields from {field}.")
    if path == ("key",) or path == ("operation", "task_id"):
        return ReviewInputError(
            path,
            f"Use a non-sensitive ID for {field}. Start with a letter or digit "
            "and use 1-64 ASCII letters, digits, dots, underscores or hyphens.",
        )
    if path == ("operation", "judge"):
        return ReviewInputError(path, "Use true or false for operation.judge.")
    if path == ("operation",) and issue["type"] == "model_attributes_type":
        return ReviewInputError(path, "Supply operation as an object with an action.")
    return ReviewInputError(
        path, f"Invalid review field {field}. Check the selected action's schema."
    )


class ReviewCommand(WireRecord):
    key: Reference
    operation: Annotated[
        Assess
        | Draft
        | Matrix
        | MatrixRequest
        | Stop
        | Decide
        | Handoff
        | Remark
        | Propose
        | GraphDraft
        | ConfigureJudge
        | JudgeCalibrate
        | JudgePreflight
        | JudgeRun,
        Field(discriminator="action"),
    ]

    @classmethod
    def decode(cls, data: bytes | bytearray) -> Self:
        value = decode_strict_json(data, REVIEW_BYTES, 10)
        if value is JsonRefusal.SIZE:
            raise review_size_error()
        if value is JsonRefusal.DECODE:
            raise ReviewInputError(
                ("command",),
                "Expected valid JSON with unique keys and at most 10 levels.",
            )
        try:
            return cls.model_validate(value)
        except ValidationError as error:
            raise _command_error(error) from None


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
    judge_revision: Sha256 | MISSING = MISSING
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
    previous_version: GraphVersionReference
    rollback_recommended: StrictBool
    pinned_version: GraphVersionReference
    pinned_at: Instant
    status: Literal["recurred", "incomplete", "no_observations", "not_seen"]
    checked: StrictInt
    recurred: StrictInt
    unknown: StrictInt


class Cause(WireRecord):
    follow_up: ReleaseEffect | None = None
    cause_id: Sha256
    reason: Reference
    task_class: Reference
    version_id: GraphVersionReference
    interventions: StrictInt
    reworked_runs: tuple[RunIdentity, ...]
    allowed_changes: tuple[GraphEdit, ...]
    finding: Finding | None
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
        "matrix_preview",
        "matrix_run",
        "stop",
        "confirm",
        "reject",
        "handoff",
        "remark",
        "propose",
        "graph_draft",
        "judge_settings",
        "judge",
        "judge_preflight",
        "judge_calibrate",
    ]
    at: Instant
    actor_digest: Sha256
    expires_at: Instant | None
    judgment: JudgeOutcome | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    assessment: Assessment | None = None
    remark: ReviewRemark | None = None
    proposal: Proposal | None = None
    graph_draft: GraphPullRequest | None = None
    comparison: BenchmarkReport | None = None
    matrix: MatrixReport | None = None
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
    checker: Reference | MISSING = MISSING
    outcomes: tuple[Behavior, ...] = Field(
        default=(), max_length=32, exclude_if=lambda labels: not labels
    )
    judge_enabled: bool
    judge_settings: JudgeSettings | MISSING = MISSING
    configurable_judge: bool = False
    matrix_profiles: tuple[MatrixProfile, ...] = ()


class ReviewReceipt(WireRecord):
    run_id: RunIdentity
    key: Reference
    judge_settings: JudgeSettings | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    draft: CaseDraft | None = None
    entry: ReviewEntry | None = None
    judge: JudgeReport | None = Field(
        default=None, exclude_if=lambda value: value is None
    )

    @model_validator(mode="after")
    def bound(self) -> Self:
        if (
            sum(
                item is not None
                for item in (self.entry, self.draft, self.judge, self.judge_settings)
            )
            != 1
            or (
                self.entry
                and (self.entry.run_id != self.run_id or self.entry.key != self.key)
            )
            or (self.draft and self.draft.run_id != self.run_id)
        ):
            raise ValueError("invalid receipt")
        return self
