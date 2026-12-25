from typing import Annotated, Literal, Self

from pydantic import (
    ConfigDict,
    Field,
    JsonValue,
    TypeAdapter,
    ValidationError,
    model_validator,
)

from kora.client.run_filters import NAME
from kora.client.validation import ArgumentIssue
from kora.ir.parameter_issue import ParameterRule
from kora.models.errors import WireRecord
from kora.models.launchable_graphs import GraphName
from kora.models.run_events import CURSOR_BYTES, AttemptIdentity, RunIdentity
from kora.protocols.identity import Sha256

TraceSection = Literal["prompt", "validation", "raw_output", "turns"]
TraceView = Literal["outline", "prompt", "validation", "raw_output", "turns"]
TraceCursor = Annotated[str, Field(pattern=r"^[!-~]+$", max_length=CURSOR_BYTES)]
RequestState = Literal["prepared", "dispatched", "unknown"]
Captured = Literal["present", "truncated", "masked"]
ByteCount = Annotated[int, Field(ge=0)]


class TraceRecord(WireRecord):
    model_config = ConfigDict(strict=True)


class TraceOptions(TraceRecord):
    view: TraceView = "outline"
    cursor: TraceCursor | None = None
    limit: int | None = Field(default=None, ge=1, le=50)
    max_bytes: int | None = Field(default=None, ge=1024, le=262144)

    @model_validator(mode="after")
    def check_cursor(self) -> Self:
        if self.cursor is not None and self.view in ("outline", "validation"):
            raise ValueError("This view has no continuation.")
        return self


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
        "limit", ParameterRule.INVALID_LIMIT, "an integer from 1 to 50"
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
    if first["type"] == "value_error":
        return ISSUES["cursor"]
    return ArgumentIssue(
        "arguments", ParameterRule.UNSUPPORTED_OPTION, "only documented trace options"
    )


class AttemptTraceHeader(TraceRecord):
    namespace: GraphName
    run_id: RunIdentity
    attempt_id: AttemptIdentity
    node_path: str
    node_kind: str
    attempt_number: int
    subgraph_attempt: int
    status: Literal["queued", "running", "succeeded", "failed", "cancelled"]
    error_class: str | None


class SectionStatus(TraceRecord):
    availability: Captured | Literal["unavailable", "expired", "missing"]
    source_bytes: ByteCount | None
    retained_bytes: ByteCount | None
    digest: Sha256 | None


class ValidationDiagnosis(TraceRecord):
    stage: Literal[
        "input_selection", "parse", "schema", "projection", "policy", "harness"
    ]
    rule: str
    instance_path: str | None
    expected: str | None
    actual: (
        Literal["string", "number", "integer", "boolean", "null", "array", "object"]
        | None
    )
    line: int | None = Field(ge=1)
    column: int | None = Field(ge=1)


class TraceSpanSummary(TraceRecord):
    span_id: str
    parent_span_id: str | None
    kind: Literal["attempt", "request_prepare", "model_turn", "tool_call", "validation"]
    name: str
    status: Literal["ok", "error", "cancelled", "unknown"]
    started_at: str | None
    ended_at: str | None
    duration_ms: int | None


class AttemptTraceOutlineResponse(AttemptTraceHeader):
    view: Literal["outline"]
    request_state: RequestState | Literal["unavailable"]
    harness: str | None
    model: str | None
    instruction_digest: str | None
    schema_digest: str | None
    harness_wrapper_note: str | None
    sections: dict[TraceSection, SectionStatus]
    validation_diagnosis: ValidationDiagnosis | None
    spans: list[TraceSpanSummary]
    turn_count: int | None
    tool_call_count: int | None
    next_recommended_view: TraceSection | None


class TracePage(AttemptTraceHeader):
    truncated: bool
    next_cursor: TraceCursor | None = Field(repr=False)


class AttemptTracePromptResponse(TracePage):
    view: Literal["prompt"]
    request_state: RequestState
    render_profile: str
    instruction_digest: str | None
    schema_digest: str | None
    harness_wrapper_note: str | None
    prompt_chunk: str = Field(repr=False)
    offset_bytes: ByteCount
    total_bytes: ByteCount
    resolved_inputs: JsonValue = Field(repr=False)
    resolved_inputs_truncated: bool


class AttemptTraceValidationResponse(AttemptTraceHeader):
    view: Literal["validation"]
    diagnosis: ValidationDiagnosis | None
    candidate_index: int | None
    schema_digest: str | None


class AttemptTraceRawOutputResponse(TracePage):
    view: Literal["raw_output"]
    availability: Captured
    candidate_index: int
    content_chunk: str = Field(repr=False)
    offset_bytes: ByteCount
    total_bytes: ByteCount
    masked: bool


class TraceTurnItem(TraceRecord):
    seq: int
    role: Literal["user", "assistant", "tool"]
    kind: Literal["message", "tool_call", "tool_result", "candidate"]
    call_id: str | None
    tool_name: str | None
    is_error: bool
    text: str = Field(repr=False)
    truncated: bool
    masked: bool
    timestamp: str | None


class AttemptTraceTurnsResponse(TracePage):
    view: Literal["turns"]
    availability: Captured
    turns: list[TraceTurnItem]


AttemptTraceResponse = Annotated[
    AttemptTraceOutlineResponse
    | AttemptTracePromptResponse
    | AttemptTraceValidationResponse
    | AttemptTraceRawOutputResponse
    | AttemptTraceTurnsResponse,
    Field(discriminator="view"),
]
TRACE_RESPONSE = TypeAdapter(AttemptTraceResponse)


def decode_trace(args: TraceArguments, value: object) -> AttemptTraceResponse:
    response = TRACE_RESPONSE.validate_python(value)
    if (
        response.namespace != args.namespace
        or response.run_id != args.run_id
        or response.attempt_id != args.attempt_id
        or response.view != args.view
    ):
        raise ValueError("Mismatched trace identity or view.")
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
        if (
            size > (args.max_bytes or 65536)
            or response.offset_bytes + size > response.total_bytes
            or (response.next_cursor and not size)
        ):
            raise ValueError("Invalid trace chunk.")
    return response
