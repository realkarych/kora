from decimal import Decimal
from hashlib import sha256

from kora.engine.eval_benchmark import (
    Benchmark,
    GraphVariant,
    Isolation,
    PlainCode,
    Trial,
    TrialLimits,
    WithoutAgentStep,
)
from kora.engine.eval_cases import Behavior, ReviewedCase, RunConditions
from kora.engine.eval_costs import Effort


def example(
    number: int = 1,
    expected: Behavior = "change",
    *,
    task_class: str = "flaky_test",
    observation: str = "late update",
) -> ReviewedCase:
    fixture = f"expected ready, got pending: {observation} {number}"
    return ReviewedCase(
        case_id=f"c{number}",
        task_class=task_class,
        task_id=f"T{number}",
        run_id=f"r{number}",
        version_id="v1",
        source="failure",
        conditions=RunConditions(
            revision="a" * 40,
            fixture_sha256=sha256(fixture.encode()).hexdigest(),
            environment_sha256="b" * 64,
        ),
        reproducible=True,
        partition="held_out",
        label_revision=1,
        expected=expected,
        sanitization="reviewed_redacted",
        reviewer_id="curator",
    )


def plan_for(
    *cases: ReviewedCase, repeats: int = 1, reduced: bool = False
) -> Benchmark:
    current = GraphVariant(
        variant_id="A",
        version_id="v1",
        prompt_sha256="c" * 64,
        skills_sha256=("d" * 64,),
        model="model-1",
        harness="harness-1",
    )
    return Benchmark(
        mode="recorded",
        cases=cases,
        repeats=repeats,
        limits=TrialLimits(
            max_trials=100,
            max_attempts=2,
            max_events=40,
            timeout_seconds=30,
            max_parallel=2,
        ),
        estimated_usd=None,
        isolation=Isolation(
            isolated=True,
            publication=False,
            production_triggers=False,
            external_writes=False,
        ),
        checker_sha256="1" * 64,
        plain=PlainCode(variant_id="rule", code_sha256="2" * 64),
        current=current,
        without_step=WithoutAgentStep(
            variant_id="reduced",
            base_version_id="v1",
            removed_step="summarize",
            definition_sha256="3" * 64,
            uses_model=True,
        )
        if reduced
        else None,
        candidates=(
            GraphVariant(
                variant_id="B",
                version_id="v2",
                prompt_sha256="4" * 64,
                skills_sha256=("5" * 64,),
                model="model-2",
                harness="harness-2",
            ),
        ),
    )


def effort(usd: str | None = "0.12") -> Effort:
    return Effort(
        human_minutes=Decimal("2.5"),
        execution_usd=usd,
        verification_usd="0",
        judge_usd="0",
        improvement_usd="0",
        experiment_usd="0",
    )


def trials_for(plan: Benchmark) -> tuple[Trial, ...]:
    labels: dict[str, Behavior] = {case.case_id: case.expected for case in plan.cases}
    return tuple(
        Trial(
            trial_id=f"t{index}",
            benchmark_sha256=plan.fingerprint,
            inputs=slot,
            checker_sha256=plan.checker_sha256,
            observed=labels[slot.case_id],
            hard_check="pass",
            defect="preserved",
            effort=effort("0.03" if slot.variant == plan.plain else "0.12"),
            attempts=1,
            events=10,
            elapsed_seconds=4,
            model_calls=0 if slot.variant == plan.plain else 1,
            judge_calls=1,
        )
        for index, slot in enumerate(plan.inputs())
    )
