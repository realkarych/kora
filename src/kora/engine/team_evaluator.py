from typing import Annotated, Self

from pydantic import Field, model_validator

from kora.engine.deterministic_eval import (
    CheckerAudit,
    Control,
    DeterministicEvaluator,
    audit_checker,
)
from kora.protocols.evaluator import (
    Check,
    EvaluatorReceipt,
    EvaluatorRecord,
    EvaluatorSample,
    EvaluatorStep,
    EvaluatorTask,
    EvaluatorWorker,
    Source,
)
from kora.protocols.identity import Identifier


class EvaluatorControl(EvaluatorRecord):
    name: Identifier
    sample: EvaluatorSample
    expected: Check


class EvaluatorSpec(EvaluatorRecord):
    step: EvaluatorStep
    required_sources: Annotated[tuple[Source, ...], Field(min_length=1, max_length=5)]
    controls: Annotated[
        tuple[EvaluatorControl, ...], Field(min_length=4, max_length=128)
    ]

    @model_validator(mode="after")
    def check_controls(self) -> Self:
        if len(set(self.required_sources)) != len(self.required_sources):
            raise ValueError("duplicate evaluator source")
        if {case.expected for case in self.controls} != {
            "pass",
            "fail",
            "incomplete",
            "error",
        }:
            raise ValueError("controls must exercise all checker outcomes")
        if len({case.sample.model_dump_json() for case in self.controls}) != len(
            self.controls
        ):
            raise ValueError("duplicate control sample")
        if any(not self.complete(case.sample) for case in self.controls):
            raise ValueError("control must reach worker with required evidence")
        return self

    def complete(self, sample: EvaluatorSample) -> bool:
        return {item.source for item in sample.evidence} == set(self.required_sources)


class TeamEvaluator:
    def __init__(
        self, spec: EvaluatorSpec, worker_id: str, worker: EvaluatorWorker
    ) -> None:
        self._spec = EvaluatorSpec.model_validate(spec)
        self._worker_id = worker_id
        self._worker = worker
        self._audit = audit_checker(
            DeterministicEvaluator(self._spec.step.version, self._dispatch),
            tuple(
                Control(case.name, case.sample, case.expected)
                for case in self._spec.controls
            ),
        )

    @property
    def audit(self) -> CheckerAudit:
        return self._audit

    def _dispatch(self, sample: EvaluatorSample) -> Check:
        task = EvaluatorTask(
            worker_id=self._worker_id, step=self._spec.step, sample=sample
        )
        if not self._worker.accepts(task.worker_id, task.step):
            raise ValueError("evaluator step unavailable")
        receipt = EvaluatorReceipt.model_validate(self._worker.submit(task))
        if receipt.task_digest != task.digest:
            raise ValueError("evaluator receipt mismatch")
        return receipt.outcome

    def evaluate(self, sample: EvaluatorSample) -> Check:
        if self.audit.mismatches:
            return "error"
        if not self._spec.complete(sample):
            return "incomplete"
        try:
            return self._dispatch(sample)
        except (ValueError, TimeoutError, ConnectionError):
            return "error"
