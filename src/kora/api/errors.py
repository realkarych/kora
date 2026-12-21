from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType

from pydantic import ValidationError

from kora.ir.diagnostic_collection import (
    DiagnosticCollection,
    DiagnosticCollectionError,
)
from kora.ir.parameter_issue import ParameterIssue
from kora.models.errors import (
    HTTP_STATUSES as HTTP_STATUSES,
)
from kora.models.errors import (
    ApiError,
    ApiErrorCode,
    ApiErrorEnvelope,
    BacklogDetails,
    CancelledGrantEnvelope,
    CancelledGrantError,
    ConflictDetails,
    EmptyDetails,
    LimitScope,
    ParameterDetails,
    ValidationDetails,
)
from kora.protocols.errors import KoraProtocolError

MESSAGES = MappingProxyType(
    {
        ApiErrorCode.NOT_FOUND: "Object not found.",
        ApiErrorCode.CONFLICT: "Operation conflicts with current state.",
        ApiErrorCode.VALIDATION: "Request validation failed.",
        ApiErrorCode.IDEMPOTENCY_MISMATCH: (
            "Idempotency key does not match the request."
        ),
        ApiErrorCode.FORBIDDEN: "Operation is forbidden.",
        ApiErrorCode.APPROVAL_STALE: "Approval request is no longer current.",
        ApiErrorCode.WEBHOOK_AUTHENTICATION: "Webhook authentication failed.",
        ApiErrorCode.STALE_GRANT: "Execution grant is no longer current.",
        ApiErrorCode.UNAUTHENTICATED: "Authentication is required.",
        ApiErrorCode.INTERNAL: "Internal operation failure.",
        ApiErrorCode.UNAVAILABLE: "Required service is unavailable.",
        ApiErrorCode.METHOD_NOT_ALLOWED: "Request method is not allowed.",
        ApiErrorCode.METHOD_NOT_IMPLEMENTED: "Request method is not implemented.",
    }
)


class InvalidCredential(StrEnum):
    MISSING = "missing"
    MALFORMED = "malformed"
    UNKNOWN = "unknown"
    EXPIRED = "expired"
    REVOKED = "revoked"
    COOKIE_ONLY = "cookie_only"


class RequestRejection(StrEnum):
    MALFORMED_JSON = "malformed_json"
    INVALID_ENCODING = "invalid_encoding"
    BYTE_LIMIT = "byte_limit"
    FRAMEWORK_SHAPE = "framework_shape"
    DOCUMENT = "document"
    SELECTORS = "selectors"
    INCOMPLETE_BODY = "incomplete_body"
    PARAMETERS = "parameters"
    SECRETS = "secrets"
    IDEMPOTENCY_KEY = "idempotency_key"


class DependencyRetryContext(StrEnum):
    READ = "read"
    PROVEN_PRE_EFFECT = "proven_pre_effect"
    EXPLICIT_OPERATION_SAFE_RETRY = "explicit_operation_safe_retry"
    UNKNOWN_OUTCOME = "unknown_outcome"


@dataclass(frozen=True)
class ErrorMetadata:
    status: int
    headers: tuple[tuple[str, str], ...]


def error_metadata(
    envelope: ApiErrorEnvelope | CancelledGrantEnvelope,
) -> ErrorMetadata:
    code = envelope.error.code
    if code == ApiErrorCode.METHOD_NOT_ALLOWED:
        raise ValueError("Method refusal metadata requires the active handler catalog.")
    return ErrorMetadata(
        status=HTTP_STATUSES[code],
        headers=(("WWW-Authenticate", "Bearer"),)
        if code == ApiErrorCode.UNAUTHENTICATED
        else (),
    )


def definitive_error(code: ApiErrorCode, *, request_id: str) -> ApiErrorEnvelope:
    if type(code) is not ApiErrorCode or code in (
        ApiErrorCode.INTERNAL,
        ApiErrorCode.UNAVAILABLE,
    ):
        raise ValueError("A definitive API error code is required.")
    return ApiErrorEnvelope(
        error=ApiError(
            code=code,
            message=MESSAGES[code],
            retryable=False,
            details=EmptyDetails(),
            request_id=request_id,
        )
    )


def unauthenticated_error(
    category: InvalidCredential, *, request_id: str
) -> ApiErrorEnvelope:
    if type(category) is not InvalidCredential:
        raise ValueError("An invalid credential category is required.")
    return definitive_error(ApiErrorCode.UNAUTHENTICATED, request_id=request_id)


def request_rejection(
    reason: RequestRejection | ValidationError, *, request_id: str
) -> ApiErrorEnvelope:
    if not isinstance(reason, ValidationError) and type(reason) is not RequestRejection:
        raise ValueError("A request rejection classification is required.")
    return definitive_error(ApiErrorCode.VALIDATION, request_id=request_id)


def parameter_error(issue: ParameterIssue, *, request_id: str) -> ApiErrorEnvelope:
    return ApiErrorEnvelope(
        error=ApiError(
            code=ApiErrorCode.VALIDATION,
            message=MESSAGES[ApiErrorCode.VALIDATION],
            retryable=False,
            details=ParameterDetails(
                field_path=issue.field_path, rule=issue.rule, expected=issue.expected
            ),
            request_id=request_id,
        )
    )


def internal_error(*, request_id: str) -> ApiErrorEnvelope:
    return ApiErrorEnvelope(
        error=ApiError(
            code=ApiErrorCode.INTERNAL,
            message=MESSAGES[ApiErrorCode.INTERNAL],
            retryable=False,
            details=EmptyDetails(),
            request_id=request_id,
        )
    )


def credential_audit_commit_failure(*, request_id: str) -> ApiErrorEnvelope:
    return ApiErrorEnvelope(
        error=ApiError(
            code=ApiErrorCode.INTERNAL,
            message=MESSAGES[ApiErrorCode.INTERNAL],
            retryable=True,
            details=EmptyDetails(),
            request_id=request_id,
        )
    )


def dependency_unavailable(
    context: DependencyRetryContext, *, request_id: str
) -> ApiErrorEnvelope:
    if type(context) is not DependencyRetryContext:
        raise ValueError("An explicit dependency retry context is required.")
    return ApiErrorEnvelope(
        error=ApiError(
            code=ApiErrorCode.UNAVAILABLE,
            message=MESSAGES[ApiErrorCode.UNAVAILABLE],
            retryable=context != DependencyRetryContext.UNKNOWN_OUTCOME,
            details=EmptyDetails(),
            request_id=request_id,
        )
    )


def validation_failure(failure: object, *, request_id: str) -> ApiErrorEnvelope:
    if not isinstance(failure, KoraProtocolError | DiagnosticCollectionError):
        raise ValueError("A validation failure is required.")
    return internal_error(request_id=request_id)


def deployment_validation_error(
    collection: DiagnosticCollection, *, request_id: str
) -> ApiErrorEnvelope:
    details = ValidationDetails.from_collection(collection)
    if details.is_valid:
        raise ValueError("A deployment refusal requires an invalid collection.")
    return ApiErrorEnvelope(
        error=ApiError(
            code=ApiErrorCode.VALIDATION,
            message=MESSAGES[ApiErrorCode.VALIDATION],
            retryable=False,
            details=details,
            request_id=request_id,
        )
    )


def cancelled_grant_error(*, request_id: str) -> CancelledGrantEnvelope:
    return CancelledGrantEnvelope(error=CancelledGrantError(request_id=request_id))


def lock_timeout_error(*, request_id: str) -> ApiErrorEnvelope:
    return ApiErrorEnvelope(
        error=ApiError(
            code=ApiErrorCode.CONFLICT,
            message=MESSAGES[ApiErrorCode.CONFLICT],
            retryable=True,
            details=ConflictDetails(reason="lock_timeout"),
            request_id=request_id,
        )
    )


def backlog_full_error(
    namespace: str, limit: int, used: int, *, request_id: str
) -> ApiErrorEnvelope:
    return ApiErrorEnvelope(
        error=ApiError(
            code=ApiErrorCode.CONFLICT,
            message=MESSAGES[ApiErrorCode.CONFLICT],
            retryable=True,
            details=BacklogDetails(
                reason="run_backlog_full",
                scope=LimitScope(kind="namespace", id=namespace),
                limit_name="max_pending_runs",
                limit=limit,
                used=used,
                next_action="retry_start",
            ),
            request_id=request_id,
        )
    )
