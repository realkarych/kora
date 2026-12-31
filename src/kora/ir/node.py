from enum import StrEnum
from typing import ClassVar, LiteralString, cast

from pydantic import GetJsonSchemaHandler, StrictStr, field_validator
from pydantic.json_schema import JsonSchemaValue
from pydantic_core import CoreSchema, PydanticCustomError

from kora.ir.record import IrRecord


class ExecutionFailureReason(StrEnum):
    CEL_BOUND_EXCEEDED = "cel_bound_exceeded"
    WORKER_SHUTDOWN = "worker_shutdown"
    WORKSPACE_UNAVAILABLE = "workspace_unavailable"
    NONZERO_EXIT = "nonzero_exit"
    INVALID_TOPIC = "invalid_topic"
    UNKNOWN_MESSAGE_ID = "unknown_message_id"
    DUPLICATE_MESSAGE_ID = "duplicate_message_id"
    MISSING_MESSAGE_ID = "missing_message_id"
    UNKNOWN_CANDIDATE_ID = "unknown_candidate_id"
    DUPLICATE_CANDIDATE_ID = "duplicate_candidate_id"
    MANUAL_SOURCE_VERIFICATION = "manual_source_verification"


class ErrorClass(StrEnum):
    HARNESS_ERROR = "harness_error"
    COMMAND_FAILED = "command_failed"
    TIMEOUT = "timeout"
    EVENTS_EXHAUSTED = "events_exhausted"
    BUDGET_EXHAUSTED = "budget_exhausted"
    ARTIFACT_INVALID = "artifact_invalid"
    ATTEMPT_FAILED = "attempt_failed"
    APPROVAL_REJECTED = "approval_rejected"
    APPROVAL_EXPIRED = "approval_expired"
    CANDIDATE_MOVED = "candidate_moved"
    WAIT_EXPIRED = "wait_expired"
    STALLED = "stalled"
    PROVIDER_LIMITED = "provider_limited"
    PROTECTED_PATH_MODIFIED = "protected_path_modified"
    CREDENTIAL_LEAK = "secret_leak"
    INTEGRITY_ERROR = "integrity_error"
    INFRASTRUCTURE = "infrastructure"
    CANCELLED = "cancelled"
    CONFIG_ERROR = "config_error"


EventReason = ErrorClass | ExecutionFailureReason


class ToolPolicy(IrRecord):
    shape_error: ClassVar[tuple[LiteralString, LiteralString]] = (
        "tool_policy_type",
        "the tool policy is not an object",
    )
    field_error: ClassVar[tuple[LiteralString, LiteralString]] = (
        "tool_policy_field_unknown",
        "the tool policy has an unknown field",
    )

    allow: tuple[StrictStr, ...] = ()
    deny: tuple[StrictStr, ...] = ()

    @classmethod
    def __get_pydantic_json_schema__(
        cls, core_schema: CoreSchema, handler: GetJsonSchemaHandler
    ) -> JsonSchemaValue:
        schema = super().__get_pydantic_json_schema__(core_schema, handler)
        schema["description"] = (
            "The tool-call policy of a node (DD-29, S2-2): allow and deny patterns "
            "in kora's tool-pattern grammar (protocols.md section 12), evaluated "
            "per layer together with the namespace policy: a deny in either "
            "layer wins, every layer with a non-empty allow list must match, "
            "and order inside an array has no effect"
        )
        return schema

    @field_validator("allow", "deny", mode="before")
    @classmethod
    def require_sequence(cls, value: object) -> object:
        if not isinstance(value, list | tuple):
            raise PydanticCustomError(
                "tool_policy_patterns", "the patterns are not a list"
            )
        return cast("list[object] | tuple[object, ...]", value)
