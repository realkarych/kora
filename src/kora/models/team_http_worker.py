from base64 import b64decode, b64encode
from binascii import Error as Base64Error
from typing import Annotated, Literal, Self

from pydantic import Field, StrictInt, StrictStr, ValidationError, model_validator
from pydantic_core import PydanticCustomError

from kora.ir.agent_session_validation import MAX_LOGICAL_BYTES
from kora.ir.json import JsonShapeError, parse_json_object
from kora.ir.structured_json import MAX_JSON_BYTES as MAX_SUMMARY_JSON_BYTES
from kora.ir.structured_json import MAX_JSON_DEPTH
from kora.models.errors import WireRecord
from kora.models.first_agent import FirstAgentInstallation
from kora.models.graphs import OpaqueObject, Sha256Hex
from kora.models.workers import WorkerName
from kora.protocols.attempt_trace import (
    DEFAULT_MAX_TRACE_BYTES,
    TRACE_VERSION,
    AttemptTrace,
    TraceRefused,
    TraceVersion,
    decode_trace,
)
from kora.protocols.first_agent import SummaryReference
from kora.protocols.identity import Identifier

WORKER_INPUTS_PATH = "/api/v1/worker-agent/attempts/{attempt_id}/inputs"
MAX_WORKER_INPUTS_BYTES = 3 * 1024**2
WORKER_AGENT_SEAL_PATH: str = "/api/v1/worker-agent/attempts/{attempt_id}/seal"
WORKER_AGENT_COMPLETE_PATH: str = "/api/v1/worker-agent/attempts/{attempt_id}/complete"
MAX_SESSION_JSON_BYTES: int = MAX_LOGICAL_BYTES
MAX_SEAL_REQUEST_BYTES: int = 16 * 1024
MAX_COMPLETE_REQUEST_BYTES: int = (
    MAX_SUMMARY_JSON_BYTES + MAX_SESSION_JSON_BYTES + 65_536
)
MAX_WORKER_AGENT_RESPONSE_BYTES: int = 4096
MAX_TRACE_BASE64_BYTES = 4 * ((DEFAULT_MAX_TRACE_BYTES + 2) // 3)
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


class WorkerGrant(WireRecord):
    worker_id: WorkerName
    incarnation_id: Identifier
    execution_domain_id: Identifier
    dispatcher_id: Identifier
    lease_epoch: Annotated[StrictInt, Field(ge=1, le=2**63 - 1)]


class WorkerAgentBinding(WorkerGrant):
    request_digest: Sha256Hex


class WorkerInputsRequest(WorkerGrant):
    request_digest: Sha256Hex | None = None


class WorkerInputs(WireRecord):
    attempt_id: Identifier
    installation: FirstAgentInstallation
    layout: Literal["literal", "named", "draft", "command", "feedback", "unavailable"]
    references: Annotated[tuple[SummaryReference, ...], Field(max_length=32)]
    data: Annotated[StrictStr, Field(max_length=1024**2, repr=False)]


class WorkerCommandResult(WireRecord):
    output: Annotated[StrictStr, Field(min_length=2, max_length=256 * 1024, repr=False)]
    duration_ms: Annotated[StrictInt, Field(ge=0, le=2**63 - 1)]


class WorkerAgentSealRequest(WorkerAgentBinding):
    attempt_trace_version: TraceVersion | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class WorkerAgentSealResponse(WireRecord):
    accepted: Literal["seal"]
    attempt_id: Identifier
    request_digest: Sha256Hex
    attempt_trace_version: TraceVersion | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class WorkerAttemptTrace(WireRecord):
    format_version: TraceVersion
    digest: Sha256Hex
    payload_base64: Annotated[
        StrictStr, Field(min_length=4, max_length=MAX_TRACE_BASE64_BYTES, repr=False)
    ]

    def decode(self) -> AttemptTrace:
        try:
            data = b64decode(self.payload_base64, validate=True)
        except (Base64Error, ValueError):
            raise TraceRefused() from None
        if b64encode(data).decode("ascii") != self.payload_base64:
            raise TraceRefused()
        return decode_trace(data, digest=self.digest)

    @model_validator(mode="after")
    def require_valid_trace(self) -> Self:
        try:
            trace = self.decode()
        except TraceRefused:
            raise PydanticCustomError(
                "worker_trace_invalid", "Invalid attempt trace."
            ) from None
        if not trace.turns:
            raise PydanticCustomError("worker_trace_empty", "Empty attempt trace.")
        return self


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
    command: WorkerCommandResult | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    error_class: WorkerErrorValue | None = None
    attempt_trace_version: TraceVersion | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    attempt_trace: WorkerAttemptTrace | None = Field(
        default=None, exclude_if=lambda value: value is None, repr=False
    )

    @model_validator(mode="after")
    def require_single_outcome(self) -> Self:
        if (
            sum(
                item is not None
                for item in (self.result, self.error_class, self.command)
            )
            != 1
        ):
            raise PydanticCustomError(
                "worker_outcome_invalid",
                "Exactly one outcome must be provided.",
            )
        if self.attempt_trace is not None and (
            self.attempt_trace_version != self.attempt_trace.format_version
            or len(self.model_dump_json().encode()) > MAX_COMPLETE_REQUEST_BYTES
        ):
            raise PydanticCustomError(
                "worker_trace_envelope", "Invalid attempt trace envelope."
            )
        return self

    def with_attempt_trace(
        self, seal: WorkerAgentSealResponse, trace: AttemptTrace
    ) -> Self:
        """Omit optional evidence when negotiation or encoded space is absent."""
        if (
            seal.attempt_trace_version != TRACE_VERSION
            or seal.request_digest != self.request_digest
            or not trace.turns
            or len(trace.payload) > DEFAULT_MAX_TRACE_BYTES
        ):
            return self
        try:
            return type(self).model_validate(
                {
                    **self.model_dump(),
                    "attempt_trace_version": TRACE_VERSION,
                    "attempt_trace": {
                        "format_version": TRACE_VERSION,
                        "digest": trace.digest,
                        "payload_base64": b64encode(trace.payload).decode("ascii"),
                    },
                }
            )
        except ValidationError:
            return self


class WorkerAgentCompleteResponse(WireRecord):
    accepted: Literal["complete"]
    attempt_id: Identifier
    request_digest: Sha256Hex
    outcome: WorkerOutcome
