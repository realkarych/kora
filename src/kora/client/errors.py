from dataclasses import dataclass
from enum import StrEnum
from typing import ClassVar, Literal, TypedDict, cast

from pydantic import BaseModel, ConfigDict, Field

from kora.ir.diagnostic_collection import DiagnosticCollection, DiagnosticCollector
from kora.ir.diagnostics import Diagnostic
from kora.ir.errors import KoraError
from kora.ir.json import JsonObject
from kora.ir.json import JsonValue as JsonValue
from kora.ir.node import EventReason
from kora.models.errors import ValidationDetails


class Outcome(StrEnum):
    """Whether the request was definitely unsent or may have reached the API."""

    NOT_SENT = "not_sent"
    UNKNOWN = "unknown"


class Failure(StrEnum):
    """The transport, policy or response check that caused a client failure."""

    CONNECTION = "connection"
    TLS = "tls"
    POOL = "pool"
    DESTINATION_POLICY = "destination_policy"
    PROXY_POLICY = "proxy_policy"
    DEADLINE = "deadline"
    STATUS_ENVELOPE = "status_envelope"
    JSON = "json"
    SCHEMA = "schema"
    RESPONSE_LIMIT = "response_limit"
    STREAM = "stream"


class ClientDetails(TypedDict):
    """Cause, delivery outcome and recovery guidance for a client failure."""

    reason: Failure
    outcome: Outcome
    recovery_hint: str


ClientCode = Literal["CLT001", "CLT002", "CLT003", "CLT004"]


class ClientErrorRecord(TypedDict):
    """Client diagnostic with a stable code and no automatic retry advice."""

    origin: Literal["client"]
    code: ClientCode
    message: str
    location: None
    retryable: Literal[False]
    details: ClientDetails
    request_id: None


class ClientErrorEnvelope(TypedDict):
    """Structured error returned by `ClientError.envelope()`."""

    error: ClientErrorRecord


MESSAGES: dict[str, str] = {
    "CLT001": "The API connection could not be established.",
    "CLT002": "The API request deadline expired.",
    "CLT003": "The API response was invalid.",
    "CLT004": "The API response stream ended unexpectedly.",
}
CODES: dict[Failure, ClientCode] = {
    Failure.CONNECTION: "CLT001",
    Failure.TLS: "CLT001",
    Failure.POOL: "CLT001",
    Failure.DESTINATION_POLICY: "CLT001",
    Failure.PROXY_POLICY: "CLT001",
    Failure.DEADLINE: "CLT002",
    Failure.STATUS_ENVELOPE: "CLT003",
    Failure.JSON: "CLT003",
    Failure.SCHEMA: "CLT003",
    Failure.RESPONSE_LIMIT: "CLT003",
    Failure.STREAM: "CLT004",
}
UNKNOWN_HINT: str = (
    "Inspect authoritative state and any remaining local output "
    "before retrying explicitly."
)
CONNECTION_HINT: str = (
    "Check connection settings without weakening credential transport policy."
)
CONTRACT_HINT: str = (
    "Check the request and client/API contract before trying again explicitly."
)


@dataclass(frozen=True)
class Correlation:
    """Request IDs from the response header and, for a replay, the original error."""

    request_id: str | None = None
    replayed_request_id: str | None = None


NO_CORRELATION = Correlation()


class ClientError(KoraError):
    """A request could not be sent or its response could not be trusted.

    The `reason` determines the client code. Check `outcome` before retrying
    a write. With `Outcome.UNKNOWN` the API may have applied it. Inspect server
    state first, even after a timeout.
    """

    def __init__(
        self,
        reason: Failure,
        outcome: Outcome = Outcome.UNKNOWN,
        correlation: Correlation = NO_CORRELATION,
    ) -> None:
        self.reason = reason
        self.outcome = outcome
        self.correlation = correlation
        self.code: ClientCode = CODES[reason]
        super().__init__(MESSAGES[self.code])

    def envelope(self) -> ClientErrorEnvelope:
        """Return a diagnostic with recovery guidance and no request data or IDs."""
        hint = UNKNOWN_HINT
        if self.outcome is Outcome.NOT_SENT:
            hint = CONNECTION_HINT if self.code == "CLT001" else CONTRACT_HINT
        return {
            "error": {
                "origin": "client",
                "code": self.code,
                "message": MESSAGES[self.code],
                "location": None,
                "retryable": False,
                "details": {
                    "reason": self.reason,
                    "outcome": self.outcome,
                    "recovery_hint": hint,
                },
                "request_id": None,
            }
        }


class CertificateVerificationError(ClientError):
    """The TLS peer certificate failed verification against the configured roots."""

    def __init__(self, outcome: Outcome, correlation: Correlation) -> None:
        super().__init__(Failure.TLS, outcome, correlation)

    def __str__(self) -> str:
        return (
            "TLS certificate verification failed. Check KORA_CA_BUNDLE. "
            "Kora ignores SSL_CERT_FILE."
        )


LocalValidationReason = Literal[
    "diagnostics_limit",
    "diagnostic_count_limit",
    "provider_failure",
    "dependency_unavailable",
]
LOCAL_VALIDATION_CODE = "CLT005"
LOCAL_VALIDATION_HINT = "Repair validation or its dependency before compiling again."
INTERNAL_FAILURE_MESSAGE = "Internal operation failure."
CompileArgument = Literal["arguments", "path", "format"]
COMPILE_ARGUMENT_CODE = "DSL016"
COMPILE_ARGUMENT_MESSAGES: dict[CompileArgument, str] = {
    "arguments": "Pass a source path and select JSON output.",
    "path": "The source path must be a nonempty string.",
    "format": "The output format must be json.",
}


def local_validation_error(reason: LocalValidationReason) -> JsonObject:
    return {
        "error": {
            "origin": "client",
            "code": LOCAL_VALIDATION_CODE,
            "message": "Local validation could not complete.",
            "location": None,
            "retryable": False,
            "details": {
                "reason": reason,
                "outcome": Outcome.NOT_SENT.value,
                "recovery_hint": LOCAL_VALIDATION_HINT,
            },
            "request_id": None,
        }
    }


def validation_findings(collection: DiagnosticCollection) -> JsonObject:
    return cast(
        "JsonObject",
        ValidationDetails.from_collection(collection).model_dump(mode="json"),
    )


def compile_argument_findings(reason: CompileArgument) -> JsonObject:
    collector = DiagnosticCollector()
    collector.add(
        Diagnostic(
            code=COMPILE_ARGUMENT_CODE, message=COMPILE_ARGUMENT_MESSAGES[reason]
        )
    )
    return validation_findings(collector.finish())


class ApiErrorFields(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(
        extra="ignore", strict=True, hide_input_in_errors=True
    )

    code: str = Field(pattern=r"^(?:API|IR|DSL|RT|POL)[0-9]{3}$")
    message: str = Field(min_length=1, max_length=1024)
    location: None
    retryable: bool
    details: dict[str, object]
    request_id: str = Field(min_length=1, max_length=256)


class ApiError(KoraError):
    """A structured API error or a local rejection of invalid arguments.

    Use `status` and `code` to handle the error. Inspect `body["error"]` for
    details. `content` holds the encoded body and `correlation` the request IDs.
    Local validation errors have origin `client` and no request ID.
    For a failed or cancelled run, `failure_reason` may identify the cause.
    """

    def __init__(
        self,
        status: int,
        code: str,
        body: JsonObject,
        content: bytes,
        correlation: Correlation,
        *,
        failure_reason: EventReason | None = None,
    ) -> None:
        self.status = status
        self.code = code
        self.body = body
        self.content = content
        self.correlation = correlation
        self.failure_reason = failure_reason
        super().__init__(f"The API returned an error ({status}).")
