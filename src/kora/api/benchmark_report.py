from decimal import Decimal

from kora.api.live_benchmark import Observation, PreparedMatrix
from kora.engine.approval_cost_totals import money_text
from kora.engine.eval_benchmark import GraphVariant, Slot, compare, pareto_frontier
from kora.models.live_benchmark import MatrixReport, MatrixRow, MatrixScore, State


def matrix_report(
    prepared: PreparedMatrix, observations: list[Observation], state: State
) -> MatrixReport:
    result = compare(prepared.plan, tuple(o.trial for o in observations))
    frontier = (
        pareto_frontier(result.results) if state == "finished" else frozenset[str]()
    )
    scores: list[MatrixScore] = []
    rows: list[MatrixRow] = []
    for arm in result.results:
        name = arm.variant.variant_id
        changes = result.changes(name)
        subset = [o for o in observations if o.trial.inputs.variant.variant_id == name]
        known = [Decimal(o.known) for o in subset if o.known is not None]
        tokens = [o.tokens for o in subset if o.tokens is not None]
        times = [o.latency for o in subset if o.latency is not None]
        human = arm.costs.human_minutes.total
        scores.append(
            MatrixScore(
                variant_id=name,
                version_id=arm.variant.version_id
                if isinstance(arm.variant, GraphVariant)
                else None,
                profile=next(
                    c.profile for c in prepared.cells if c.preflight.variant_id == name
                ),
                passed=len(arm.passed),
                planned=arm.planned,
                incomplete=len(arm.missing),
                pass_rate=float(arm.solved_fraction),
                first_round_pass=float(arm.pass_at_1),
                all_round_stability=float(arm.pass_power_k),
                defect_masked=bool(arm.masked),
                pareto=name in frontier,
                usd_estimate=money_text(arm.costs.usd.total),
                known_usd=money_text(sum(known, Decimal(0))) if known else None,
                tokens=sum(tokens) if len(tokens) == arm.planned else None,
                latency_ms=sum(times) / arm.planned
                if len(times) == arm.planned
                else None,
                human_minutes=str(human) if human is not None else None,
            )
        )
        for case in prepared.plan.cases:
            for repeat in range(1, prepared.plan.repeats + 1):
                slot = Slot(case.case_id, repeat)
                rows.append(
                    MatrixRow(
                        case_id=case.case_id,
                        repeat=repeat,
                        variant_id=name,
                        outcome="incomplete"
                        if slot in arm.missing
                        else "pass"
                        if slot in arm.passed
                        else "fail",
                        change="unpaired"
                        if slot in changes.incomplete
                        else "fixed"
                        if slot in changes.fixed
                        else "regressed"
                        if slot in changes.regressed
                        else "still_passing"
                        if slot in arm.passed
                        else "still_failing",
                        defect_masked=slot in arm.masked,
                    )
                )
    return MatrixReport.model_validate(
        {
            **prepared.preview.model_dump(),
            "state": state,
            "scores": tuple(scores),
            "rows": tuple(rows),
            "completed": len(observations),
        }
    )
