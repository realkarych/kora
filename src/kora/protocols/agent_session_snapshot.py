from dataclasses import dataclass, field
from hashlib import sha256
from typing import Literal, Protocol, cast

from kora.ir.agent_session import AgentSession
from kora.ir.cost import PriceRevision, UsageRow
from kora.ir.json import JsonObject
from kora.ir.pricing import estimate_usage_usd
from kora.ir.structured_output import StructuredOutput
from kora.ir.validation_diagnosis import ValidationDiagnosis, root_object_mismatch
from kora.ir.vcs_ref_json import canonical_bytes
from kora.protocols.boundary import BoundaryModel
from kora.protocols.harness import AgentExecution, SessionResult
from kora.protocols.runtime import SessionResultObservation, Workload


class AgentSessionPriceMismatch(ValueError):
    def __init__(self) -> None:
        super().__init__("finalization price revision does not match")


class AgentSessionSourceMismatch(ValueError):
    def __init__(self) -> None:
        super().__init__("finalization does not match the admitted workload")


class StructuredCandidateMissing(ValueError):
    def __init__(self, diagnosis: ValidationDiagnosis | None = None) -> None:
        self.diagnosis = diagnosis
        super().__init__("the checked result has no structured output")


def checked_structured_output(result: SessionResult) -> StructuredOutput:
    candidate = result.output
    terminal_ok = (
        result.terminal_reason == "completed"
        if result.harness == "pi"
        else result.terminal_reason is None
    )
    if (
        result.stop_reason != "completed"
        or not terminal_ok
        or result.error_class is not None
        or result.api_error_status is not None
        or result.error_summary is not None
        or result.output_diagnostic is not None
        or result.policy_bypass
        or result.unconfirmed_calls.total
        or candidate is None
    ):
        raise StructuredCandidateMissing()
    output = StructuredOutput(candidate.value)
    if result.harness in ("codex", "pi"):
        if candidate.source != "result_text":
            raise StructuredCandidateMissing()
        value = output.value
        if not isinstance(value, dict):
            raise StructuredCandidateMissing(root_object_mismatch(value))
    elif candidate.source != "structured_output":
        raise StructuredCandidateMissing()
    return output


class _FinalizationFacts(Protocol):
    @property
    def attempt_id(self) -> str: ...

    @property
    def execution_domain_id(self) -> str: ...

    @property
    def request_digest(self) -> str: ...

    @property
    def session_spec_digest(self) -> str: ...

    @property
    def price_table_id(self) -> str: ...

    @property
    def duration_ms(self) -> int: ...

    @property
    def capture(self) -> Literal["unavailable"]: ...

    def model_dump(self, *, mode: Literal["json"]) -> dict[str, object]: ...


class _FinalizationReceipt(Protocol):
    @property
    def references(self) -> BoundaryModel: ...


class _FinalizationRead(Protocol):
    @property
    def observation(self) -> SessionResultObservation: ...

    @property
    def facts(self) -> _FinalizationFacts: ...

    @property
    def receipt(self) -> _FinalizationReceipt: ...


@dataclass(frozen=True, slots=True, repr=False)
class PreparedAgentSessionSnapshot:
    logical: AgentSession
    logical_bytes: bytes = field(init=False)
    attempt_id: str
    node_path: str
    source_binding_digest: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "logical_bytes", self.logical.canonical_bytes())

    @property
    def logical_size(self) -> int:
        return len(self.logical_bytes)


def _priced_observation(row: UsageRow, price: PriceRevision) -> JsonObject:
    fields = cast("JsonObject", row.model_dump(mode="json", exclude={"source"}))
    fields["usd_estimate"] = estimate_usage_usd(row, price)
    return fields


def _document_digest(value: JsonObject) -> str:
    return f"sha256:{sha256(canonical_bytes(value)).hexdigest()}"


def prepare_agent_session_snapshot(
    finalization: _FinalizationRead,
    workload: Workload,
    price: PriceRevision,
    *,
    worker_id: str,
    image_digest: str | None,
) -> PreparedAgentSessionSnapshot:
    facts = finalization.facts
    spec = workload.session_spec
    if (
        workload.kind != "agent"
        or spec is None
        or facts.attempt_id != workload.attempt_id
        or facts.execution_domain_id != workload.execution_domain_id
        or facts.request_digest != workload.execution_request_digest
        or facts.request_digest != _document_digest(workload.execution_request)
        or facts.session_spec_digest != _document_digest(spec.model_dump(mode="json"))
    ):
        raise AgentSessionSourceMismatch()
    if (
        price.id != facts.price_table_id
        or price.id != spec.price_table_id
        or price.model_dump(mode="json") != spec.price_table
    ):
        raise AgentSessionPriceMismatch()
    request = AgentExecution.model_validate(workload.execution_request)
    result = finalization.observation.result
    if result.harness in ("codex", "pi") and request.harness != result.harness:
        raise AgentSessionSourceMismatch()
    logical = prepare_logical_session(
        result,
        price,
        harness=request.harness,
        worker_id=worker_id,
        image_digest=image_digest,
        duration_ms=facts.duration_ms,
        capture=facts.capture,
    )
    binding: JsonObject = {
        "facts": cast("JsonObject", facts.model_dump(mode="json")),
        "references": finalization.receipt.references.model_dump(mode="json"),
    }
    return PreparedAgentSessionSnapshot(
        logical,
        facts.attempt_id,
        request.node_path,
        sha256(canonical_bytes(binding)).hexdigest(),
    )


def prepare_logical_session(
    result: SessionResult,
    price: PriceRevision,
    *,
    harness: str,
    worker_id: str,
    image_digest: str | None,
    duration_ms: int,
    capture: Literal["unavailable"],
) -> AgentSession:
    denials = cast("JsonObject", result.denials.model_dump(mode="json"))
    denials["complete"] = result.denials_complete
    metadata: JsonObject = {
        "harness": harness,
        "installed_version": result.installed_version,
        "session_id": result.session_id,
        "billing_class": result.billing_class,
        "usage": [
            _priced_observation(row, price)
            for row in sorted(result.usage, key=lambda observation: observation.model)
        ],
        "usage_coverage": cast(
            "JsonObject", result.usage_coverage.model_dump(mode="json")
        ),
        "price_table_id": price.id,
        "turns": result.turns,
        "duration_ms": duration_ms,
        "stop_reason": result.stop_reason,
        "provenance": {"worker_id": worker_id, "image_digest": image_digest},
    }
    return AgentSession(
        {
            "metadata": metadata,
            "denials": denials,
            "transcript": {"capture": capture},
        }
    )
