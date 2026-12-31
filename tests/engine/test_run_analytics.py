from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from kora.engine.pilot_effort import PilotTask, pilot_effort
from kora.engine.run_analytics import (
    History,
    HumanAction,
    Origin,
    RunJournal,
    Spend,
    TransitionTotals,
    Wait,
    analyze_history,
    timing,
)
from kora.ir.cost import Completeness, ModelCost, RunCost
from kora.ir.node import ErrorClass
from kora.models.run_cost import AttemptCost, NodeCost, RunCostTree, TokenTotals
from kora.models.run_events import AdmissionWaitReason, RunEvent, SystemEventActor

BASE = datetime(2026, 12, 27, tzinfo=UTC)
RUN = "run_" + "0" * 25
PATHS = ("draft", "check", "review", "publish", "loop@2.route", "loop@2.fix")


def minute(n: int) -> datetime:
    return BASE + timedelta(minutes=n)


def node_id(path: str) -> str:
    return f"node_{PATHS.index(path):026d}"


def event(
    index: int,
    at: int,
    kind: str,
    path: str | None = None,
    attempt: int | None = None,
    *,
    run: int = 1,
    reason: ErrorClass | AdmissionWaitReason | None = None,
    targets: tuple[str, ...] | None = None,
) -> RunEvent:
    return RunEvent(
        id=f"event_{index:026d}",
        run_id=f"{RUN}{run}",
        at=minute(at),
        kind=kind,
        actor=SystemEventActor(kind="system", component="scheduler"),
        node_path=path,
        node_instance_id=node_id(path) if path else None,
        attempt_id=f"att_{attempt:026d}" if attempt else None,
        reason=reason,
        selected_targets=targets,
    )


def history(*journals: RunJournal) -> History:
    return analyze_history(
        "v1", journals, allowed_run_ids=frozenset(j.run_id for j in journals)
    )


def completed(run: int = 1, *, origin: Origin = "production") -> RunJournal:
    return RunJournal(
        f"{RUN}{run}",
        "v1",
        origin,
        (
            event(1, 0, "run.created", run=run),
            event(2, 0, "run.started", run=run),
            event(3, 0, "node.queued", "draft", run, run=run),
            event(4, 1, "attempt.claimed", "draft", run, run=run),
            event(5, 10, "attempt.succeeded", "draft", run, run=run),
            event(6, 10, "node.succeeded", "draft", run, run=run),
            event(7, 10, "run.succeeded", run=run),
        ),
    )


def retried() -> RunJournal:
    return RunJournal(
        RUN + "1",
        "v1",
        "production",
        (
            event(1, 0, "run.created"),
            event(2, 0, "run.started"),
            event(3, 0, "node.queued", "draft", 1),
            event(4, 1, "attempt.claimed", "draft", 1),
            event(
                5, 2, "attempt.failed", "draft", 1, reason=ErrorClass.ARTIFACT_INVALID
            ),
            event(6, 2, "node.queued", "draft", 4),
            event(7, 4, "attempt.claimed", "draft", 4),
            event(8, 7, "attempt.succeeded", "draft", 4),
            event(9, 7, "node.succeeded", "draft", 4),
            event(10, 7, "run.succeeded"),
        ),
        task_id="T1",
    )


def test_count_tasks_once_across_retries_and_reruns() -> None:
    first = retried()
    second = replace(completed(2), task_id="T1")
    third = replace(completed(3), task_id="T2")

    result = history(first, second, third, first)
    step = result.steps["draft"]

    assert (result.tasks, len(result.runs), result.attempts) == (2, 3, 4)
    assert step.outcomes == {"succeeded": 3}
    assert step.attempt_outcomes == {"failed": 1, "succeeded": 3}
    assert step.retries == 1
    assert step.work == timedelta(minutes=22)
    assert step.waiting["worker"] == timedelta(minutes=5)
    assert step.run_ids == (first.run_id, second.run_id, third.run_id)
    assert (
        result.runs[first.run_id].steps["draft"].attempts[0].reason
        == ErrorClass.ARTIFACT_INVALID
    )


def test_parallel_work_uses_wall_time_and_preserves_unknown_human_effort() -> None:
    events = (
        event(1, 0, "run.created"),
        event(2, 0, "run.started"),
        event(3, 0, "node.queued", "draft", 1),
        event(4, 0, "node.queued", "check", 2),
        event(5, 5, "attempt.claimed", "draft", 1),
        event(6, 5, "attempt.claimed", "check", 2),
        event(7, 12, "attempt.succeeded", "draft", 1),
        event(8, 12, "node.succeeded", "draft", 1),
        event(9, 15, "attempt.succeeded", "check", 2),
        event(10, 15, "node.succeeded", "check", 2),
        event(11, 15, "node.waiting", "review"),
        event(12, 15, "approval.requested", "review"),
        event(13, 20, "approval.responded", "review"),
        event(14, 20, "node.succeeded", "review"),
        event(15, 20, "node.queued", "publish", 3),
        event(16, 20, "attempt.claimed", "publish", 3),
        event(17, 21, "attempt.succeeded", "publish", 3),
        event(18, 21, "node.succeeded", "publish", 3),
        event(19, 21, "run.succeeded"),
    )
    edges = (("draft", "review"), ("check", "review"), ("review", "publish"))
    journal = RunJournal(RUN + "1", "v1", "production", events[::-1], transitions=edges)

    result = history(journal)
    run = result.runs[journal.run_id]
    parallel = timing((run.steps["draft"], run.steps["check"]))
    total = timing(run.steps.values())

    assert not run.partial
    assert run.elapsed == timedelta(minutes=21)
    assert parallel.work == timedelta(minutes=17)
    assert parallel.active_elapsed == timedelta(minutes=10)
    assert total.active_elapsed == timedelta(minutes=11)
    assert total.waiting["review"] == total.waiting["worker"] == timedelta(minutes=5)
    assert total.waiting_without_work == timedelta(minutes=10)
    assert run.human_minutes is None
    assert result.steps["review"].approval_responses == 1
    assert result.transitions == {
        edge: TransitionTotals((journal.run_id,), None) for edge in edges
    }


def test_explicit_waits_pause_only_their_step_and_rework_preserves_success() -> None:
    journal = replace(
        completed(),
        waits=(
            Wait("draft", "next_action", minute(6), minute(8)),
            Wait("draft", "ci", minute(2), minute(5)),
        ),
        actions=(
            HumanAction("draft", "intervention", 2),
            HumanAction("draft", "rework", 20),
        ),
    )

    result = history(journal)
    run = result.runs[journal.run_id]
    step = result.steps["draft"]

    assert run.outcome == "succeeded"
    assert run.success_with_rework
    assert run.human_minutes == 22
    assert step.interventions == step.reworks == 1
    assert step.work == timedelta(minutes=4)
    assert step.waiting["ci"] == timedelta(minutes=3)
    assert step.waiting["next_action"] == timedelta(minutes=2)
    assert step.waiting["worker"] == timedelta(minutes=1)


@pytest.mark.parametrize(
    ("reviews", "expected"),
    [
        ((), None),
        ((HumanAction("draft", "review", 4),), None),
        ((HumanAction("review", "review", 0),), 20),
        ((HumanAction("review", "review", 4),), 24),
    ],
)
def test_rework_cannot_fill_missing_approval_effort(
    reviews: tuple[HumanAction, ...], expected: int | None
) -> None:
    base = completed()
    journal = replace(
        base,
        events=(
            *base.events[:-1],
            event(7, 10, "approval.requested", "review"),
            event(8, 15, "approval.responded", "review"),
            event(9, 15, "node.succeeded", "review"),
            event(10, 15, "run.succeeded"),
        ),
        actions=(HumanAction("draft", "rework", 20), *reviews),
    )

    run = history(journal).runs[journal.run_id]

    assert run.success_with_rework
    assert run.human_minutes == expected


def test_only_production_is_eligible_for_automatic_feedback() -> None:
    production = completed()
    evaluation = completed(2, origin="evaluation")
    judge = completed(3, origin="judge")
    improvement = completed(4, origin="improvement")

    result = history(production, evaluation, judge, improvement)

    assert len(result.runs) == 4
    assert result.automatic_feedback_run_ids == (production.run_id,)


def test_branch_selection_is_local_and_hidden_runs_never_contribute() -> None:
    journal = RunJournal(
        RUN + "1",
        "v1",
        "production",
        (
            event(1, 0, "run.created"),
            event(2, 1, "branch.selected", "loop@2.route", targets=("fix",)),
            event(3, 1, "node.succeeded", "loop@2.route"),
            event(4, 1, "node.queued", "loop@2.fix", 1),
        ),
    )
    hidden = replace(
        completed(2), task_id="hidden", transitions=(("draft", "publish"),)
    )

    result = analyze_history(
        "v1", [hidden, journal], allowed_run_ids=frozenset({journal.run_id})
    )

    [selected] = result.transitions.values()
    assert selected.run_ids == (journal.run_id,)
    assert selected.selection_share == 1
    assert tuple(result.transitions) == (("loop@2.route", "loop@2.fix"),)
    assert tuple(result.runs) == (journal.run_id,)
    assert "draft" not in result.steps
    assert result.tasks == 0
    assert result.attempts == 1


def test_partial_pages_keep_known_intervals_without_fabricating_endpoints() -> None:
    known = completed()
    journal = replace(known, events=known.events[2:4] + known.events[3:4])

    result = history(journal)
    run = result.runs[journal.run_id]
    [attempt] = run.steps["draft"].attempts

    assert run.partial
    assert run.outcome is run.elapsed is None
    assert attempt.queue == (minute(0), minute(1))
    assert attempt.work is attempt.outcome is None
    assert result.spend == Spend("unavailable", None, None)
    assert result.steps["draft"].attempt_outcomes == {"unknown": 1}


def test_cancellation_keeps_physical_closure_separate_from_logical_end() -> None:
    journal = RunJournal(
        RUN + "1",
        "v1",
        "production",
        (
            event(1, 0, "run.created"),
            event(2, 0, "run.started"),
            event(3, 0, "node.queued", "draft", 1),
            event(4, 0, "node.queued", "check", 2),
            event(5, 1, "attempt.claimed", "draft", 1),
            event(6, 3, "run.cancellation_requested"),
            event(7, 3, "node.cancelled", "draft"),
            event(8, 3, "node.cancelled", "check"),
            event(9, 3, "run.cancelled"),
            event(10, 3, "attempt.cancelled", "check", 2),
            event(11, 6, "attempt.cancelled", "draft", 1),
        ),
    )

    result = history(journal)
    run = result.runs[journal.run_id]

    assert run.outcome == "cancelled"
    assert run.elapsed == timedelta(minutes=3)
    assert result.steps["draft"].work == timedelta(minutes=5)
    assert result.steps["check"].work == timedelta()
    assert result.steps["check"].waiting["worker"] == timedelta(minutes=3)
    assert result.steps["check"].attempt_outcomes == {"cancelled": 1}


def test_timeout_on_failed_run_preserves_outstanding_attempt() -> None:
    base = completed()
    journal = replace(
        base,
        events=base.events[:4]
        + (
            event(5, 10, "node.failed", "draft", reason=ErrorClass.TIMEOUT),
            event(6, 10, "run.failed", reason=ErrorClass.TIMEOUT),
        ),
    )

    result = history(journal)
    run = result.runs[journal.run_id]

    assert run.reason == ErrorClass.TIMEOUT
    assert run.steps["draft"].reason == ErrorClass.TIMEOUT
    assert run.partial
    assert run.steps["draft"].attempts[0].work is None


@pytest.mark.parametrize(
    ("bad", "reason"),
    [
        (
            event(4, 9, "attempt.claimed", "draft", 1),
            "conflicting journal event identity",
        ),
        (event(8, 20, "run.failed"), "conflicting journal transitions"),
        (event(8, 20, "attempt.failed", "check", 1), "inconsistent attempt owner"),
        (event(8, 20, "node.ready", "check", run=2), "invalid journal scope"),
    ],
)
def test_conflicting_journal_is_refused(bad: RunEvent, reason: str) -> None:
    base = completed()
    journal = replace(base, events=(*base.events, bad))

    with pytest.raises(ValueError, match=reason) as error:
        history(journal)

    assert RUN not in str(error.value)


def test_inverted_timestamps_do_not_reorder_events() -> None:
    base = completed()
    journal = replace(
        base,
        events=(
            *base.events[:3],
            event(4, 11, "attempt.claimed", "draft", 1),
            *base.events[4:],
        ),
    )

    with pytest.raises(ValueError, match="inverted journal interval") as error:
        history(journal)

    assert RUN not in str(error.value)


def ledger(
    run: int, amount: str | None, coverage: Completeness = "complete"
) -> RunCostTree:
    counts = TokenTotals(
        input_tokens=10,
        cached_input_tokens=0,
        cache_creation_tokens=0,
        output_tokens=2,
        reasoning_tokens=0,
        unknown_token_fields=(),
    )
    model = ModelCost(
        model="local",
        input_tokens=counts.input_tokens,
        cached_input_tokens=0,
        cache_creation_tokens=0,
        output_tokens=counts.output_tokens,
        reasoning_tokens=0,
        unknown_token_fields=(),
        completeness=coverage,
        pricing_status="estimated" if amount is not None else "not_billable",
        usd_estimate=amount,
        known_usd_estimate=amount,
        billing_classes=("api_key",) if amount is not None else ("subscription",),
        bases=("harness_list",),
    )
    cost = RunCost(
        version=1,
        as_of=minute(12),
        observed_at=minute(10),
        completeness=coverage,
        pricing_status=model.pricing_status,
        usd_estimate=amount,
        known_usd_estimate=amount,
        missing_report_attempts=0,
        attribution_gap_attempts=0,
        observation_gap_attempts=0,
        models=(model,),
    )
    attempt = AttemptCost(
        node_instance_id=node_id("draft"),
        node_path="draft",
        attempt_id=f"att_{run:026d}",
        number=1,
        status="succeeded",
        cancel_cause=None,
        unsettled=False,
        cost=cost,
    )
    node = NodeCost(node_path="draft", cost=cost, attempts=(attempt,))
    return RunCostTree(
        run_id=f"{RUN}{run}", cost=cost, token_totals=counts, nodes=(node,)
    )


def test_missing_price_is_distinct_from_coverage_and_counted_once() -> None:
    first = replace(completed(), ledger=ledger(1, "0.12"))
    second = replace(completed(2), ledger=ledger(2, None))
    third = replace(completed(3, origin="judge"), ledger=ledger(3, "0.03", "partial"))

    result = history(first, second, third)

    assert result.spend == Spend("partial", Decimal("0.15"), None)
    assert not result.spend.fully_priced
    assert result.steps["draft"].spend == result.spend
    assert result.spend_by_origin["production"] == Spend(
        "complete", Decimal("0.12"), None
    )
    assert result.spend_by_origin["judge"].known_usd == Decimal("0.03")
    assert result.runs[second.run_id].spend == Spend("complete", None, None)


def test_missing_retry_report_keeps_the_failed_attempt_subtotal() -> None:
    journal = replace(retried(), ledger=ledger(1, "0.12"))

    result = history(journal)
    first, second = result.runs[journal.run_id].steps["draft"].attempts

    assert result.spend == Spend("unavailable", Decimal("0.12"), None)
    assert first.outcome == "failed"
    assert first.spend.fully_priced
    assert second.spend == Spend("unavailable", None, None)


def test_cost_inventory_survives_missing_event_page_and_keeps_priced_zero() -> None:
    journal = replace(completed(), ledger=ledger(1, "0"), events=())

    result = history(journal)

    assert result.runs[journal.run_id].partial
    assert result.attempts == 1
    assert result.spend == Spend("complete", Decimal(0), Decimal(0))
    assert result.spend.fully_priced


@pytest.mark.parametrize("reason", list(AdmissionWaitReason))
def test_wait_start_reason_does_not_change_review_metrics(
    reason: AdmissionWaitReason,
) -> None:
    base = completed()
    unknown = replace(
        base, events=(*base.events[:2], event(3, 1, "node.waiting", "draft"))
    )
    recorded = replace(
        base,
        events=(*base.events[:2], event(3, 1, "node.waiting", "draft", reason=reason)),
    )

    result = history(recorded)

    assert result == history(unknown)
    assert result.runs[base.run_id].steps["draft"].reason is None


def test_open_approval_has_no_duration_or_human_effort() -> None:
    journal = RunJournal(
        RUN + "1",
        "v1",
        "production",
        (
            event(1, 0, "run.created"),
            event(2, 1, "node.waiting", "review"),
            event(3, 1, "approval.requested", "review"),
        ),
    )

    result = history(journal)
    run = result.runs[journal.run_id]

    assert run.partial
    assert run.steps["review"].pending_wait == "review"
    assert not run.steps["review"].waits
    assert run.human_minutes is None


def test_pilot_charges_every_assigned_task_and_overhead_once() -> None:
    tasks = {f"T{n}": PilotTask(n < 9, (30, 20, 5)) for n in range(12)}

    result = pilot_effort(tasks, overhead_minutes=60)

    assert (result.assigned, result.accepted) == (12, 9)
    assert result.human_minutes == 720
    assert result.minutes_per_accepted == 80


def test_zero_accepted_retains_all_human_effort_without_ratio() -> None:
    tasks = {"T1": PilotTask(False, (30, 15)), "T2": PilotTask(False, (0,))}

    result = pilot_effort(tasks, overhead_minutes=5)

    assert result.accepted == 0
    assert result.human_minutes == 50
    assert result.minutes_per_accepted is None


@pytest.mark.parametrize("unknown", [PilotTask(None, (10,)), PilotTask(False, (None,))])
def test_incomplete_pilot_never_reports_savings(unknown: PilotTask) -> None:
    tasks = {"T1": PilotTask(True, (5,)), "T2": unknown}

    result = pilot_effort(tasks, overhead_minutes=0)

    assert result.accepted == 1
    assert result.minutes_per_accepted is None


def test_partial_cancellation_does_not_implicitly_prove_a_queue_only_attempt() -> None:
    journal = RunJournal(
        RUN + "1",
        "v1",
        "production",
        (
            event(1, 0, "node.queued", "draft", 1),
            event(3, 4, "attempt.cancelled", "draft", 1),
            event(4, 4, "node.cancelled", "draft"),
        ),
        partial=True,
    )

    result = history(journal)
    [attempt] = result.runs[journal.run_id].steps["draft"].attempts

    assert attempt.queue is attempt.work is None
    assert result.steps["draft"].partial_runs == 1


def test_denied_run_cannot_contribute_cost_or_feedback() -> None:
    journal = replace(completed(), ledger=ledger(1, "1"))

    result = analyze_history("v1", [journal], allowed_run_ids=frozenset())

    assert result.spend == Spend("unavailable", None, None)
    assert not result.runs
    assert not result.steps
    assert not result.automatic_feedback_run_ids
    assert not result.spend_by_origin


def test_other_run_cost_is_refused_without_exposing_evidence() -> None:
    journal = replace(completed(), ledger=ledger(2, "42"))

    with pytest.raises(ValueError, match="incorrect ledger scope") as error:
        history(journal)

    assert RUN not in str(error.value)
    assert "42" not in str(error.value)


def test_branch_selection_share_excludes_unknown_decisions() -> None:
    journals = tuple(
        RunJournal(
            f"{RUN}{run}",
            "v1",
            "production",
            (event(1, 1, "branch.selected", "loop@2.route", run=run, targets=targets),),
        )
        for run, targets in enumerate((("fix",), ("$fail_attempt",), None), 1)
    )

    result = history(*journals)
    fix = result.transitions["loop@2.route", "loop@2.fix"]

    assert fix.run_ids == (journals[0].run_id,)
    assert fix.selection_share == 0.5
    assert result.runs[journals[1].run_id].selections["loop@2.route"] == (
        "$fail_attempt",
    )
    assert result.transitions["loop@2.route", "$fail_attempt"].selection_share == 0.5
    assert result.runs[journals[2].run_id].partial


def test_ambiguous_overlapping_waits_on_one_node_are_refused() -> None:
    journal = replace(
        completed(),
        waits=(
            Wait("draft", "ci", minute(1), minute(4)),
            Wait("draft", "next_action", minute(2), minute(5)),
        ),
    )

    with pytest.raises(ValueError, match="overlapping waits") as error:
        history(journal)

    assert RUN not in str(error.value)
