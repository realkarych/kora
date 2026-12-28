from concurrent.futures import ProcessPoolExecutor
from hashlib import sha256
from multiprocessing import get_context
from os import getpid
from typing import Literal

import pytest
from pydantic import ValidationError

from kora.engine.checkout_eval import CHECKOUT, checkout_controls
from kora.engine.judge import prepare_review
from kora.engine.judge_calibration import assess
from kora.engine.team_evaluator import EvaluatorControl, EvaluatorSpec, TeamEvaluator
from kora.protocols.evaluator import (
    Check,
    EvaluatorReceipt,
    EvaluatorSample,
    EvaluatorStep,
    EvaluatorTask,
    EvidencePin,
)
from tests.engine.test_judge import CAUSE, RUBRIC, access, evidence, judge, request

STEP = EvaluatorStep(
    name="checkout-stress",
    version="v2",
    package_sha256=sha256(b"checkout-stress-v2").hexdigest(),
    timeout_seconds=10,
    max_input_bytes=65536,
)


def sample(name: str) -> EvaluatorSample:
    pin = EvidencePin(source="check", artifact_sha256=sha256(name.encode()).hexdigest())
    return EvaluatorSample(evidence=(pin,))


SPEC = EvaluatorSpec(
    step=STEP,
    required_sources=("check",),
    controls=tuple(
        EvaluatorControl(
            name=case.name, sample=sample(case.name), expected=case.expected
        )
        for case in checkout_controls()
    ),
)


def checkout_worker(payload: str) -> tuple[int, str]:
    task = EvaluatorTask.model_validate_json(payload)
    if task.worker_id != "isolated" or task.step != STEP:
        raise ValueError("wrong evaluator binding")
    cases = {
        sample(case.name).model_dump_json(): case.sample for case in checkout_controls()
    }
    result = CHECKOUT.evaluate(cases[task.sample.model_dump_json()])
    receipt = EvaluatorReceipt(task_digest=task.digest, outcome=result)
    return getpid(), receipt.model_dump_json()


class CheckoutPeer:
    def __init__(self, pool: ProcessPoolExecutor) -> None:
        self.pool = pool
        self.pids: set[int] = set()
        self.tasks: list[EvaluatorTask] = []
        self.failure: (
            Literal["false_pass", "timeout", "wrong_digest", "unavailable"] | None
        ) = None

    def accepts(self, worker_id: str, step: EvaluatorStep) -> bool:
        return (
            worker_id == "isolated" and step == STEP and self.failure != "unavailable"
        )

    def submit(self, task: EvaluatorTask) -> EvaluatorReceipt:
        self.tasks.append(task)
        if self.failure == "timeout":
            raise TimeoutError
        if self.failure == "wrong_digest":
            return EvaluatorReceipt(task_digest="0" * 64, outcome="pass")
        if self.failure == "false_pass" and task.sample == sample("sleep(4)"):
            return EvaluatorReceipt(task_digest=task.digest, outcome="pass")
        future = self.pool.submit(checkout_worker, task.model_dump_json())
        pid, output = future.result(timeout=task.step.timeout_seconds)
        self.pids.add(pid)
        return EvaluatorReceipt.model_validate_json(output)


def test_real_worker_audit_and_hard_check_precedence() -> None:
    positive = judge(request(), "supports")
    with ProcessPoolExecutor(max_workers=1, mp_context=get_context("spawn")) as pool:
        worker = CheckoutPeer(pool)
        evaluator = TeamEvaluator(SPEC, "isolated", worker)

        outcomes: tuple[Check, ...] = tuple(
            evaluator.evaluate(case.sample) for case in SPEC.controls
        )
        checks = {
            check: assess(
                check,
                prepare_review(access(), evidence(), CAUSE, RUBRIC, check),
                positive,
                None,
            )
            for check in outcomes
        }
        missing = evaluator.evaluate(EvaluatorSample(evidence=()))

    assert evaluator.audit.checker_version == "v2"
    assert evaluator.audit.false_pass_rate == 0
    assert not evaluator.audit.mismatches
    assert len(worker.pids) == 1
    assert getpid() not in worker.pids
    assert len(worker.tasks) == len(SPEC.controls) * 2
    assert all(task.origin == "evaluation" for task in worker.tasks)
    assert outcomes == tuple(case.expected for case in SPEC.controls)
    assert missing == "incomplete"
    assert checks == {
        "pass": "uncalibrated",
        "incomplete": "insufficient_evidence",
        "fail": "fail",
        "error": "checker_error",
    }


def test_false_fix_disqualifies_even_after_worker_recovers() -> None:
    with ProcessPoolExecutor(max_workers=1, mp_context=get_context("spawn")) as pool:
        worker = CheckoutPeer(pool)
        worker.failure = "false_pass"
        evaluator = TeamEvaluator(SPEC, "isolated", worker)
        worker.failure = None

        outcome = evaluator.evaluate(sample("wait_for_update(4)"))

    assert evaluator.audit.false_passes == ("sleep(4)",)
    assert outcome == "error"
    assert len(worker.tasks) == len(SPEC.controls)


def test_worker_failure_or_changed_package_cannot_pass() -> None:
    altered = STEP.model_copy(update={"package_sha256": "a" * 64})
    with ProcessPoolExecutor(max_workers=1, mp_context=get_context("spawn")) as pool:
        worker = CheckoutPeer(pool)
        evaluator = TeamEvaluator(SPEC, "isolated", worker)
        good = sample("wait_for_update(4)")

        with pytest.raises(ValueError, match="unavailable"):
            TeamEvaluator(SPEC.model_copy(update={"step": altered}), "isolated", worker)
        worker.failure = "wrong_digest"
        wrong = evaluator.evaluate(good)
        worker.failure = "timeout"
        timeout = evaluator.evaluate(good)
        worker.failure = "unavailable"
        unavailable = evaluator.evaluate(good)

    assert wrong == timeout == unavailable == "error"


def test_reject_audit_without_negative_controls() -> None:
    controls = tuple(case for case in SPEC.controls if case.expected != "fail")

    with pytest.raises(ValidationError, match="all checker outcomes") as error:
        EvaluatorSpec(step=STEP, required_sources=("check",), controls=controls)

    assert error.value.error_count() == 1
