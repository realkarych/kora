from hashlib import sha256
from typing import Annotated, Literal, Protocol, Self, TypeAlias

from pydantic import ConfigDict, Field, model_validator

from kora.protocols.boundary import BoundaryModel
from kora.protocols.identity import Identifier, Sha256

Check: TypeAlias = Literal["pass", "fail", "incomplete", "error"]
Source: TypeAlias = Literal["log", "event", "check", "diff", "rework"]


class EvaluatorRecord(BoundaryModel):
    model_config = ConfigDict(strict=True, revalidate_instances="always")


class EvaluatorStep(EvaluatorRecord):
    name: Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{0,62}$")]
    version: Identifier
    package_sha256: Sha256
    timeout_seconds: Annotated[int, Field(gt=0, le=86400)]
    max_input_bytes: Annotated[int, Field(gt=0, le=2**31 - 1)]
    isolation: Literal["read_only_isolated"] = "read_only_isolated"


class EvidencePin(EvaluatorRecord):
    source: Source
    artifact_sha256: Sha256


class EvaluatorSample(EvaluatorRecord):
    evidence: Annotated[tuple[EvidencePin, ...], Field(max_length=32)]

    @model_validator(mode="after")
    def distinct(self) -> Self:
        if len(set(self.evidence)) != len(self.evidence):
            raise ValueError("duplicate evidence")
        return self


class EvaluatorTask(EvaluatorRecord):
    worker_id: Identifier
    step: EvaluatorStep
    sample: EvaluatorSample
    origin: Literal["evaluation"] = "evaluation"

    @property
    def digest(self) -> str:
        return sha256(self.model_dump_json().encode()).hexdigest()


class EvaluatorReceipt(EvaluatorRecord):
    task_digest: Sha256
    outcome: Check


class EvaluatorWorker(Protocol):
    def accepts(self, worker_id: str, step: EvaluatorStep) -> bool: ...
    def submit(self, task: EvaluatorTask) -> EvaluatorReceipt: ...
