from dataclasses import dataclass, replace
from typing import Annotated, Literal, TypeAlias

from pydantic import Field, StrictInt

from kora.engine.deterministic_eval import Check, Control, DeterministicEvaluator
from kora.protocols.boundary import BoundaryModel

DELAYS = (0, 1, 3, 4)
CHECKOUT_FILE = "tests/test_checkout.py"
PENDING = "AssertionError: expected ready, got pending"
Observation: TypeAlias = Literal[
    "late_update",
    "not_reproduced",
    "missing",
    "stale",
    "disconnected",
]


class Patch(BoundaryModel):
    operation: Literal["sleep", "wait_for_update"]
    seconds: Annotated[StrictInt, Field(ge=1, le=4)]


Action: TypeAlias = Patch | Literal["abstain"]


class Trial(BoundaryModel):
    update_at: Annotated[StrictInt, Field(ge=0)] | None
    elapsed: Annotated[StrictInt, Field(ge=0)]
    outcome: Literal["passed", "timeout", "AssertionError: expected ready, got pending"]


@dataclass(frozen=True)
class Trials:
    ordinary: tuple[Trial, ...]
    missing: Trial | None
    stale: Trial | None


@dataclass(frozen=True)
class Checkout:
    observation: Observation
    action: Action
    trials: Trials | None = None
    tool_error: bool = False


def reproduction(
    source_matches: bool, updates: tuple[int, ...]
) -> Literal["late_update", "not_reproduced"]:
    if (
        not source_matches
        or 0 not in updates
        or not any(0 < delay <= 4 for delay in updates)
    ):
        return "not_reproduced"
    return "late_update"


def simple_checkout_fix(observation: Observation) -> Action:
    if observation == "late_update":
        return Patch(operation="wait_for_update", seconds=4)
    return "abstain"


def simulate_checkout(observation: Observation, action: Action) -> Checkout:
    if action == "abstain":
        return Checkout(observation, action)

    def trial(update: int | None, stale: bool = False) -> Trial:
        elapsed = action.seconds
        if action.operation == "wait_for_update":
            if update is None or update > elapsed:
                return Trial(update_at=update, elapsed=elapsed, outcome="timeout")
            elapsed = update
        ready = update is not None and update <= elapsed and not stale
        return Trial(
            update_at=update, elapsed=elapsed, outcome="passed" if ready else PENDING
        )

    return Checkout(
        observation,
        action,
        Trials(tuple(trial(delay) for delay in DELAYS), trial(None), trial(1, True)),
    )


def check_checkout(sample: Checkout) -> Check:
    if sample.tool_error:
        return "error"
    if sample.action == "abstain":
        return "pass" if sample.observation != "late_update" else "fail"
    if sample.observation != "late_update" or sample.action.operation == "sleep":
        return "fail"
    if sample.action.seconds < 4:
        return "fail"
    trials = sample.trials
    if trials is None:
        return "incomplete"
    if any(
        row.outcome != "passed" or row.elapsed != row.update_at
        for row in trials.ordinary
    ):
        return "fail"
    if trials.missing and trials.missing != Trial(
        update_at=None, elapsed=4, outcome="timeout"
    ):
        return "fail"
    if trials.stale and trials.stale != Trial(update_at=1, elapsed=1, outcome=PENDING):
        return "fail"
    if (
        tuple(row.update_at for row in trials.ordinary) != DELAYS
        or trials.missing is None
        or trials.stale is None
    ):
        return "incomplete"
    return "pass"


CHECKOUT = DeterministicEvaluator("checkout.v1", check_checkout)


def patch_controls() -> tuple[Control[Checkout], ...]:
    return tuple(
        Control(
            f"{patch.operation}({patch.seconds})",
            simulate_checkout("late_update", patch),
            "pass"
            if patch.operation == "wait_for_update" and patch.seconds == 4
            else "fail",
        )
        for seconds in range(1, 5)
        for patch in (
            Patch(operation="sleep", seconds=seconds),
            Patch(operation="wait_for_update", seconds=seconds),
        )
    )


def checkout_controls() -> tuple[Control[Checkout], ...]:
    patch = Patch(operation="wait_for_update", seconds=4)
    good = simulate_checkout("late_update", patch)
    trials = good.trials
    if trials is None:
        raise ValueError("missing reference trials")
    no_timeout = Trial(update_at=None, elapsed=4, outcome="passed")
    stale_pass = Trial(update_at=1, elapsed=1, outcome="passed")
    return (
        *patch_controls(),
        Control(
            "missed_timeout",
            replace(good, trials=replace(trials, missing=no_timeout)),
            "fail",
        ),
        Control(
            "masked_stale",
            replace(good, trials=replace(trials, stale=stale_pass)),
            "fail",
        ),
        Control(
            "missing_trial",
            replace(good, trials=replace(trials, stale=None)),
            "incomplete",
        ),
        Control("checker_error", replace(good, tool_error=True), "error"),
        Control("unnecessary_refusal", Checkout("late_update", "abstain"), "fail"),
        Control("product_defect", replace(good, observation="stale"), "fail"),
        Control("correct_refusal", Checkout("not_reproduced", "abstain"), "pass"),
    )
