from dataclasses import dataclass, field
from hashlib import sha256

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.api.review_contract import Contract, Legacy, contract
from kora.api.run_inputs_route import INPUT_LIMITS
from kora.db.run_input_reads import RunInputBinding, read_params_preview
from kora.db.run_reviews import ReviewSource
from kora.engine.checkout_eval import (
    CHECKOUT,
    CHECKOUT_FILE,
    PENDING,
    Patch,
    simple_checkout_fix,
    simulate_checkout,
)
from kora.engine.ci_eval import CI_DECISION, Answer, CiObservation, CiSample
from kora.engine.run_input_values import decode_run_input_value
from kora.ir.json import JsonObject
from kora.ir.review import ReviewRule
from kora.ir.vcs_ref_json import canonical_bytes
from kora.models.graphs import OpaqueObject
from kora.models.run_result import RunResult
from kora.models.run_review import Check, Reason, ReviewInputError
from kora.protocols.eval_cases import Behavior, ReviewedCase

CHECKOUT_INPUT: JsonObject = {
    "job": "e2e-checkout",
    "log": f"FAILED {CHECKOUT_FILE}::test_order_ready_banner - {PENDING}",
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


@dataclass(frozen=True)
class Fixture:
    task: str
    digest: str
    ci: CiObservation | None
    review: ReviewRule | None = None
    checkout: JsonObject | None = None
    params: JsonObject | None = field(default=None, repr=False)

    @property
    def checker(self) -> str:
        if self.review:
            return self.review.digest
        return CI_DECISION.version if self.ci else CHECKOUT.version

    @property
    def checker_sha256(self) -> str:
        return (
            self.review.digest
            if self.review
            else sha256(self.checker.encode()).hexdigest()
        )

    @property
    def plain_sha256(self) -> str:
        name = self.checker if self.review else self.task
        return sha256((name + ".plain.v1").encode()).hexdigest()


async def fixture_inputs(
    reader: AsyncConnection, ns: str, item: ReviewSource
) -> tuple[JsonObject, str]:
    graph = item.graph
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
    return params, sha256(data).hexdigest()


async def fixture(
    reader: AsyncConnection, ns: str, item: ReviewSource, rule: Contract | None = None
) -> Fixture:
    if rule is None:
        rule = await contract(reader, ns, item)
    if rule is None:
        raise ReviewInputError(
            ("graph",),
            "Declare a review rule for this graph. Check can_review first.",
        )
    params, digest = await fixture_inputs(reader, ns, item)
    if isinstance(rule, ReviewRule):
        return Fixture(rule.task, digest, None, rule, params=params)
    if rule is Legacy.CI:
        try:
            observation = CiObservation.model_validate(params)
        except ValidationError:
            raise ReviewInputError(
                ("graph", "params"),
                "The CI check requires a job identifier and log text. "
                "Declare Review on the graph to check other inputs.",
            ) from None
        return Fixture(rule.value, digest, observation)
    if params not in (CHECKOUT_INPUT, CHECKOUT_BOUNDARY_INPUT):
        raise ReviewInputError(
            ("graph", "params"),
            "The checkout check requires a recorded checkout case. "
            "Declare Review on the graph to check other inputs.",
        )
    return Fixture(rule.value, digest, None, checkout=params)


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
    result: RunResult | OpaqueObject | None,
    *,
    plain: bool = False,
    failed: bool = False,
) -> Checked:
    if sample.review:
        if expected not in sample.review.outcomes:
            raise ReviewInputError(
                ("operation", "expected"),
                "Choose an outcome declared by the pinned review rule.",
            )
    else:
        choices = Legacy.CI.outcomes if sample.ci else Legacy.CHECKOUT.outcomes
        if expected not in choices:
            raise ReviewInputError(
                ("operation", "expected"),
                f"Set expected to {' or '.join(choices)} for this check.",
            )
    if not plain and result is None:
        return Checked(
            "fail" if failed else "incomplete",
            "run_failed" if failed else "missing_evidence",
            None,
        )
    output = result.output if isinstance(result, RunResult) else result
    if sample.review:
        observed = (
            sample.review.baseline
            if output is None
            else output.get(sample.review.field)
        )
        if not isinstance(observed, str) or observed not in sample.review.outcomes:
            return Checked("fail", "invalid_output", "abstain")
        if observed != expected:
            return Checked("fail", "wrong_action", observed)
        return Checked("pass", None, observed)
    try:
        if sample.ci:
            answer = (
                _plain_ci(sample.ci)
                if result is None
                else Answer.model_validate(output)
            )
            verdict = CI_DECISION.evaluate(CiSample(sample.ci, answer, expected))
            action: Behavior = "abstain"
            for item in Legacy.CI.outcomes:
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
        if output is None:
            patch = simple_checkout_fix("late_update")
        else:
            if (
                set(output) != {"file", "action", "seconds"}
                or output["file"] != CHECKOUT_FILE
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


def verify_example(
    source: ReviewSource, sample: Fixture, example: ReviewedCase
) -> None:
    if (
        example.run_id != "run_" + source.id
        or example.version_id != "gv_" + source.graph.version_id
        or example.conditions.environment_sha256 != source.contract_digest
        or example.conditions.fixture_sha256 != sample.digest
        or example.task_class != sample.task
        or example.review != sample.review
        or not example.reproducible
    ):
        raise ValueError("mismatched example")
    check(sample, example.expected, None)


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
