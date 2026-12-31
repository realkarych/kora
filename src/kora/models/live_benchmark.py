from typing import Annotated, ClassVar, Literal, Self

from pydantic import (
    AfterValidator,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    ValidationInfo,
    model_validator,
)

from kora.ir.cost import Money
from kora.models.errors import WireRecord
from kora.models.run_events import RunIdentity
from kora.models.runs import GraphVersionReference
from kora.protocols.eval_cases import Reference, ReviewedCase
from kora.protocols.identity import Sha256

Mode = Literal["recorded", "live"]
State = Literal["preview", "running", "finished", "cancelled", "failed", "timeout"]
Outcome = Literal["pass", "fail", "incomplete"]
Change = Literal["fixed", "regressed", "still_passing", "still_failing", "unpaired"]
Minutes = Annotated[StrictInt, Field(ge=0, le=10080)]
RECORDED_ATTEMPTS = 64


class MatrixLimits(WireRecord):
    max_trials: Annotated[StrictInt, Field(ge=1, le=36)] = 36
    max_attempts: Annotated[StrictInt, Field(ge=1, le=RECORDED_ATTEMPTS)] = (
        RECORDED_ATTEMPTS
    )
    max_events: Annotated[StrictInt, Field(ge=1, le=400)] = 400
    timeout_seconds: Annotated[StrictInt, Field(ge=1, le=10)] = 10
    max_parallel: Annotated[StrictInt, Field(ge=1, le=4)] = 1


class LiveMatrixLimits(MatrixLimits):
    max_attempts: Annotated[StrictInt, Field(ge=1, le=4)] = 4


def _mode_limits(limits: MatrixLimits, info: ValidationInfo) -> MatrixLimits:
    if info.data.get("mode") == "live":
        return LiveMatrixLimits.model_validate(limits.model_dump(exclude_unset=True))
    return limits


ModeLimits = Annotated[MatrixLimits, AfterValidator(_mode_limits)]
MATRIX_CONFIG = ConfigDict(
    json_schema_extra={
        "if": {"properties": {"mode": {"const": "live"}}},
        "then": {"properties": {"limits": LiveMatrixLimits.model_json_schema()}},
    }
)


class MatrixProfile(WireRecord):
    name: Reference
    harness: Reference
    model: Reference
    effort: Reference | None = None
    skills: tuple[Reference, ...] = Field(default=(), max_length=8)
    instructions: Reference | None = None
    estimated_usd: Money | None = None
    subscription: StrictBool = False

    @model_validator(mode="after")
    def validate_profile(self) -> Self:
        if self.subscription and self.estimated_usd is not None:
            raise ValueError("subscription price is unknown")
        if len(set(self.skills)) != len(self.skills):
            raise ValueError("duplicate skill")
        return self


class MatrixVariant(WireRecord):
    variant_id: Reference
    version_id: GraphVersionReference
    profile: Reference | None = None
    recordings: tuple[RunIdentity, ...] = Field(default=(), max_length=18)
    human_minutes: tuple[Minutes, ...] = Field(default=(), max_length=18)


class MatrixRequest(WireRecord):
    model_config: ClassVar[ConfigDict] = MATRIX_CONFIG

    action: Literal["matrix_preview", "matrix_run"]
    mode: Mode
    cases: tuple[ReviewedCase, ...] = Field(min_length=1, max_length=8)
    variants: tuple[MatrixVariant, ...] = Field(min_length=1, max_length=6)
    plain: StrictBool = False
    repeats: Annotated[StrictInt, Field(ge=1, le=6)] = 1
    limits: ModeLimits = Field(default_factory=MatrixLimits, validate_default=True)
    soft_usd: Money | None = None
    plan_digest: Sha256 | None = None
    accept_unknown_or_over: StrictBool = False
    authorize_spend: StrictBool = False

    @model_validator(mode="after")
    def validate_matrix(self) -> Self:
        slots = len(self.cases) * self.repeats
        columns = len(self.variants) + int(self.plain)
        if columns < 2 or slots * columns > self.limits.max_trials:
            raise ValueError("invalid workload")
        if (self.action == "matrix_run") != (self.plan_digest is not None):
            raise ValueError("preview required")
        if self.authorize_spend and (
            self.mode != "live" or self.action != "matrix_run"
        ):
            raise ValueError("unexpected authorization")
        if self.variants[0].version_id != self.cases[0].version_id:
            raise ValueError("the baseline must use the selected version")
        seen: set[str] = set()
        for variant in self.variants:
            if variant.variant_id == "code" or len(variant.human_minutes) not in (
                0,
                slots,
            ):
                raise ValueError("invalid variant")
            if self.mode == "live":
                if variant.recordings or not variant.profile:
                    raise ValueError("live profiles only")
            else:
                if variant.profile or len(variant.recordings) != slots:
                    raise ValueError("recorded outputs only")
                for identity in variant.recordings:
                    if identity in seen:
                        raise ValueError("recording reused")
                    seen.add(identity)
        return self


class PreflightCell(WireRecord):
    case_id: Reference
    repeat: int
    variant_id: Reference
    issue: (
        Literal[
            "profile_unavailable",
            "unsupported_graph",
            "input_mismatch",
            "recording_limit",
            "recording_mismatch",
        ]
        | None
    )
    usd_estimate: Money | None


class MatrixRow(WireRecord):
    case_id: Reference
    repeat: int
    variant_id: Reference
    outcome: Outcome
    change: Change
    defect_masked: bool


class MatrixScore(WireRecord):
    variant_id: Reference
    version_id: GraphVersionReference | None
    profile: MatrixProfile | None
    passed: int
    planned: int
    incomplete: int
    pass_rate: float
    first_round_pass: float
    all_round_stability: float
    defect_masked: bool
    pareto: bool
    usd_estimate: Money | None
    known_usd: Money | None
    tokens: int | None
    latency_ms: float | None
    human_minutes: str | None


class MatrixReport(WireRecord):
    model_config: ClassVar[ConfigDict] = MATRIX_CONFIG

    mode: Mode
    state: State
    plan_digest: Sha256
    baseline: Reference
    checker: Reference
    limits: ModeLimits
    repeats: int
    trials: int
    with_model: int
    without_model: int
    completed: int = 0
    soft_usd: Money | None
    usd_estimate: Money | None
    known_usd: Money | None
    budget: Literal["unknown", "over", "within", "unset"]
    publication: Literal[False] = False
    production_triggers: Literal[False] = False
    external_writes: Literal[False] = False
    inbox_waits: Literal[0] = 0
    preflight: tuple[PreflightCell, ...]
    scores: tuple[MatrixScore, ...] = ()
    rows: tuple[MatrixRow, ...] = ()
