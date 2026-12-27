from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from pydantic import ValidationError

from kora.engine.eval_benchmark import compare
from kora.engine.eval_causes import (
    CauseGroup,
    CauseKey,
    CauseObservation,
    CauseReview,
    FollowUp,
    PinnedRelease,
    after_release,
    recurring_causes,
)
from tests.engine.eval_support import effort, example, plan_for, trials_for


def observation(
    task: int,
    run: int,
    attempt: int,
    *,
    reason: str = "fixed_delay",
    task_class: str = "flaky_test",
) -> CauseObservation:
    return CauseObservation(
        origin="production",
        task_class=task_class,
        task_id=f"T{task}",
        run_id=f"r{run}",
        attempt_id=f"attempt{attempt}",
        version_id="v1",
        step="propose",
        reason=reason,
        outcome="failed",
        intervention_ids=(),
        evidence=(f"{attempt:064x}",),
        effort=effort(),
    )


def group_for(
    task_class: str = "flaky_test", reason: str = "fixed_delay"
) -> CauseGroup:
    rows = tuple(
        observation(n, n, n, task_class=task_class, reason=reason) for n in (1, 2)
    )
    return recurring_causes(rows)[0]


def test_distinct_tasks_runs_attempts_and_successful_manual_rework() -> None:
    retry = observation(1, 1, 2, reason=" Fixed   Delay ").model_copy(
        update={"intervention_ids": ("review-1",)}
    )
    reworked = observation(2, 3, 4).model_copy(
        update={
            "outcome": "succeeded_with_rework",
            "intervention_ids": ("review-2", "review-3"),
            "effort": effort(None),
        }
    )
    rows = (
        observation(1, 1, 1),
        retry,
        observation(1, 2, 3, reason="FIXED-delay"),
        reworked,
        retry,
    )

    groups = recurring_causes(rows)

    assert len(groups) == 1
    group = groups[0]
    assert group.key == CauseKey("flaky_test", "v1", "propose", "fixed_delay")
    assert (group.tasks, group.runs, group.attempts) == (2, 3, 4)
    assert group.reworked_runs == {"r3"}
    assert group.interventions == 3
    assert group.costs.human_minutes.total == 10
    assert group.costs.usd.known == Decimal("0.36")
    assert group.costs.usd.total is None
    assert group.evidence == {f"{n:064x}" for n in range(1, 5)}
    assert groups == recurring_causes(tuple(reversed(rows)))


def test_retries_do_not_meet_distinct_task_threshold() -> None:
    rows = tuple(observation(1, 1, attempt) for attempt in (1, 2, 3))

    automatic = recurring_causes(rows)
    manual = recurring_causes(rows, min_tasks=1)

    assert automatic == ()
    assert manual[0].tasks == 1
    assert manual[0].attempts == 3


@pytest.mark.parametrize("origin", ["evaluation", "judge", "improvement"])
def test_only_production_can_feed_automatic_discovery(origin: str) -> None:
    rows = (
        observation(1, 1, 1),
        observation(2, 2, 2).model_copy(update={"origin": origin}),
    )

    groups = recurring_causes(rows, min_tasks=1)

    assert groups[0].tasks == groups[0].runs == groups[0].attempts == 1
    assert groups[0].costs.usd.total == Decimal("0.12")


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("step", "verify"),
        ("version_id", "v2"),
        ("reason", "missing_timeout"),
        ("task_class", "ci_decision"),
    ],
)
def test_different_causes_stay_separate(field: str, value: str) -> None:
    rows = (
        observation(1, 1, 1),
        observation(2, 2, 2).model_copy(update={field: value}),
    )

    groups = recurring_causes(rows, min_tasks=1)

    assert len(groups) == 2
    assert all(group.tasks == 1 for group in groups)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("evidence", ()),
        ("reason", "  "),
        ("outcome", "succeeded_with_rework"),
        ("reason", "secret data"),
    ],
)
def test_observations_require_safe_evidence_and_consistent_rework(
    field: str, value: object
) -> None:
    row = observation(1, 1, 1).model_copy(update={field: value})

    with pytest.raises(ValidationError) as error:
        recurring_causes((row,))

    assert error.value.error_count() == 1


@pytest.mark.parametrize("field", ["run_id", "task_id", "step"])
def test_conflicting_attempt_binding_is_rejected(field: str) -> None:
    row = observation(1, 1, 1)
    duplicate = row.model_copy(update={field: "other"})

    with pytest.raises(ValueError, match="inconsistent") as error:
        recurring_causes((row, duplicate))

    assert "identity" in str(error.value)


def test_conflicting_redelivery_cannot_overwrite_evidence() -> None:
    row = observation(1, 1, 1)
    duplicate = row.model_copy(update={"evidence": ("f" * 64,)})

    with pytest.raises(ValueError, match="conflicting observations") as error:
        recurring_causes((row, duplicate))

    assert "attempt" in str(error.value)


def test_handoff_requires_human_confirmation() -> None:
    group = group_for()
    reviews = (
        CauseReview(group),
        CauseReview(group, "rejected", "alice"),
        CauseReview(group, "confirmed", None),
    )

    for review in reviews:
        with pytest.raises(ValueError, match="human must confirm") as error:
            review.for_graph_change(example(), (example(2),), "a" * 64)

        assert "before graph review" in str(error.value)


@pytest.mark.parametrize(
    ("task_class", "reason", "change"),
    [
        ("ci_decision", "weak_quote", "revise_quote_prompt"),
        ("flaky_test", "fixed_delay", "require_wait_for_update"),
    ],
)
def test_confirmed_target_requires_reproduced_failure_and_passing_controls(
    task_class: str, reason: str, change: str
) -> None:
    review = CauseReview(group_for(task_class, reason), "confirmed", "alice")
    target = example(
        1,
        "inspect_runner" if task_class == "ci_decision" else "change",
        task_class=task_class,
    )
    control = example(
        3,
        "inspect_test" if task_class == "ci_decision" else "do_not_change",
        task_class=task_class,
    )
    plan = plan_for(target, control, repeats=2)
    rows = tuple(
        t.model_copy(update={"hard_check": "fail"})
        if t.inputs.variant == plan.current and t.inputs.case_id == target.case_id
        else t
        for t in trials_for(plan)
    )
    regressed = rows[-1].model_copy(update={"hard_check": "fail"})

    proposal = review.for_graph_change(target, (control,), plan.checker_sha256)
    passed = compare(plan, rows)
    failed = compare(plan, (*rows[:-1], regressed))
    partial = compare(plan, rows[:-1])

    assert proposal.change == change
    assert proposal.confirmed_by == "alice"
    assert proposal.ready_for_review(passed, "B")
    assert not proposal.ready_for_review(passed, "rule")
    assert not proposal.ready_for_review(failed, "B")
    assert not proposal.ready_for_review(partial, "B")
    assert not proposal.ready_for_review(compare(plan, trials_for(plan)), "B")
    assert not proposal.ready_for_review(compare(plan, rows, cancelled=True), "B")


def test_cannot_substitute_checker_after_confirmation() -> None:
    review = CauseReview(group_for(), "confirmed", "alice")
    target, control = example(), example(3)
    plan = plan_for(target, control)
    proposal = review.for_graph_change(target, (control,), "a" * 64)
    rows = tuple(
        t.model_copy(update={"hard_check": "fail"})
        if t.inputs.variant == plan.current
        else t
        for t in trials_for(plan)
    )

    report = compare(plan, rows)

    assert not proposal.ready_for_review(report, "B")


def test_unsupported_cause_cannot_propose_arbitrary_graph_change() -> None:
    review = CauseReview(group_for(reason="missing_permission"), "confirmed", "alice")

    with pytest.raises(ValidationError) as error:
        review.for_graph_change(example(), (example(3),), "a" * 64)

    assert "no checked graph change" in str(error.value)


def test_unrelated_example_cannot_be_handed_off() -> None:
    review = CauseReview(group_for(), "confirmed", "alice")

    with pytest.raises(ValidationError) as error:
        review.for_graph_change(example(7), (example(3),), "a" * 64)

    assert "confirmed group" in str(error.value)


PIN = PinnedRelease(version_id="v2", pinned_at=datetime(2026, 1, 1, tzinfo=UTC))


def follow_up(task: str, recurred: bool | None) -> FollowUp:
    return FollowUp(
        task_id=task,
        task_class="flaky_test",
        version_id="v2",
        origin="production",
        step="propose",
        reason="Fixed Delay",
        recurred=recurred,
        observed_at=PIN.pinned_at + timedelta(days=1),
    )


def test_post_release_absence_requires_fresh_compatible_observations() -> None:
    group = group_for()
    fresh = follow_up("T3", False)
    unrelated = (
        follow_up("T1", False),
        fresh.model_copy(update={"version_id": "v1"}),
        fresh.model_copy(update={"observed_at": PIN.pinned_at - timedelta(days=1)}),
        fresh.model_copy(update={"origin": "evaluation"}),
        fresh.model_copy(update={"reason": "other"}),
        fresh.model_copy(update={"task_class": "other"}),
        fresh.model_copy(update={"step": "other"}),
    )

    empty = after_release(group, PIN, unrelated)
    observed = after_release(group, PIN, (*unrelated, fresh, fresh))
    incomplete = after_release(group, PIN, (fresh, follow_up("T4", None)))
    regression = after_release(group, PIN, (fresh, follow_up("T4", True)))

    assert empty.status == "no_observations"
    assert observed.status == "not_seen"
    assert observed.checked == {"T3"}
    assert (observed.previous_version_id, observed.pinned_version_id) == ("v1", "v2")
    assert incomplete.status == "incomplete"
    assert incomplete.unknown == {"T4"}
    assert regression.status == "recurred"
    assert regression.recurred == {"T4"}


def test_post_release_requires_a_new_version() -> None:
    release = PIN.model_copy(update={"version_id": "v1"})

    with pytest.raises(ValueError, match="new pinned version") as error:
        after_release(group_for(), release, ())

    assert "expected" in str(error.value)


def test_incomplete_follow_up_survives_negative_results_until_recurrence() -> None:
    group = group_for()
    mixed = (follow_up("T3", False), follow_up("T3", None))
    confirmed = follow_up("T3", True)

    partial = after_release(group, PIN, mixed)
    reversed_partial = after_release(group, PIN, tuple(reversed(mixed)))
    recurrence = after_release(group, PIN, (confirmed, *mixed))

    assert partial == reversed_partial
    assert partial.status == "incomplete"
    assert partial.unknown == {"T3"}
    assert not partial.checked
    assert recurrence.status == "recurred"
    assert recurrence.checked == recurrence.recurred == {"T3"}
    assert not recurrence.unknown


def test_follow_up_revalidates_reason_before_matching() -> None:
    group = group_for()
    row = follow_up("T3", True).model_copy(update={"reason": " Fixed--DELAY "})

    result = after_release(group, PIN, (row,))

    assert result.recurred == {"T3"}


@pytest.mark.parametrize("field", ["pinned_at", "observed_at"])
def test_rejects_naive_times_before_comparing_release_and_follow_up(field: str) -> None:
    group = group_for()
    release = PIN
    row = follow_up("T3", False)
    naive = PIN.pinned_at.replace(tzinfo=None)
    if field == "pinned_at":
        release = PIN.model_copy(update={field: naive})
    else:
        row = row.model_copy(update={field: naive})

    with pytest.raises(ValidationError) as error:
        after_release(group, release, (row,))

    assert field in str(error.value)


@pytest.mark.parametrize(
    "code",
    [
        "token_expired",
        "token_budget_exceeded",
        "secret_missing",
        "api_key_missing",
        "token_refresh",
    ],
)
def test_credential_related_step_and_reason_codes_are_valid(code: str) -> None:
    row = observation(1, 1, 1).model_copy(update={"step": code, "reason": code})

    (group,) = recurring_causes((row,), min_tasks=1)

    assert group.key.step == group.key.reason == code


@pytest.mark.parametrize("field", ["reason", "step"])
@pytest.mark.parametrize(
    "prefix",
    [
        "ghp_",
        "github_pat_",
        "sk-",
        "xoxb-",
        "xoxp-",
        "AKIA",
        "ASIA",
        "eyJ",
        "glpat-",
        "bearer_",
        "token=",
        "api_key=",
        "password=",
    ],
)
def test_rejects_credential_values_even_when_normalizing_causes(
    field: str, prefix: str
) -> None:
    row = observation(1, 1, 1).model_copy(update={field: prefix + "private-input"})

    with pytest.raises(ValidationError) as error:
        recurring_causes((row,), min_tasks=1)

    assert field in str(error.value)
    assert "private" not in str(error.value)


def test_one_run_can_recover_after_a_failed_attempt() -> None:
    failed = observation(1, 1, 1)
    recovered = observation(1, 1, 2).model_copy(
        update={"outcome": "succeeded_with_rework", "intervention_ids": ("i1",)}
    )

    (group,) = recurring_causes((failed, recovered), min_tasks=1)

    assert (group.tasks, group.runs, group.attempts) == (1, 1, 2)
    assert group.reworked_runs == {"r1"}
    assert group.interventions == 1
    assert group.costs.usd.total == Decimal("0.24")


def test_same_attempt_cannot_claim_different_outcomes_for_different_reasons() -> None:
    failed = observation(1, 1, 1)
    conflict = failed.model_copy(update={"reason": "other", "outcome": "succeeded"})

    with pytest.raises(ValueError, match="inconsistent attempt identity") as error:
        recurring_causes((failed, conflict), min_tasks=1)

    assert "attempt" in str(error.value)
