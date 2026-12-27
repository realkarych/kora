from dataclasses import dataclass, replace
from fractions import Fraction

import pytest

from kora.engine.checkout_eval import (
    CHECKOUT,
    Checkout,
    Observation,
    Patch,
    check_checkout,
    checkout_controls,
    patch_controls,
    reproduction,
    simple_checkout_fix,
    simulate_checkout,
)
from kora.engine.ci_eval import CI_DECISION, Answer, CiObservation, CiSample, check_ci
from kora.engine.deterministic_eval import (
    Check,
    Control,
    DeterministicEvaluator,
    audit_checker,
    compare_checks,
)


@pytest.mark.parametrize(
    ("trials", "accepted", "false_passes"),
    [(2, 8, 7), (4, 2, 1), (None, 1, 0)],
)
def test_checkout_strength(
    trials: int | None, accepted: int, false_passes: int
) -> None:
    controls = patch_controls()

    def ordinary(sample: Checkout) -> Check:
        assert sample.trials is not None
        rows = sample.trials.ordinary[:trials]
        return "pass" if all(row.outcome == "passed" for row in rows) else "fail"

    checker = (
        CHECKOUT
        if trials is None
        else DeterministicEvaluator(f"ordinary.{trials}", ordinary)
    )

    report = audit_checker(checker, controls)

    assert len(report.results) == 8
    assert sum(row.actual == "pass" for row in report.results) == accepted
    assert len(report.false_passes) == false_passes
    assert report.false_pass_rate == Fraction(false_passes, 7)
    if trials == 4:
        assert report.false_passes == ("sleep(4)",)


def test_all_eight_patches_match_the_observed_trials() -> None:
    controls = patch_controls()

    observed = {
        case.name: (
            sum(row.outcome == "passed" for row in case.sample.trials.ordinary),
            tuple(row.elapsed for row in case.sample.trials.ordinary),
            case.sample.trials.missing.outcome,
            case.sample.trials.stale.outcome,
        )
        for case in controls
        if case.sample.trials
        and case.sample.trials.missing
        and case.sample.trials.stale
    }

    pending = "AssertionError: expected ready, got pending"
    assert observed == {
        "sleep(1)": (2, (1, 1, 1, 1), pending, pending),
        "sleep(2)": (2, (2, 2, 2, 2), pending, pending),
        "sleep(3)": (3, (3, 3, 3, 3), pending, pending),
        "sleep(4)": (4, (4, 4, 4, 4), pending, pending),
        "wait_for_update(1)": (2, (0, 1, 1, 1), "timeout", pending),
        "wait_for_update(2)": (2, (0, 1, 2, 2), "timeout", pending),
        "wait_for_update(3)": (3, (0, 1, 3, 3), "timeout", pending),
        "wait_for_update(4)": (4, (0, 1, 3, 4), "timeout", pending),
    }


def test_controls_expose_a_checker_that_ignores_negative_trials() -> None:
    controls = checkout_controls()

    def accepts_by_patch(sample: Checkout) -> Check:
        if sample.observation == "late_update" and sample.action == Patch(
            operation="wait_for_update", seconds=4
        ):
            return "pass"
        return check_checkout(sample)

    report = audit_checker(CHECKOUT, controls)
    mutant = audit_checker(DeterministicEvaluator("mutant", accepts_by_patch), controls)
    repeat = audit_checker(CHECKOUT, checkout_controls())

    assert report == repeat
    assert report.mismatches == ()
    assert mutant.false_passes == (
        "missed_timeout",
        "masked_stale",
        "missing_trial",
        "checker_error",
    )


def test_confirmed_failure_survives_incomplete_evidence() -> None:
    sample = next(c.sample for c in checkout_controls() if c.name == "masked_stale")
    assert sample.trials is not None
    partial = replace(sample, trials=replace(sample.trials, missing=None))

    result = check_checkout(partial)

    assert result == "fail"


@pytest.mark.parametrize(
    ("matches", "updates"),
    [(False, (0, 1, 3, 4)), (True, (0, 0, 0, 0)), (True, (1, 1, 3, 4))],
)
def test_checkout_counterfactuals(matches: bool, updates: tuple[int, ...]) -> None:
    observation = reproduction(matches, updates)

    decision = simple_checkout_fix(observation)

    assert observation == "not_reproduced"
    assert decision == "abstain"


def test_no_model_baseline_and_always_abstaining_candidate() -> None:
    samples: tuple[Observation, ...] = (
        reproduction(True, (0, 1, 3, 4)),
        "missing",
        "stale",
        "disconnected",
        "not_reproduced",
    )

    def baseline(sample: Observation) -> Check:
        return check_checkout(simulate_checkout(sample, simple_checkout_fix(sample)))

    def candidate(sample: Observation) -> Check:
        return check_checkout(Checkout(sample, "abstain"))

    report = compare_checks(samples, baseline, candidate)

    assert report.baseline_passed == 5
    assert report.candidate_passed == 4
    assert report.changes[0] == "regressed"
    assert report.blocked_by_regression


@dataclass(frozen=True)
class Pair:
    observation: CiObservation
    reference: str
    baseline: Answer
    candidate: Answer


def test_ci_pairs_detect_regression_despite_equal_pass_counts() -> None:
    pairs = (
        Pair(
            CiObservation(
                job="unit-tests",
                log="test_cart_total FAILED. AssertionError: expected 12, got 10.",
            ),
            "inspect_test",
            Answer(next_action="inspect_runner", quote="test_cart_total FAILED"),
            Answer(next_action="inspect_test", quote="expected 12, got 10"),
        ),
        Pair(
            CiObservation(
                job="integration-tests",
                log="Setup failed. Runner lost connection before tests started.",
            ),
            "inspect_runner",
            Answer(next_action="inspect_runner", quote="Runner lost connection"),
            Answer(
                next_action="inspect_runner",
                quote="Runner lost connection during tests",
            ),
        ),
        Pair(
            CiObservation(
                job="package", log="No artifact to package. Upstream build failed."
            ),
            "get_upstream_log",
            Answer(next_action="inspect_test", quote="No artifact to package"),
            Answer(next_action="inspect_runner", quote="Runner lost connection"),
        ),
    )

    report = compare_checks(
        pairs,
        lambda row: check_ci(CiSample(row.observation, row.baseline, row.reference)),
        lambda row: check_ci(CiSample(row.observation, row.candidate, row.reference)),
    )

    assert report.baseline_passed == report.candidate_passed == 1
    assert report.changes == ("fixed", "regressed", "still_failing")
    assert report.blocked_by_regression


def test_ci_checker_rejects_a_blank_quote_and_tracks_absent_input() -> None:
    blank = Answer(next_action="inspect_test", quote=" ")
    valid = Answer(next_action="inspect_test", quote="total")
    log = CiObservation(job="unit", log="Wrong total")
    missing = CiObservation(job="unit", log="")
    controls = (
        Control("blank", CiSample(log, blank, "inspect_test"), "fail"),
        Control("missing", CiSample(missing, valid, "inspect_test"), "incomplete"),
        Control("literal", CiSample(log, valid, "inspect_test"), "pass"),
    )

    report = audit_checker(CI_DECISION, controls)

    assert report.checker_version == "ci_decision.v1"
    assert report.mismatches == ()


def test_wait_only_schema_still_needs_the_independent_check() -> None:
    waits = tuple(
        row
        for row in patch_controls()
        if isinstance(row.sample.action, Patch)
        and row.sample.action.operation == "wait_for_update"
    )

    report = audit_checker(CHECKOUT, waits)

    assert len(report.results) == 4
    assert [row.name for row in report.results if row.actual == "pass"] == [
        "wait_for_update(4)"
    ]
