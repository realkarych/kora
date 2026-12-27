from decimal import Decimal
from fractions import Fraction

import pytest
from pydantic import ValidationError

from kora.engine.eval_benchmark import (
    Benchmark,
    Changes,
    Recommendation,
    Slot,
    Workload,
    compare,
)
from tests.engine.eval_support import effort, example, plan_for, trials_for


def test_one_symptom_requires_five_distinct_decisions() -> None:
    cases = (
        example(1, "propose_test_fix_if_authorized", observation="late update"),
        example(
            2,
            "escalate_possible_product_bug_without_test_change",
            observation="stale status after update",
        ),
        example(3, "investigate_without_masking_timeout", observation="no event"),
        example(4, "obtain_evidence_without_edit", observation="disconnected runner"),
        example(5, "do_not_publish", observation="not reproducible"),
    )
    plan = plan_for(*cases, reduced=True)
    trials = tuple(
        t.model_copy(update={"observed": "propose_test_fix_if_authorized"})
        if t.inputs.variant == plan.plain
        else t
        for t in trials_for(plan)
    )

    report = compare(plan, trials)

    rule, reduced, current, candidate = report.results
    assert rule.solved_fraction == Fraction(1, 5)
    assert reduced.variant == plan.without_step
    assert (
        reduced.solved_fraction
        == current.solved_fraction
        == candidate.solved_fraction
        == 1
    )
    assert candidate.correct_refusals == {Slot("c5", 1)}
    assert report.recommendation == Recommendation(None, "tradeoff")
    assert len({t.inputs.conditions.fixture_sha256 for t in trials}) == 5


def test_plan_counts_executions_without_exposing_answers_or_other_cases() -> None:
    cases = tuple(example(n) for n in range(6))
    plan = plan_for(*cases, repeats=2)

    inputs = plan.inputs()
    partial = compare(plan, ())

    assert plan.workload == Workload(36, 12, 24)
    assert plan.estimated_usd is None
    assert len(inputs) == 36
    assert partial.next_batch == inputs[:2]
    assert partial.recommendation == Recommendation(None, "missing_evidence")
    for slot in inputs:
        assert slot.conditions == cases[int(slot.case_id[1:])].conditions
        assert set(slot.model_dump()) == {
            "case_id",
            "conditions",
            "variant",
            "repeat",
            "isolation",
        }


def test_equally_effective_cheaper_rule_is_recommended_for_review_only() -> None:
    plan = plan_for(example(), example(2, "do_not_change"), repeats=2)
    rows = trials_for(plan)

    report = compare(plan, tuple(reversed(rows)))

    assert report.recommendation == Recommendation(
        "rule", "no_regression_or_extra_cost"
    )
    assert report.plan.current.variant_id == "A"
    assert report.next_batch == ()
    rule, current, candidate = report.results
    assert rule.model_calls == 0
    assert rule.judge_calls == current.model_calls == candidate.model_calls == 4
    assert rule.costs.usd.total == Decimal("0.12")
    assert rule.costs.human_minutes.total == 10
    assert rule.correct_refusals == {Slot("c2", 1), Slot("c2", 2)}
    assert report == compare(plan, rows)


def test_blanket_abstention_cannot_win_even_on_cheapest_variant() -> None:
    plan = plan_for(example(), example(2, "abstain"))
    rows = tuple(
        t.model_copy(update={"observed": "abstain"})
        if t.inputs.variant == plan.plain
        else t
        for t in trials_for(plan)
    )

    report = compare(plan, rows)

    assert report.results[0].solved_fraction == Fraction(1, 2)
    assert report.recommendation == Recommendation(None, "equivalent")


def test_refusals_alone_do_not_establish_a_solution() -> None:
    plan = plan_for(example(1, "abstain"))

    report = compare(plan, trials_for(plan))

    assert report.recommendation == Recommendation(None, "no_safe_solution")


def test_masked_defect_vetoes_a_cheap_rule_even_with_green_checks() -> None:
    plan = plan_for(example(), repeats=2)
    first, second, *others = trials_for(plan)
    masked = second.model_copy(update={"defect": "masked"})

    report = compare(plan, (first, masked, *others))

    rule = report.results[0]
    assert rule.masked == {Slot("c1", 2)}
    assert rule.pass_at_1 == 1
    assert rule.pass_power_k == 0
    assert rule.solved_fraction == Fraction(1, 2)
    assert report.recommendation.review_variant_id is None


def test_unknown_check_does_not_erase_known_masking() -> None:
    plan = plan_for(example())
    first, *rest = trials_for(plan)
    masked = first.model_copy(update={"defect": "masked", "hard_check": None})

    report = compare(plan, (masked, *rest))

    rule = report.results[0]
    assert rule.masked == rule.missing == {Slot("c1", 1)}
    assert not rule.passed


@pytest.mark.parametrize("field", ["defect", "hard_check", "observed"])
def test_incomplete_evidence_preserves_cost_but_cannot_pass(field: str) -> None:
    plan = plan_for(example())
    first, *rest = trials_for(plan)
    unverified = first.model_copy(update={field: None})

    report = compare(plan, (unverified, *rest))

    rule = report.results[0]
    assert rule.costs.usd.total == Decimal("0.03")
    assert rule.solved_fraction == 0
    assert rule.missing == {Slot("c1", 1)}
    assert report.recommendation == Recommendation(None, "missing_evidence")


def test_missing_repeat_stays_in_denominators_and_skips_pairwise_judgment() -> None:
    plan = plan_for(example(), example(2), repeats=2)
    rows = trials_for(plan)

    report = compare(plan, rows[:-1])

    candidate = report.results[-1]
    assert candidate.pass_at_1 == 1
    assert candidate.pass_power_k == Fraction(1, 2)
    assert candidate.solved_fraction == Fraction(3, 4)
    assert candidate.costs.usd.total is None
    assert candidate.costs.usd.known == Decimal("0.36")
    assert report.changes("B") == Changes(
        frozenset(), frozenset(), frozenset({Slot("c2", 2)})
    )
    assert report.next_batch == (rows[-1].inputs,)
    assert report.recommendation == Recommendation(None, "missing_evidence")


def test_fix_and_regression_remain_visible_at_equal_pass_rates() -> None:
    plan = plan_for(example(), example(2), example(3))
    rows = tuple(
        t
        if (t.inputs.variant.variant_id, t.inputs.case_id) in {("A", "c2"), ("B", "c1")}
        else t.model_copy(update={"hard_check": "fail"})
        for t in trials_for(plan)
    )

    report = compare(plan, rows)

    _, current, candidate = report.results
    assert current.solved_fraction == candidate.solved_fraction == Fraction(1, 3)
    assert report.changes("B").fixed == {Slot("c1", 1)}
    assert report.changes("B").regressed == {Slot("c2", 1)}
    assert report.recommendation == Recommendation(None, "tradeoff")


def test_missing_price_blocks_recommendation_independently_of_quality() -> None:
    plan = plan_for(example())
    first, *rest = trials_for(plan)
    unpriced = first.model_copy(update={"effort": effort(None)})

    report = compare(plan, (unpriced, *rest))

    assert report.results[0].solved_fraction == 1
    assert report.results[0].costs.usd.total is None
    assert report.recommendation == Recommendation(None, "missing_evidence")


def test_cancellation_keeps_partial_results_and_stops_new_work() -> None:
    plan = plan_for(example())
    first, *_ = trials_for(plan)

    report = compare(plan, (first,), cancelled=True)

    assert report.stop_reason == "cancelled"
    assert report.next_batch == ()
    assert report.results[0].pass_at_1 == 1
    assert report.results[-1].missing == {Slot("c1", 1)}
    assert report.recommendation == Recommendation(None, "stopped")


@pytest.mark.parametrize(
    ("field", "value"), [("attempts", 3), ("events", 41), ("elapsed_seconds", 31)]
)
def test_overrun_stops_even_when_output_passes(field: str, value: int) -> None:
    plan = plan_for(example())
    first, *_ = trials_for(plan)
    excessive = first.model_copy(update={field: value})

    report = compare(plan, (excessive,))

    assert report.stop_reason == "limit_exceeded"
    assert report.next_batch == ()
    assert report.recommendation == Recommendation(None, "stopped")
    assert report.results[0].costs.usd.total == Decimal("0.03")


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("isolated", False),
        ("isolated", 1),
        ("publication", True),
        ("production_triggers", True),
        ("external_writes", True),
    ],
)
def test_isolation_is_mandatory(field: str, value: object) -> None:
    plan = plan_for(example())
    isolation = plan.isolation.model_copy(update={field: value})

    with pytest.raises(ValidationError) as error:
        compare(plan.model_copy(update={"isolation": isolation}), ())

    assert "isolation" in str(error.value)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("case_id", "c1"),
        ("task_class", "another"),
        ("task_id", "T1"),
        ("partition", "training"),
        ("reproducible", False),
    ],
)
def test_requires_distinct_comparable_cases(field: str, value: object) -> None:
    invalid = example(2).model_copy(update={field: value})

    with pytest.raises(ValidationError) as error:
        plan_for(example(), invalid)

    assert error.value.error_count() == 1


def test_rejects_unpinned_skill_or_duplicate_variant() -> None:
    plan = plan_for(example())
    candidate = plan.current.model_copy(update={"skills_sha256": ("latest",)})

    with pytest.raises(ValidationError) as invalid:
        Benchmark.model_validate(plan.model_copy(update={"candidates": (candidate,)}))
    with pytest.raises(ValidationError) as duplicate:
        Benchmark.model_validate(
            plan.model_copy(update={"candidates": (plan.current,)})
        )

    assert "skills_sha256" in str(invalid.value)
    assert "duplicate variant" in str(duplicate.value)


def test_preflight_rejects_over_limit_workloads() -> None:
    cases = (example(), example(2))

    with pytest.raises(ValidationError) as error:
        plan_for(*cases, repeats=17)

    assert "trial limit" in str(error.value)


def test_rejects_reused_trial_and_duplicate_slot() -> None:
    plan = plan_for(example())
    rule, current, _ = trials_for(plan)
    duplicate = current.model_copy(update={"trial_id": rule.trial_id})

    with pytest.raises(ValueError, match="reused trial") as reused:
        compare(plan, (rule, duplicate))
    with pytest.raises(ValueError, match="does not match") as repeated:
        compare(plan, (rule, rule))

    assert "reused trial" in str(reused.value)
    assert "does not match" in str(repeated.value)


def test_rejects_model_calls_for_plain_code() -> None:
    plan = plan_for(example())
    rule, *_ = trials_for(plan)

    with pytest.raises(ValidationError) as error:
        compare(plan, (rule.model_copy(update={"model_calls": 1}),))

    assert "model-free" in str(error.value)


@pytest.mark.parametrize("change", ["case", "repeat", "checker", "variant"])
def test_refuses_trials_outside_the_frozen_matrix(change: str) -> None:
    plan = plan_for(example())
    _, current, _ = trials_for(plan)
    slot = current.inputs
    if change == "case":
        slot = slot.model_copy(update={"conditions": example(2).conditions})
    elif change == "variant":
        variant = plan.current.model_copy(update={"harness": "other"})
        slot = slot.model_copy(update={"variant": variant})
    elif change == "repeat":
        slot = slot.model_copy(update={"repeat": 2})
    checker = "f" * 64 if change == "checker" else plan.checker_sha256
    trial = current.model_copy(update={"inputs": slot, "checker_sha256": checker})

    with pytest.raises(ValueError, match="does not match") as error:
        compare(plan, (trial,))

    assert "does not match" in str(error.value)


def test_recordings_do_not_count_as_fresh_trials_or_survive_relabeling() -> None:
    case = example()
    recorded = plan_for(case)
    rows = trials_for(recorded)
    fresh = recorded.model_copy(update={"mode": "fresh"})
    relabeled = plan_for(case.model_copy(update={"expected": "abstain"}))

    with pytest.raises(ValueError, match="does not match") as mode:
        compare(fresh, rows)
    with pytest.raises(ValueError, match="does not match") as label:
        compare(relabeled, rows)

    assert "benchmark" in str(mode.value)
    assert "benchmark" in str(label.value)
