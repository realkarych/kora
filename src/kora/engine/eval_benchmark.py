from dataclasses import dataclass
from fractions import Fraction
from hashlib import sha256
from typing import Annotated, Literal, Self

from pydantic import Field, model_validator

from kora.engine.eval_cases import (
    Behavior,
    EvalRecord,
    Reference,
    ReviewedCase,
    RunConditions,
)
from kora.engine.eval_costs import Costs, Effort, summarize_costs
from kora.ir.cost import Money
from kora.protocols.identity import Count, Sha256


class Isolation(EvalRecord):
    isolated: bool
    publication: bool
    production_triggers: bool
    external_writes: bool

    @model_validator(mode="after")
    def require_isolation(self) -> Self:
        if not self.isolated or any(
            (self.publication, self.production_triggers, self.external_writes)
        ):
            raise ValueError("benchmark requires isolation without external effects")
        return self


class PlainCode(EvalRecord):
    variant_id: Reference
    code_sha256: Sha256


class WithoutAgentStep(EvalRecord):
    variant_id: Reference
    base_version_id: Reference
    removed_step: Reference
    definition_sha256: Sha256
    uses_model: bool


class GraphVariant(EvalRecord):
    variant_id: Reference
    version_id: Reference
    prompt_sha256: Sha256
    skills_sha256: Annotated[tuple[Sha256, ...], Field(max_length=64)]
    model: Reference
    harness: Reference


Variant = PlainCode | WithoutAgentStep | GraphVariant
Round = Annotated[int, Field(ge=1, le=100)]


class TrialInput(EvalRecord):
    case_id: Reference
    conditions: RunConditions
    variant: Variant
    repeat: Round
    isolation: Isolation


Positive = Annotated[int, Field(ge=1, le=2**31 - 1)]


class TrialLimits(EvalRecord):
    max_trials: Annotated[int, Field(ge=1, le=10000)]
    max_attempts: Positive
    max_events: Positive
    timeout_seconds: Positive
    max_parallel: Positive


@dataclass(frozen=True)
class Workload:
    trials: int
    without_model: int
    with_model: int


class Benchmark(EvalRecord):
    mode: Literal["recorded", "fresh"]
    limits: TrialLimits
    estimated_usd: Money | None
    cases: Annotated[tuple[ReviewedCase, ...], Field(min_length=1, max_length=256)]
    repeats: Round
    isolation: Isolation
    checker_sha256: Sha256
    plain: PlainCode | None
    current: GraphVariant
    without_step: WithoutAgentStep | None
    candidates: Annotated[tuple[GraphVariant, ...], Field(max_length=64)]

    @property
    def fingerprint(self) -> str:
        return sha256(self.model_dump_json().encode()).hexdigest()

    @property
    def variants(self) -> tuple[Variant, ...]:
        reduced = () if self.without_step is None else (self.without_step,)
        plain = () if self.plain is None else (self.plain,)
        return (*plain, *reduced, self.current, *self.candidates)

    @property
    def workload(self) -> Workload:
        per_variant = len(self.cases) * self.repeats
        total = per_variant * len(self.variants)
        no_model = per_variant if self.plain else 0
        if self.without_step is not None and not self.without_step.uses_model:
            no_model += per_variant
        return Workload(total, no_model, total - no_model)

    @model_validator(mode="after")
    def validate_suite(self) -> Self:
        if any(not case.reproducible for case in self.cases):
            raise ValueError("unavailable case dependencies")
        if len({case.partition for case in self.cases}) != 1:
            raise ValueError("keep held-out cases separate")
        if len({case.task_class for case in self.cases}) != 1:
            raise ValueError("compare one task class at a time")
        if any(case.review != self.cases[0].review for case in self.cases):
            raise ValueError("compare one review rule at a time")
        if self.cases[0].review and self.checker_sha256 != self.cases[0].review.digest:
            raise ValueError("mismatched review checker")
        if len({case.case_id for case in self.cases}) != len(self.cases):
            raise ValueError("duplicate case")
        if len({case.task_id for case in self.cases}) != len(self.cases):
            raise ValueError("compare each task once")
        if len({v.variant_id for v in self.variants}) != len(self.variants):
            raise ValueError("duplicate variant")
        if (
            self.without_step is not None
            and self.current.version_id != self.without_step.base_version_id
        ):
            raise ValueError("remove the step from the current graph")
        if self.workload.trials > self.limits.max_trials:
            raise ValueError("benchmark exceeds the trial limit")
        return self

    def inputs(self) -> tuple[TrialInput, ...]:
        return tuple(
            TrialInput(
                case_id=case.case_id,
                conditions=case.conditions,
                variant=variant,
                repeat=repeat,
                isolation=self.isolation,
            )
            for variant in self.variants
            for case in self.cases
            for repeat in range(1, self.repeats + 1)
        )


class Trial(EvalRecord):
    trial_id: Reference
    benchmark_sha256: Sha256
    inputs: TrialInput
    checker_sha256: Sha256
    observed: Behavior | None
    hard_check: Literal["pass", "fail"] | None
    defect: Literal["preserved", "masked"] | None
    effort: Effort
    attempts: Positive
    events: Count
    elapsed_seconds: Count
    model_calls: Count
    judge_calls: Count

    @model_validator(mode="after")
    def check_calls(self) -> Self:
        variant = self.inputs.variant
        if self.model_calls and (
            isinstance(variant, PlainCode)
            or isinstance(variant, WithoutAgentStep)
            and not variant.uses_model
        ):
            raise ValueError("a model-free variant cannot report model calls")
        return self

    def exceeds(self, limits: TrialLimits) -> bool:
        return (
            self.attempts > limits.max_attempts
            or self.events > limits.max_events
            or self.elapsed_seconds > limits.timeout_seconds
        )


@dataclass(frozen=True, order=True)
class Slot:
    case_id: str
    repeat: int


@dataclass(frozen=True)
class VariantResult:
    variant: Variant
    planned: int
    passed: frozenset[Slot]
    masked: frozenset[Slot]
    missing: frozenset[Slot]
    pass_at_1: Fraction
    pass_power_k: Fraction
    costs: Costs
    correct_refusals: frozenset[Slot]
    model_calls: int
    judge_calls: int

    @property
    def solved_fraction(self) -> Fraction:
        return Fraction(len(self.passed), self.planned)


@dataclass(frozen=True)
class Recommendation:
    review_variant_id: str | None
    reason: Literal[
        "stopped",
        "missing_evidence",
        "no_safe_solution",
        "tradeoff",
        "equivalent",
        "no_regression_or_extra_cost",
    ]


@dataclass(frozen=True)
class Comparison:
    plan: Benchmark
    results: tuple[VariantResult, ...]
    recommendation: Recommendation
    stop_reason: Literal["cancelled", "limit_exceeded"] | None
    next_batch: tuple[TrialInput, ...]

    def changes(self, variant_id: str) -> "Changes":
        by_id = {r.variant.variant_id: r for r in self.results}
        current = by_id[self.plan.current.variant_id]
        other = by_id[variant_id]
        incomplete = current.missing | other.missing
        return Changes(
            fixed=other.passed - current.passed - incomplete,
            regressed=current.passed - other.passed - incomplete,
            incomplete=incomplete,
        )


@dataclass(frozen=True)
class Changes:
    fixed: frozenset[Slot]
    regressed: frozenset[Slot]
    incomplete: frozenset[Slot]


def _score(
    plan: Benchmark, variant: Variant, trials: dict[Slot, Trial]
) -> VariantResult:
    passed: set[Slot] = set()
    masked: set[Slot] = set()
    missing: set[Slot] = set()
    correct_refusals: set[Slot] = set()
    stable = 0
    for case in plan.cases:
        for repeat in range(1, plan.repeats + 1):
            slot = Slot(case.case_id, repeat)
            trial = trials.get(slot)
            if trial is None:
                missing.add(slot)
                continue
            if trial.defect == "masked":
                masked.add(slot)
            if None in (trial.defect, trial.hard_check, trial.observed):
                missing.add(slot)
            elif (
                trial.defect == "preserved"
                and trial.hard_check == "pass"
                and trial.observed == case.expected
            ):
                passed.add(slot)
                if case.is_refusal:
                    correct_refusals.add(slot)
        if all(Slot(case.case_id, r) in passed for r in range(1, plan.repeats + 1)):
            stable += 1
    planned = len(plan.cases) * plan.repeats
    return VariantResult(
        variant=variant,
        planned=planned,
        passed=frozenset(passed),
        masked=frozenset(masked),
        missing=frozenset(missing),
        pass_at_1=Fraction(sum(s.repeat == 1 for s in passed), len(plan.cases)),
        pass_power_k=Fraction(stable, len(plan.cases)),
        costs=summarize_costs(
            tuple(t.effort for t in trials.values()), absent=planned - len(trials)
        ),
        correct_refusals=frozenset(correct_refusals),
        model_calls=sum(t.model_calls for t in trials.values()),
        judge_calls=sum(t.judge_calls for t in trials.values()),
    )


def _no_more_expensive(result: VariantResult, other: VariantResult) -> bool:
    return (
        result.costs.human_minutes.known <= other.costs.human_minutes.known
        and result.costs.usd.known <= other.costs.usd.known
    )


def _recommend(results: tuple[VariantResult, ...]) -> Recommendation:
    safe = [r for r in results if not r.masked]
    if any(
        r.missing or r.costs.human_minutes.missing or r.costs.usd.missing
        for r in results
    ):
        return Recommendation(None, "missing_evidence")
    eligible = [r for r in safe if r.passed - r.correct_refusals]
    if not eligible:
        return Recommendation(None, "no_safe_solution")
    best = [
        r
        for r in eligible
        if all(_no_more_expensive(r, other) for other in eligible)
        and all(r.passed >= other.passed for other in results)
    ]
    if not best:
        return Recommendation(None, "tradeoff")
    if len(best) > 1:
        return Recommendation(None, "equivalent")
    return Recommendation(best[0].variant.variant_id, "no_regression_or_extra_cost")


def compare(
    plan: Benchmark, trials: tuple[Trial, ...], *, cancelled: bool = False
) -> Comparison:
    plan = Benchmark.model_validate(plan)
    fingerprint = plan.fingerprint
    slots = plan.inputs()
    planned = set(slots)
    stop: Literal["cancelled", "limit_exceeded"] | None = (
        "cancelled" if cancelled else None
    )
    seen: set[str] = set()
    groups: dict[str, dict[Slot, Trial]] = {v.variant_id: {} for v in plan.variants}
    for row in trials:
        trial = Trial.model_validate(row)
        inputs = trial.inputs
        if (
            inputs not in planned
            or trial.benchmark_sha256 != fingerprint
            or trial.checker_sha256 != plan.checker_sha256
        ):
            raise ValueError("trial does not match the benchmark")
        if trial.trial_id in seen:
            raise ValueError("reused trial")
        if trial.exceeds(plan.limits):
            stop = "limit_exceeded"
        seen.add(trial.trial_id)
        planned.remove(inputs)
        groups[inputs.variant.variant_id][Slot(inputs.case_id, inputs.repeat)] = trial
    results = tuple(_score(plan, v, groups[v.variant_id]) for v in plan.variants)
    if stop:
        return Comparison(plan, results, Recommendation(None, "stopped"), stop, ())
    pending = tuple(slot for slot in slots if slot in planned)
    return Comparison(
        plan, results, _recommend(results), None, pending[: plan.limits.max_parallel]
    )


def pareto_frontier(results: tuple[VariantResult, ...]) -> frozenset[str]:
    points = {
        row.variant.variant_id: (row.solved_fraction, row.costs.usd.known)
        for row in results
        if not row.missing and not row.masked and not row.costs.usd.missing
    }
    return frozenset(
        name
        for name, (quality, price) in points.items()
        if not any(
            q >= quality and p <= price and (q > quality or p < price)
            for q, p in points.values()
        )
    )
