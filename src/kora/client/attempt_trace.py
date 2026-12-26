from typing import ClassVar

from pydantic import (
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
    ValidationInfo,
    field_validator,
)

from kora.client.run_filters import NAME
from kora.client.validation import ArgumentIssue
from kora.ir.parameter_issue import ParameterRule
from kora.models.attempt_trace import (
    AttemptTraceOutlineResponse,
    AttemptTracePromptResponse,
    AttemptTraceRawOutputResponse,
    AttemptTraceResponse,
    AttemptTraceTurnsResponse,
    AttemptTraceValidationResponse,
    SectionStatus,
    TraceCursor,
    TracePage,
    TraceView,
    ValidationDiagnosis,
)
from kora.models.errors import WireRecord
from kora.models.launchable_graphs import GraphName
from kora.models.run_events import AttemptIdentity, RunIdentity


class TraceOptions(WireRecord):
    model_config: ClassVar[ConfigDict] = ConfigDict(strict=True)

    view: TraceView = "outline"
    cursor: TraceCursor | None = None
    limit: int | None = Field(default=None, ge=1, le=50)
    max_bytes: int | None = Field(default=None, ge=1024, le=262144)

    @field_validator("cursor")
    @classmethod
    def check_cursor(cls, cursor: str | None, info: ValidationInfo) -> str | None:
        if cursor is not None and info.data.get("view") in ("outline", "validation"):
            raise ValueError("This view has no continuation.")
        return cursor

    @field_validator("limit")
    @classmethod
    def check_limit(cls, limit: int | None, info: ValidationInfo) -> int | None:
        if limit is not None and info.data.get("view") != "turns":
            raise ValueError("Only turns support a limit.")
        return limit


class TraceArguments(TraceOptions):
    namespace: GraphName
    run_id: RunIdentity
    attempt_id: AttemptIdentity


ISSUES = {
    "namespace": ArgumentIssue("namespace", ParameterRule.INVALID_ID, NAME),
    "run_id": ArgumentIssue(
        "run_id", "invalid_run_id", "run_ followed by a 26-character ULID"
    ),
    "attempt_id": ArgumentIssue(
        "attempt_id", ParameterRule.INVALID_ID, "att_ followed by a 26-character ULID"
    ),
    "view": ArgumentIssue(
        "view", ParameterRule.ENUM, "outline, prompt, validation, raw_output or turns"
    ),
    "cursor": ArgumentIssue(
        "cursor", ParameterRule.INVALID_CURSOR, "a prompt, raw_output or turns cursor"
    ),
    "limit": ArgumentIssue(
        "limit", ParameterRule.INVALID_LIMIT, "an integer from 1 to 50 for turns"
    ),
    "max_bytes": ArgumentIssue(
        "max_bytes", ParameterRule.BYTE_LIMIT, "an integer from 1024 to 262144"
    ),
}


def trace_issue(error: ValidationError) -> ArgumentIssue:
    first = error.errors(include_input=False, include_context=False)[0]
    location = first["loc"]
    if location and location[0] in ISSUES:
        return ISSUES[str(location[0])]
    return ArgumentIssue(
        "arguments", ParameterRule.UNSUPPORTED_OPTION, "only documented trace options"
    )


TRACE_RESPONSE = TypeAdapter(AttemptTraceResponse)


def decode_trace(args: TraceArguments, value: object) -> AttemptTraceResponse:
    response = TRACE_RESPONSE.validate_python(value, strict=True)
    if (
        response.namespace != args.namespace
        or response.run_id != args.run_id
        or response.attempt_id != args.attempt_id
        or response.view != args.view
    ):
        raise ValueError("Mismatched trace identity or view.")
    diagnosis = None
    if isinstance(response, AttemptTraceOutlineResponse):
        if any(
            status.model_fields_set != SectionStatus.model_fields.keys()
            for status in response.sections.values()
        ):
            raise ValueError("Incomplete trace section.")
        diagnosis = response.validation_diagnosis
        available = response.sections["validation"].availability
        if diagnosis is not None and available not in (
            "present",
            "truncated",
            "masked",
        ):
            raise ValueError("Unavailable validation diagnosis.")
    elif isinstance(response, AttemptTraceValidationResponse):
        diagnosis = response.diagnosis
    if (
        diagnosis is not None
        and diagnosis.model_fields_set != ValidationDiagnosis.model_fields.keys()
    ):
        raise ValueError("Incomplete validation diagnosis.")
    if isinstance(response, TracePage) and response.next_cursor is not None:
        if response.next_cursor == args.cursor:
            raise ValueError("Trace cursor did not advance.")
    if isinstance(response, AttemptTraceTurnsResponse):
        if len(response.turns) > (args.limit or 20):
            raise ValueError("Too many turns.")
    if isinstance(response, AttemptTracePromptResponse | AttemptTraceRawOutputResponse):
        chunk = (
            response.prompt_chunk
            if response.view == "prompt"
            else response.content_chunk
        )
        size = len(chunk.encode("utf-8"))
        end = response.offset_bytes + size
        if (
            (args.cursor is None and response.offset_bytes != 0)
            or size > (args.max_bytes or 65536)
            or end > response.total_bytes
            or (
                response.next_cursor is not None
                and (
                    not size
                    and end < response.total_bytes
                    or response.view == "prompt"
                    and end == response.total_bytes
                )
            )
            or (
                end < response.total_bytes
                and response.next_cursor is None
                and not response.truncated
            )
        ):
            raise ValueError("Invalid trace chunk.")
    if (
        isinstance(response, AttemptTracePromptResponse)
        and response.resolved_inputs is not None
    ):
        if args.cursor is not None or response.resolved_inputs_truncated:
            raise ValueError("Unexpected resolved inputs.")
    return response
