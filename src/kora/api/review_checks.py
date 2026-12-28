from dataclasses import dataclass
from hashlib import sha256
from typing import Literal

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.api.run_inputs_route import INPUT_LIMITS
from kora.db.run_input_reads import RunInputBinding, read_params_preview
from kora.db.run_reviews import ReviewSource
from kora.engine.checkout_eval import (
    CHECKOUT,
    PENDING,
    Patch,
    simple_checkout_fix,
    simulate_checkout,
)
from kora.engine.ci_eval import CI_DECISION, Answer, CiObservation, CiSample
from kora.engine.run_input_values import decode_run_input_value
from kora.ir.json import JsonObject
from kora.ir.vcs_ref_json import canonical_bytes
from kora.models.run_result import RunResult
from kora.models.run_review import Check, Reason, ReviewInputError
from kora.protocols.eval_cases import Behavior

CHECKOUT_INPUT: JsonObject = {
    "job": "e2e-checkout",
    "log": f"FAILED tests/test_checkout.py::test_order_ready_banner - {PENDING}",
    "snippet": """def test_order_ready_banner(order: Order) -> None:
    banner = order.banner
    if banner != "ready":
        raise AssertionError(f"expected ready, got {banner}")
""",
}
CHECKOUT_BOUNDARY_INPUT: JsonObject = {
    **CHECKOUT_INPUT,
    "log": f"{CHECKOUT_INPUT['log']}\nUpdate arrived at the four-second boundary.",
}
CI_ACTIONS: tuple[Behavior, ...] = (
    "inspect_test",
    "inspect_runner",
    "get_upstream_log",
)
TaskClass = Literal["ci_decision", "flaky_test"]


@dataclass(frozen=True)
class Fixture:
    task: TaskClass
    digest: str
    ci: CiObservation | None

    @property
    def checker(self) -> str:
        return CI_DECISION.version if self.ci else CHECKOUT.version


async def fixture(reader: AsyncConnection, ns: str, item: ReviewSource) -> Fixture:
    graph = item.graph
    if graph.name not in ("ci_decision", "flaky_test"):
        raise ReviewInputError(
            ("graph",),
            "Review requires a ci_decision run or the recorded flaky_test "
            "example. Check can_review first.",
        )
    data = await read_params_preview(
        reader,
        RunInputBinding(ns, graph.graph_id, graph.version_id, item.id),
        INPUT_LIMITS,
        16384,
    )
    if data is None:
        raise ReviewInputError(
            ("graph", "params"), "Review requires available run inputs within 16 KiB."
        )
    params = decode_run_input_value(data, max_bytes=16384)
    digest = sha256(data).hexdigest()
    if graph.name == "ci_decision":
        try:
            observation = CiObservation.model_validate(params)
        except ValidationError:
            raise ReviewInputError(
                ("graph", "params"),
                "Review requires a ci_decision run with compatible CI inputs.",
            ) from None
        return Fixture("ci_decision", digest, observation)
    if params not in (CHECKOUT_INPUT, CHECKOUT_BOUNDARY_INPUT):
        raise ReviewInputError(
            ("graph", "params"), "Review requires the recorded flaky_test inputs."
        )
    return Fixture("flaky_test", digest, None)


@dataclass(frozen=True)
class Checked:
    check: Check
    reason: Reason | None
    observed: Behavior | None
    answer: Answer | None = None


def _plain_ci(source: CiObservation) -> Answer:
    for phrase, action in (
        ("Runner lost connection", "inspect_runner"),
        ("Upstream build failed", "get_upstream_log"),
        ("AssertionError", "inspect_test"),
    ):
        if phrase in source.log:
            return Answer(next_action=action, quote=phrase)
    return Answer(next_action="abstain", quote="")


def check(
    sample: Fixture,
    expected: Behavior,
    result: RunResult | None,
    *,
    plain: bool = False,
    failed: bool = False,
) -> Checked:
    if (sample.ci and expected not in CI_ACTIONS) or (
        not sample.ci and expected != "change"
    ):
        raise ReviewInputError(
            ("operation", "expected"),
            "Expected inspect_test, inspect_runner or get_upstream_log "
            "for ci_decision, or change for flaky_test.",
        )
    if not plain and result is None:
        return Checked(
            "fail" if failed else "incomplete",
            "run_failed" if failed else "missing_evidence",
            None,
        )
    try:
        if sample.ci:
            answer = (
                _plain_ci(sample.ci)
                if result is None
                else Answer.model_validate(result.output)
            )
            verdict = CI_DECISION.evaluate(CiSample(sample.ci, answer, expected))
            action: Behavior = "abstain"
            for item in CI_ACTIONS:
                if item == answer.next_action:
                    action = item
            reason: Reason | None = None
            if verdict != "pass":
                reason = (
                    "wrong_action"
                    if action != expected
                    else "weak_quote"
                    if verdict == "fail"
                    else "missing_evidence"
                )
            return Checked(verdict, reason, action, answer)
        if result is None:
            patch = simple_checkout_fix("late_update")
        else:
            output = dict(result.output)
            if (
                set(output) != {"file", "action", "seconds"}
                or output["file"] != "tests/test_checkout.py"
            ):
                return Checked("fail", "invalid_output", "abstain")
            patch = Patch.model_validate(
                {"operation": output["action"], "seconds": output["seconds"]}
            )
        if patch == "abstain":
            return Checked("fail", "invalid_output", "abstain")
        verdict = CHECKOUT.evaluate(simulate_checkout("late_update", patch))
        return Checked(
            verdict,
            None
            if verdict == "pass"
            else "fixed_delay"
            if patch.operation == "sleep"
            else "short_timeout",
            "change",
        )
    except ValidationError:
        return Checked("fail", "invalid_output", "abstain")


def evidence_digest(
    sample: Fixture, result: RunResult | None, expected: Behavior
) -> str:
    return sha256(
        canonical_bytes(
            {
                "fixture": sample.digest,
                "output": dict(result.output) if result else None,
                "expected": expected,
                "checker": sample.checker,
            }
        )
    ).hexdigest()
