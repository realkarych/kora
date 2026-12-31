from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal
from hashlib import sha256
from typing import Literal

from pydantic import TypeAdapter
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.api.review_checks import Checked, Fixture, fixture, verify_example
from kora.api.review_contract import contract, review_source
from kora.api.review_history import events
from kora.api.run_cost_route import cost_tree
from kora.db import run_reviews as store
from kora.db.run_cost import read_attempt_costs
from kora.db.run_event_reads import run_event_scope
from kora.engine.approval_cost_totals import money_text
from kora.engine.eval_benchmark import (
    Benchmark,
    GraphVariant,
    Isolation,
    PlainCode,
    Slot,
    Trial,
    TrialLimits,
    compare,
)
from kora.engine.eval_costs import Effort
from kora.ir.cost import RunCost
from kora.models.live_benchmark import RECORDED_ATTEMPTS
from kora.models.run_events import RunIdentity
from kora.models.run_review import (
    BenchmarkReport,
    CaseScore,
    Check,
    Pair,
    Recording,
    Score,
)

LEGACY_RECORDED_ATTEMPTS = 4
LIMITS = TrialLimits(
    max_trials=36,
    max_attempts=RECORDED_ATTEMPTS,
    max_events=400,
    timeout_seconds=5,
    max_parallel=1,
)
ISOLATION = Isolation(
    isolated=True, publication=False, production_triggers=False, external_writes=False
)
RunId = TypeAdapter(RunIdentity)


@dataclass(frozen=True)
class RecordedRun:
    source: store.ReviewSource
    sample: Fixture
    cost: RunCost
    attempts: int
    events: int


@dataclass(frozen=True)
class Prepared:
    plan: Benchmark
    inputs: dict[str, RecordedRun]
    preview: BenchmarkReport
    pairs: tuple[Pair, ...]

    def legacy_approval(self, soft_usd: str | None) -> "Prepared | None":
        if any(row.attempts > LEGACY_RECORDED_ATTEMPTS for row in self.inputs.values()):
            return None
        limits = {
            **self.plan.limits.model_dump(),
            "max_attempts": LEGACY_RECORDED_ATTEMPTS,
        }
        plan = Benchmark.model_validate({**self.plan.model_dump(), "limits": limits})
        digest = _plan_digest(plan, self.pairs, soft_usd)
        preview = BenchmarkReport.model_validate(
            {**self.preview.model_dump(), "plan_digest": digest}
        )
        return replace(self, plan=plan, preview=preview)


def _plan_digest(plan: Benchmark, cases: tuple[Pair, ...], soft_usd: str | None) -> str:
    return sha256(
        (
            plan.fingerprint
            + "|".join(pair.model_dump_json() for pair in cases)
            + "|"
            + str(soft_usd)
        ).encode()
    ).hexdigest()


def _variant(name: str, item: store.ReviewSource) -> GraphVariant:
    return GraphVariant(
        variant_id=name,
        version_id="gv_" + item.graph.version_id,
        prompt_sha256=item.deployment_digest,
        skills_sha256=(),
        model="unverified",
        harness="recorded",
    )


def recordings(pair: Pair) -> tuple[Recording, ...]:
    return (
        Recording(
            baseline_run_id=pair.example.run_id,
            candidate_run_id=pair.candidate_run_id,
            human_minutes=pair.human_minutes,
        ),
        *pair.additional,
    )


async def prepare(
    reader: AsyncConnection,
    ns: str,
    selected: store.ReviewSource,
    cases: tuple[Pair, ...],
    soft_usd: str | None,
    now: datetime,
) -> Prepared:
    if cases[0].example.run_id != "run_" + selected.id:
        raise ValueError("first case must anchor the report")
    sources: dict[str, store.ReviewSource] = {}
    repeats = 1 + len(cases[0].additional)
    if len(cases) * repeats * 3 > LIMITS.max_trials:
        raise ValueError("too many trials")
    candidate: str | None = None
    for pair in cases:
        if len(recordings(pair)) != repeats:
            raise ValueError("inconsistent repeats")
        for row in recordings(pair):
            for name in (row.baseline_run_id, row.candidate_run_id):
                identity = RunId.validate_python(name)[4:]
                if name in sources or not await run_event_scope(reader, ns, identity):
                    raise ValueError("unexpected run")
                item = await review_source(reader, ns, identity)
                if (
                    not item.eligible(now)
                    or (item.legacy_encoding or selected.legacy_encoding)
                    and item.graph.graph_id != selected.graph.graph_id
                ):
                    raise ValueError("not a production run")
                sources[name] = item
            a, b = sources[row.baseline_run_id], sources[row.candidate_run_id]
            if (
                a.graph != selected.graph
                or a.graph.version_id == b.graph.version_id
                or candidate is not None
                and candidate != b.graph.version_id
            ):
                raise ValueError("invalid graph version")
            candidate = b.graph.version_id
    records: dict[str, RecordedRun] = {}
    known: list[Decimal] = []
    prices: list[Decimal] = []
    baseline_rule = await contract(reader, ns, selected)
    candidate_source = sources[cases[0].candidate_run_id]
    if baseline_rule is None or baseline_rule != await contract(
        reader, ns, candidate_source
    ):
        raise ValueError("mismatched review rules")
    for name, item in sources.items():
        sample = await fixture(reader, ns, item, baseline_rule)
        attempts = await read_attempt_costs(reader, ns, item.id)
        journal, partial = await events(reader, ns, item.id)
        if len(attempts) > LIMITS.max_attempts or partial:
            raise ValueError("recording exceeds limits")
        cost = cost_tree(name, now, attempts).cost
        records[name] = RecordedRun(item, sample, cost, len(attempts), len(journal))
        if cost.known_usd_estimate is not None:
            known.append(Decimal(cost.known_usd_estimate))
        if cost.usd_estimate is not None:
            prices.append(Decimal(cost.usd_estimate))
    for pair in cases:
        baseline = records[pair.example.run_id]
        sample = baseline.sample
        verify_example(baseline.source, sample, pair.example)
        if not all(
            sample
            == records[row.baseline_run_id].sample
            == records[row.candidate_run_id].sample
            for row in recordings(pair)
        ):
            raise ValueError("mismatched inputs")
    first = records[cases[0].example.run_id].sample
    total = sum(prices, Decimal(0)) if len(prices) == len(records) else None
    plan = Benchmark(
        mode="recorded",
        limits=LIMITS,
        estimated_usd=money_text(total),
        cases=tuple(pair.example for pair in cases),
        repeats=repeats,
        isolation=ISOLATION,
        checker_sha256=first.checker_sha256,
        plain=PlainCode(variant_id="code", code_sha256=first.plain_sha256),
        current=_variant("graph", selected),
        without_step=None,
        candidates=(_variant("candidate", sources[cases[0].candidate_run_id]),),
    )
    preview = BenchmarkReport(
        plan_digest=_plan_digest(plan, cases, soft_usd),
        checker=first.checker,
        trials=plan.workload.trials,
        repeats=repeats,
        without_model=plan.workload.without_model,
        usd_estimate=plan.estimated_usd,
        known_usd=money_text(sum(known, Decimal(0))) if known else None,
        budget="unknown"
        if total is None
        else "unset"
        if soft_usd is None
        else "over"
        if total > Decimal(soft_usd)
        else "within",
        state="preview",
        reason="recorded_outputs_only",
    )
    return Prepared(plan, records, preview, cases)


def _known(prepared: Prepared, variant: str, completed: int) -> str | None:
    if variant == "code":
        return "0"
    subtotal: list[Decimal] = []
    rows = (row for pair in prepared.pairs for row in recordings(pair))
    for index, recording in enumerate(rows):
        if index >= completed:
            break
        name = (
            recording.baseline_run_id
            if variant == "graph"
            else recording.candidate_run_id
        )
        amount = prepared.inputs[name].cost.known_usd_estimate
        if amount is not None:
            subtotal.append(Decimal(amount))
    return money_text(sum(subtotal, Decimal(0))) if subtotal else None


def trials(
    prepared: Prepared,
    pair: Pair,
    repeat: int,
    answers: tuple[Checked, Checked, Checked],
) -> tuple[Trial, ...]:
    plan = prepared.plan
    rows: list[Trial] = []
    recording = recordings(pair)[repeat - 1]
    for inputs, answer, name in zip(
        (
            slot
            for slot in plan.inputs()
            if slot.case_id == pair.example.case_id and slot.repeat == repeat
        ),
        answers,
        (None, recording.baseline_run_id, recording.candidate_run_id),
        strict=True,
    ):
        item = prepared.inputs[name] if name else None
        rows.append(
            Trial(
                trial_id="slot." + str(plan.inputs().index(inputs)),
                benchmark_sha256=plan.fingerprint,
                inputs=inputs,
                checker_sha256=plan.checker_sha256,
                observed=answer.observed,
                hard_check=answer.check if answer.check in ("pass", "fail") else None,
                defect="masked"
                if answer.reason in ("fixed_delay", "short_timeout")
                else "preserved"
                if answer.observed
                else None,
                effort=Effort(
                    human_minutes=Decimal(recording.human_minutes[len(rows)])
                    if recording.human_minutes
                    else None,
                    execution_usd=item.cost.usd_estimate if item else "0",
                    verification_usd="0",
                    judge_usd="0",
                    improvement_usd="0",
                    experiment_usd="0",
                ),
                attempts=max(1, item.attempts) if item else 1,
                events=item.events if item else 0,
                elapsed_seconds=0,
                model_calls=0,
                judge_calls=0,
            )
        )
    return tuple(rows)


def report(prepared: Prepared, rows: tuple[Trial, ...]) -> BenchmarkReport:
    result = compare(prepared.plan, rows)
    variants: tuple[Literal["code", "graph", "candidate"], ...] = (
        "code",
        "graph",
        "candidate",
    )
    scores = tuple(
        Score(
            variant=variant,
            version=arm.variant.version_id
            if isinstance(arm.variant, GraphVariant)
            else "plain.v1",
            passed=len(arm.passed),
            first_passes=int(arm.pass_at_1 * len(prepared.plan.cases)),
            stable_passes=int(arm.pass_power_k * len(prepared.plan.cases)),
            human_minutes=str(arm.costs.human_minutes.total)
            if arm.costs.human_minutes.total is not None
            else None,
            known_usd=_known(prepared, variant, len(rows) // 3),
            usd_estimate=money_text(arm.costs.usd.total),
        )
        for variant, arm in zip(variants, result.results, strict=True)
    )
    changes = result.changes("candidate")
    cases: list[CaseScore] = []
    for example in prepared.plan.cases:
        for repeat in range(1, prepared.plan.repeats + 1):
            slot = Slot(example.case_id, repeat)
            checks: list[Check] = []
            for arm in result.results:
                checks.append(
                    "incomplete"
                    if slot in arm.missing
                    else "pass"
                    if slot in arm.passed
                    else "fail"
                )
            cases.append(
                CaseScore(
                    case_id=example.case_id,
                    repeat=repeat,
                    code=checks[0],
                    graph=checks[1],
                    candidate=checks[2],
                    change="unpaired"
                    if slot in changes.incomplete
                    else "fixed"
                    if slot in changes.fixed
                    else "regressed"
                    if slot in changes.regressed
                    else "still_passing"
                    if checks[1] == "pass"
                    else "still_failing",
                )
            )
    return BenchmarkReport.model_validate(
        {
            **prepared.preview.model_dump(),
            "state": "running" if result.next_batch else "finished",
            "scores": scores,
            "cases": tuple(cases),
            "recommendation": result.recommendation.review_variant_id,
            "reason": "regression"
            if changes.regressed
            else result.recommendation.reason,
        }
    )
