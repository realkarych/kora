from typing import Annotated, Literal, Self

from pydantic import Field, StrictInt, StrictStr, model_validator
from pydantic_core import PydanticCustomError

from kora.ir.agent_session_validation import MAX_LOGICAL_BYTES
from kora.ir.json import JsonShapeError, parse_json_object
from kora.ir.structured_json import MAX_JSON_BYTES as MAX_SUMMARY_JSON_BYTES
from kora.ir.structured_json import MAX_JSON_DEPTH
from kora.models.errors import WireRecord
from kora.models.graphs import OpaqueObject, Sha256Hex
from kora.models.workers import WorkerName
from kora.protocols.identity import Identifier

WORKER_AGENT_SEAL_PATH: str = "/api/v1/worker-agent/attempts/{attempt_id}/seal"
WORKER_AGENT_COMPLETE_PATH: str = "/api/v1/worker-agent/attempts/{attempt_id}/complete"
MAX_SESSION_JSON_BYTES: int = MAX_LOGICAL_BYTES
MAX_SEAL_REQUEST_BYTES: int = 16 * 1024
MAX_COMPLETE_REQUEST_BYTES: int = (
    MAX_SUMMARY_JSON_BYTES + MAX_SESSION_JSON_BYTES + 65_536
)
MAX_WORKER_AGENT_RESPONSE_BYTES: int = 4096
MODEL_NAME_PATTERN: str = r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$"

WorkerErrorValue = Literal[
    "harness_error",
    "command_failed",
    "timeout",
    "events_exhausted",
    "budget_exhausted",
    "artifact_invalid",
    "stalled",
    "provider_limited",
    "protected_path_modified",
    "secret_leak",
    "integrity_error",
    "infrastructure",
    "config_error",
]
WorkerOutcome = Literal["succeeded", "failed"]


class WorkerAgentBinding(WireRecord):
    worker_id: WorkerName
    incarnation_id: Identifier
    execution_domain_id: Identifier
    dispatcher_id: Identifier
    lease_epoch: Annotated[StrictInt, Field(ge=1, le=2**63 - 1)]
    request_digest: Sha256Hex


class WorkerAgentSealRequest(WorkerAgentBinding):
    pass


class WorkerAgentResultPayload(WireRecord):
    summary: OpaqueObject
    session: OpaqueObject
    model: Annotated[StrictStr, Field(pattern=MODEL_NAME_PATTERN)]
    source_binding_digest: Sha256Hex

    @model_validator(mode="after")
    def require_bounded_payloads(self) -> Self:
        try:
            parse_json_object(
                self.summary,
                max_depth=MAX_JSON_DEPTH,
                max_bytes=MAX_SUMMARY_JSON_BYTES,
            )
            parse_json_object(
                self.session,
                max_depth=MAX_JSON_DEPTH,
                max_bytes=MAX_SESSION_JSON_BYTES,
            )
        except JsonShapeError:
            raise PydanticCustomError(
                "worker_payload_invalid",
                "Worker result payload exceeds its JSON bounds.",
            ) from None
        return self


class WorkerAgentCompleteRequest(WorkerAgentBinding):
    result: WorkerAgentResultPayload | None = None
    error_class: WorkerErrorValue | None = None

    @model_validator(mode="after")
    def require_single_outcome(self) -> Self:
        if (self.result is None) == (self.error_class is None):
            raise PydanticCustomError(
                "worker_outcome_invalid",
                "Exactly one of result or error_class must be provided.",
            )
        return self


class WorkerAgentSealResponse(WireRecord):
    accepted: Literal["seal"]
    attempt_id: Identifier
    request_digest: Sha256Hex


class WorkerAgentCompleteResponse(WireRecord):
    accepted: Literal["complete"]
    attempt_id: Identifier
    request_digest: Sha256Hex
    outcome: WorkerOutcome
