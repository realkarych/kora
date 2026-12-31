from enum import StrEnum
from types import MappingProxyType
from typing import Annotated, ClassVar, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
    model_validator,
)
from pydantic_core import PydanticCustomError

from kora.ir.diagnostic_collection import (
    EMPTY_BYTES,
    MAX_DIAGNOSTIC_BYTES,
    MAX_DIAGNOSTICS,
    DiagnosticCollection,
    copy_diagnostic,
    encoded_diagnostic,
)
from kora.ir.diagnostics import (
    MAX_INTEGER,
    Diagnostic,
    Index,
    Text1024,
    closed_fields,
)
from kora.ir.node import EventReason
from kora.ir.parameter_issue import MAX_EXPECTED_LENGTH, ParameterRule
from kora.protocols.worker_heartbeats import (
    DispatcherEvidenceDetails,
    RuntimeEvidenceDetails,
)


class ApiErrorCode(StrEnum):
    NOT_FOUND = "API001"
    CONFLICT = "API002"
    VALIDATION = "API003"
    IDEMPOTENCY_MISMATCH = "API004"
    FORBIDDEN = "API005"
    APPROVAL_STALE = "API006"
    WEBHOOK_AUTHENTICATION = "API007"
    STALE_GRANT = "API008"
    UNAUTHENTICATED = "API009"
    INTERNAL = "API010"
    UNAVAILABLE = "API011"
    METHOD_NOT_ALLOWED = "API012"
    METHOD_NOT_IMPLEMENTED = "API013"


HTTP_STATUSES = MappingProxyType(
    {
        ApiErrorCode.NOT_FOUND: 404,
        ApiErrorCode.CONFLICT: 409,
        ApiErrorCode.VALIDATION: 422,
        ApiErrorCode.IDEMPOTENCY_MISMATCH: 409,
        ApiErrorCode.FORBIDDEN: 403,
        ApiErrorCode.APPROVAL_STALE: 409,
        ApiErrorCode.WEBHOOK_AUTHENTICATION: 401,
        ApiErrorCode.STALE_GRANT: 409,
        ApiErrorCode.UNAUTHENTICATED: 401,
        ApiErrorCode.INTERNAL: 500,
        ApiErrorCode.UNAVAILABLE: 503,
        ApiErrorCode.METHOD_NOT_ALLOWED: 405,
        ApiErrorCode.METHOD_NOT_IMPLEMENTED: 501,
    }
)


class WireRecord(BaseModel):
    model_config: ClassVar[ConfigDict] = ConfigDict(
        frozen=True, extra="forbid", hide_input_in_errors=True
    )

    @model_validator(mode="before")
    @classmethod
    def require_known_fields(cls, value: object) -> object:
        return closed_fields(value, cls.model_fields)


class EmptyDetails(WireRecord):
    pass


class TraceUnavailableDetails(WireRecord):
    reason: Literal["trace_expired", "trace_unavailable"]


class ConflictDetails(WireRecord):
    reason: Literal[
        "lock_timeout",
        "grant_history_conflict",
        "usage_conflict",
        "usage_regression",
        "read_budget_exceeded",
    ]


class ParameterDetails(WireRecord):
    field_path: Annotated[
        StrictStr,
        Field(
            max_length=256,
            pattern=(
                r"^(?:params(?:\.[A-Za-z_][A-Za-z0-9_]{0,63}|\[[0-9]{1,6}\])*"
                r"|cron|misfire|misfire_grace_seconds"
                r"|cursor|limit|follow|timezone|graph|target|status|since|until)$"
            ),
        ),
    ]
    rule: ParameterRule
    expected: (
        Annotated[StrictStr, Field(max_length=MAX_EXPECTED_LENGTH, pattern=r"^[ -~]+$")]
        | None
    ) = None


class ResultConflictDetails(WireRecord):
    reason: Literal["run_in_progress", "run_failed", "run_cancelled"]
    next_action: Literal["check_runs_or_events"]
    failure_reason: EventReason | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class LimitScope(WireRecord):
    kind: Literal["namespace"]
    id: StrictStr


class BacklogDetails(WireRecord):
    reason: Literal["run_backlog_full"]
    scope: LimitScope
    limit_name: Literal["max_pending_runs"]
    limit: Annotated[StrictInt, Field(ge=1)]
    used: Annotated[StrictInt, Field(ge=0)]
    next_action: Literal["retry_start"]


class ReadProjectionDetails(WireRecord):
    reason: Literal["read_projection_too_large"]
    run_id: StrictStr


class ValidationDetails(WireRecord):
    errors: tuple[Diagnostic, ...] = Field(max_length=MAX_DIAGNOSTICS)
    warnings: tuple[Diagnostic, ...] = Field(max_length=MAX_DIAGNOSTICS)
    errors_omitted: Index
    warnings_omitted: Index

    @model_validator(mode="after")
    def require_collection_bounds(self) -> Self:
        count = (
            len(self.errors)
            + len(self.warnings)
            + self.errors_omitted
            + self.warnings_omitted
        )
        if count > MAX_INTEGER:
            raise PydanticCustomError(
                "diagnostic_count_limit",
                "Diagnostic count exceeds the supported range.",
            )
        size = EMPTY_BYTES
        for findings in (self.errors, self.warnings):
            size += max(0, len(findings) - 1)
            for finding in findings:
                size += len(encoded_diagnostic(copy_diagnostic(finding)))
                if size > MAX_DIAGNOSTIC_BYTES:
                    raise PydanticCustomError(
                        "diagnostic_byte_limit",
                        "Diagnostic data exceeds its byte limit.",
                    )
        return self

    @classmethod
    def from_collection(cls, collection: DiagnosticCollection) -> Self:
        if (
            len(collection.errors) > MAX_DIAGNOSTICS
            or len(collection.warnings) > MAX_DIAGNOSTICS
        ):
            raise ValueError("Diagnostic collection exceeds its count limit.")
        return cls(
            errors=tuple(copy_diagnostic(item) for item in collection.errors),
            warnings=tuple(copy_diagnostic(item) for item in collection.warnings),
            errors_omitted=collection.errors_omitted,
            warnings_omitted=collection.warnings_omitted,
        )

    @property
    def is_valid(self) -> bool:
        return not self.errors and self.errors_omitted == 0


class ValidationResult(ValidationDetails):
    valid: StrictBool

    @model_validator(mode="after")
    def require_validity(self) -> Self:
        expected = not self.errors and self.errors_omitted == 0
        if self.valid != expected:
            raise PydanticCustomError(
                "diagnostic_validity", "Validation result contradicts its findings."
            )
        return self

    @classmethod
    def from_collection(cls, collection: DiagnosticCollection) -> Self:
        details = ValidationDetails.from_collection(collection)
        return cls(
            valid=details.is_valid,
            errors=details.errors,
            warnings=details.warnings,
            errors_omitted=details.errors_omitted,
            warnings_omitted=details.warnings_omitted,
        )


def require_api_error_fields(code: ApiErrorCode, message: str, retryable: bool) -> None:
    fixed_messages = {
        ApiErrorCode.UNAUTHENTICATED: "Authentication is required.",
        ApiErrorCode.INTERNAL: "Internal operation failure.",
        ApiErrorCode.UNAVAILABLE: "Required service is unavailable.",
        ApiErrorCode.METHOD_NOT_ALLOWED: "Request method is not allowed.",
        ApiErrorCode.METHOD_NOT_IMPLEMENTED: "Request method is not implemented.",
    }
    fixed = fixed_messages.get(code)
    if fixed is not None and message != fixed:
        raise PydanticCustomError("api_message", "API error message is fixed.")
    if retryable and code not in (
        ApiErrorCode.CONFLICT,
        ApiErrorCode.INTERNAL,
        ApiErrorCode.UNAVAILABLE,
    ):
        raise PydanticCustomError("api_retryable", "API error cannot be retried.")


class ApiError(WireRecord):
    code: ApiErrorCode
    message: Text1024
    location: None = None
    retryable: StrictBool
    details: (
        EmptyDetails
        | TraceUnavailableDetails
        | ConflictDetails
        | ResultConflictDetails
        | BacklogDetails
        | ReadProjectionDetails
        | ParameterDetails
        | ValidationDetails
        | RuntimeEvidenceDetails
        | DispatcherEvidenceDetails
    )
    request_id: StrictStr

    @model_validator(mode="after")
    def require_code_contract(self) -> Self:
        require_api_error_fields(self.code, self.message, self.retryable)
        if isinstance(self.details, RuntimeEvidenceDetails | DispatcherEvidenceDetails):
            expected = (
                ApiErrorCode.VALIDATION
                if self.details.reason == "evidence_unbound"
                else ApiErrorCode.CONFLICT
            )
            if self.code != expected:
                raise PydanticCustomError(
                    "api_details", "API error details are invalid."
                )
        elif isinstance(self.details, TraceUnavailableDetails):
            if self.code != ApiErrorCode.NOT_FOUND:
                raise PydanticCustomError(
                    "api_details", "API error details are invalid."
                )
        elif isinstance(self.details, ValidationDetails | ParameterDetails):
            if self.code != ApiErrorCode.VALIDATION:
                raise PydanticCustomError(
                    "api_details", "API error details are invalid."
                )
        elif isinstance(
            self.details,
            ConflictDetails
            | ResultConflictDetails
            | BacklogDetails
            | ReadProjectionDetails,
        ):
            if self.code != ApiErrorCode.CONFLICT:
                raise PydanticCustomError(
                    "api_details", "API error details are invalid."
                )
        return self


class ApiErrorEnvelope(WireRecord):
    error: ApiError


class CancelledGrantDetails(WireRecord):
    reason: Literal["grant_cancelled"] = "grant_cancelled"


class CancelledGrantError(WireRecord):
    code: Literal[ApiErrorCode.CONFLICT] = ApiErrorCode.CONFLICT
    message: Literal["The run cancelled this worker grant."] = (
        "The run cancelled this worker grant."
    )
    location: None = None
    retryable: Literal[False] = False
    details: CancelledGrantDetails = CancelledGrantDetails()
    request_id: StrictStr


class CancelledGrantEnvelope(WireRecord):
    error: CancelledGrantError
