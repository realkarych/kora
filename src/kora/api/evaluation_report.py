import json
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from hashlib import sha256

from pydantic import MISSING
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.api.evaluation_plan import Conflict
from kora.api.run_cost_route import cost_tree
from kora.api.run_inputs_route import INPUT_LIMITS
from kora.api.run_result_route import RunResultUnavailable
from kora.db import evaluations as storage
from kora.db.cost_reads import CostReadRefused
from kora.db.retention import RetentionSnapshot, classify_retention_snapshot
from kora.db.run_cost import RunCostLimit, SavedAttemptCost, read_attempt_costs
from kora.db.run_input_reads import RunInputBinding, read_params_preview
from kora.engine.agent_records import AgentArtifact
from kora.engine.approval_cost_totals import ApprovalCostOverflow
from kora.engine.start_records import prepare_manual_start_request
from kora.ir.cost import RunCost
from kora.ir.json import JsonObject
from kora.ir.structured_output import same_descriptor
from kora.models.eval_compare import case_change
from kora.models.evaluations import (
    Classification,
    EvaluationPlan,
    Message,
    Observation,
    Outcome,
    QuotedClassification,
    Scores,
    Target,
    TopicCase,
    TopicPair,
    fingerprint,
)
from kora.models.run_result import RunResult

EvidenceReader = Callable[
    [AsyncConnection, str, str, JsonObject, str, bool],
    Awaitable[tuple[RunResult, AgentArtifact, AgentArtifact] | None],
]
CostLedger = list[SavedAttemptCost | None]


def total_cost(identity: str, now: datetime, ledger: CostLedger) -> RunCost:
    attempts = tuple(item for item in ledger if item is not None)
    cost = cost_tree("run_" + identity, now, attempts).cost
    missing = len(ledger) - len(attempts)
    if not missing:
        return cost
    known = cost.known_usd_estimate if cost.models else None
    return RunCost.model_validate(
        cost.model_dump()
        | {
            "completeness": "unavailable",
            "missing_report_attempts": cost.missing_report_attempts + missing,
            "observed_at": None,
            "usd_estimate": None,
            "known_usd_estimate": known,
            "pricing_status": "partially_priced" if known is not None else "unpriced",
        }
    )


def cell(plan: EvaluationPlan, slot: int) -> tuple[TopicCase, Target, bool]:
    pair = slot // 2
    baseline = slot % 2 == pair % 2
    return (
        plan.suite.cases[pair % len(plan.suite.cases)],
        plan.baseline if baseline else plan.trial,
        baseline,
    )


def key(plan: EvaluationPlan, slot: int) -> str:
    return f"evaluation {plan.id} {slot}"


async def observations(
    connection: AsyncConnection, plan: EvaluationPlan
) -> tuple[storage.Slot, ...]:
    rows = await storage.slots(connection, plan.id[3:])
    if len(rows) > plan.max_runs or any(
        row.slot != idx for idx, row in enumerate(rows)
    ):
        raise Conflict()
    return rows


async def input_matches(
    connection: AsyncConnection, plan: EvaluationPlan, slot: int, identity: str
) -> bool:
    case, target, _ = cell(plan, slot)
    expected = prepare_manual_start_request(
        plan.namespace_id,
        plan.graph_id,
        case.params.model_dump(),
        graph_version_id=target.version[3:],
    )
    actual = await read_params_preview(
        connection,
        RunInputBinding(plan.namespace_id, plan.graph_id, target.version[3:], identity),
        INPUT_LIMITS,
        8192,
    )
    return expected.parameter_bytes() == actual


async def observe(
    connection: AsyncConnection,
    read: EvidenceReader,
    plan: EvaluationPlan,
    row: storage.Slot,
    now: datetime,
    ledger: CostLedger,
) -> Observation:
    slot = row.slot
    case, target, _ = cell(plan, slot)
    return await inspect_run(
        connection,
        read,
        plan,
        row.run_id,
        case.params,
        target,
        key(plan, slot),
        now,
        ledger,
        case.expected,
    )


async def inspect_run(
    connection: AsyncConnection,
    read: EvidenceReader,
    plan: EvaluationPlan,
    identity: str,
    source: Message,
    target: Target,
    occurrence: str,
    now: datetime,
    ledger: CostLedger,
    expected_topic: Classification | None = None,
) -> Observation:
    namespace = plan.namespace_id
    run_id = "run_" + identity
    parent = await storage.parent(connection, namespace, identity)
    if parent is None:
        ledger.append(None)
        return Observation(run_id=run_id, outcome="missing")
    if (
        parent.graph_id != plan.graph_id
        or parent.graph_version_id != target.version[3:]
        or parent.idempotency_key != occurrence
        or parent.revision != plan.account_revision
        or parent.account_graph != plan.graph_id
    ):
        ledger.append(None)
        return Observation(run_id=run_id, outcome="changed")
    unavailable = Observation(run_id=run_id, outcome="unavailable")
    try:
        costs = await read_attempt_costs(connection, namespace, identity)
        events = await storage.event_count(connection, identity, plan.events_per_run)
        attempts = tuple("att_" + item.attempt_id for item in costs[:2])
        unavailable = Observation(
            outcome="unavailable", run_id=run_id, attempts=attempts, events=events
        )
        as_of = parent.finished_at or now
        for saved in costs:
            coverage = saved.attempt.coverage
            if coverage is not None and coverage.observed_at is not None:
                as_of = max(as_of, coverage.observed_at)
            for model in saved.models.values():
                as_of = max(as_of, model.usage.observed_at)
        if as_of > now or (parent.status == "succeeded" and not costs):
            raise CostReadRefused()
        cost = cost_tree(run_id, as_of, costs).cost

        def measured(outcome: Outcome) -> Observation:
            return Observation(
                outcome=outcome,
                run_id=run_id,
                attempts=attempts,
                events=events,
                cost=cost,
            )

        unavailable = measured("unavailable")
        ledger.extend(costs)
        if (
            len(costs) > plan.attempts_per_run
            or events > plan.events_per_run
            or any(item.number != 1 for item in costs)
        ):
            return measured("limit")
        checked = plan.rules.check == "support_topic.quote.v1"
        failed_check = (
            checked
            and parent.status == "failed"
            and len(costs) == 1
            and costs[0].attempt.status == "succeeded"
        )
        if not failed_check and parent.status in (
            "pending",
            "running",
            "cancelled",
            "failed",
        ):
            return measured(parent.status)
        if (
            (parent.status != "succeeded" and not failed_check)
            or len(costs) != 1
            or parent.finished_at is None
            or costs[0].attempt.status != "succeeded"
            or costs[0].attempt.unsettled
        ):
            return unavailable
        retention = classify_retention_snapshot(
            parent.retention_version, parent.retention
        )
        if not isinstance(retention, RetentionSnapshot) or any(
            period != "forever" and (now - parent.created_at).days >= int(period[:-1])
            for period in (retention.transcripts, retention.artifact_payloads)
        ):
            return measured("missing")
        params: JsonObject = {"message": source.message}
        expected = prepare_manual_start_request(
            namespace, plan.graph_id, params, graph_version_id=target.version[3:]
        )
        if expected.parameter_bytes() != await read_params_preview(
            connection,
            RunInputBinding(namespace, plan.graph_id, target.version[3:], identity),
            INPUT_LIMITS,
            8192,
        ):
            return measured("changed")
        saved = await read(
            connection, namespace, identity, params, target.prompt_digest, failed_check
        )
        if saved is None:
            return measured("missing")
        result, summary, session = saved
        if (
            result.run_id != run_id
            or result.attempt_id != attempts[0]
            or result.graph_version_id != target.version
            or result.node_path != "classify"
            or not summary.version_id
            or not session.version_id
            or not isinstance(model := summary.validation_result.get("model"), str)
        ):
            return measured("changed")
        facts = summary.facts
        if checked:
            quoted = QuotedClassification.model_validate(dict(result.output))
            if (
                expected_topic is None
                or facts is None
                or facts.message != source.message
                or facts.proof.prompt_digest != target.prompt_digest
                or facts.proof.execution_contract != target.contract_digest
                or not quoted.quote.strip()
                or facts.matched != (quoted.quote in source.message)
                or facts.matched == failed_check
            ):
                return measured("changed")
            answer = quoted
            passed = facts.matched and quoted.topic == expected_topic.topic
        else:
            answer = Classification.model_validate(dict(result.output))
            if answer.topic not in plan.topics:
                return measured("changed")
            passed = expected_topic is None or same_descriptor(
                dict(result.output), {"topic": expected_topic.topic}
            )
        binding = [
            fingerprint(result),
            summary.digest,
            session.digest,
            summary.validation_result.get("source_binding_digest"),
            expected.identity.request_digest,
            parent.finished_at.isoformat(),
        ]
        return Observation(
            run_id=run_id,
            attempts=attempts,
            output=answer,
            evidence=facts if facts is not None else MISSING,
            model=model,
            summary_id=summary.version_id,
            session_id=session.version_id,
            events=events,
            cost=cost,
            evidence_digest=sha256(json.dumps(binding).encode()).hexdigest(),
            outcome="pass" if passed else "fail",
        )
    except (
        RunResultUnavailable,
        CostReadRefused,
        RunCostLimit,
        ApprovalCostOverflow,
        ValueError,
    ):
        if unavailable.cost is None:
            ledger.append(None)
        return unavailable


def _check_evidence(
    row: storage.Slot,
    result: Observation,
    blockers: list[str],
    *,
    may_settle: bool,
) -> Observation:
    if row.evidence is None and may_settle:
        if result.outcome in ("pass", "fail", "cancelled", "failed"):
            blockers.append("settling")
        return result
    if row.evidence == fingerprint(result) or result.outcome in (
        "missing",
        "unavailable",
        "limit",
    ):
        return result
    return Observation(
        run_id=result.run_id,
        attempts=result.attempts,
        events=result.events,
        cost=result.cost,
        outcome="changed",
    )


def _outcome_blockers(
    result: Observation, case: TopicCase, *, baseline: bool
) -> list[str]:
    if result.outcome not in ("pass", "fail"):
        return [result.outcome]
    if baseline or result.outcome == "pass":
        return []
    blockers: list[str] = []
    if result.evidence is not MISSING and not result.evidence.matched:
        blockers.append("unmatched_quote")
    if result.output is None or result.output.topic != case.expected.topic:
        blockers.append("wrong_topic")
    return blockers


async def compare(
    connection: AsyncConnection,
    read: EvidenceReader,
    plan: EvaluationPlan,
    job: storage.PlanRecord,
    now: datetime,
    *,
    active: bool,
) -> tuple[list[TopicPair], Scores, list[str], str]:
    rows = await observations(connection, plan)
    totals: dict[bool, CostLedger] = {True: [], False: []}
    blockers: list[str] = []
    if job.state != "finished":
        blockers.append(job.state)
    if job.stop_reason:
        blockers.append(job.stop_reason)
    pairs: list[TopicPair] = []
    digests: list[str] = []
    active_tail = active and job.state in ("running", "stopping")
    for pair in range(plan.max_runs // 2):
        case = plan.suite.cases[pair % len(plan.suite.cases)]
        results: dict[bool, Observation] = {}
        for slot in (pair * 2, pair * 2 + 1):
            _, _, baseline = cell(plan, slot)
            if slot >= len(rows):
                result = Observation(outcome="unstarted")
            else:
                row = rows[slot]
                result = await observe(
                    connection, read, plan, row, now, totals[baseline]
                )
                result = _check_evidence(
                    row,
                    result,
                    blockers,
                    may_settle=active_tail and slot == len(rows) - 1,
                )
            blockers.extend(_outcome_blockers(result, case, baseline=baseline))
            results[baseline] = result
            digests.append(fingerprint(result))
        left, right = results[True], results[False]
        change = case_change(
            left.outcome if left.outcome in ("pass", "fail") else "missing",
            right.outcome if right.outcome in ("pass", "fail") else "missing",
        )
        pairs.append(
            TopicPair(
                case_id=case.id,
                repeat=1 + pair // len(plan.suite.cases),
                baseline=left,
                candidate=right,
                change=change,
            )
        )
    complete = [item for item in pairs if item.change != "incomplete"]
    scores = Scores(
        planned=len(pairs),
        complete=len(complete),
        baseline=sum(item.baseline.outcome == "pass" for item in pairs),
        candidate=sum(item.candidate.outcome == "pass" for item in pairs),
        baseline_paired=sum(item.baseline.outcome == "pass" for item in complete),
        candidate_paired=sum(item.candidate.outcome == "pass" for item in complete),
        regressions=sum(item.change == "regressed" for item in complete),
        fixed=sum(item.change == "fixed" for item in complete),
        baseline_cost=total_cost(plan.id[3:], now, totals[True]),
        candidate_cost=total_cost(plan.id[3:], now, totals[False]),
    )
    if plan.rules.require_price and any(
        cost.usd_estimate is None or cost.completeness != "complete"
        for cost in (scores.baseline_cost, scores.candidate_cost)
    ):
        blockers.append("price_incomplete")
    if (
        job.started_at is not None
        and job.finished_at is not None
        and job.finished_at > job.started_at + timedelta(seconds=plan.rules.seconds)
    ):
        blockers.append("timeout")
    report_digest = sha256(
        json.dumps(
            [
                job.digest,
                job.reviewer_id,
                job.operator_id,
                job.stop_reason,
                digests,
            ]
        ).encode()
    ).hexdigest()
    return pairs, scores, list(dict.fromkeys(blockers)), report_digest
