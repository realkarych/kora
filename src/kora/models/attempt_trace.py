from typing import Annotated, Literal, Self

from pydantic import Field, JsonValue, StrictInt, model_validator

from kora.ir.validation_diagnosis import ValidationDiagnosis as ValidationDiagnosis
from kora.models.errors import WireRecord
from kora.models.run_events import AttemptIdentity, EventNodePath, RunIdentity

TraceSection = Literal["prompt", "validation", "raw_output", "turns"]
TraceView = Literal["outline", "prompt", "validation", "raw_output", "turns"]
RequestState = Literal["prepared", "dispatched", "unknown"]
Retained = Literal["present", "truncated", "masked"]
TraceDigest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class AttemptTraceQuery(WireRecord):
    view: TraceView = "outline"
    cursor: Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,256}$")] | None = None
    limit: Annotated[StrictInt, Field(ge=1, le=50)] = 20
    max_bytes: Annotated[StrictInt, Field(ge=1024, le=262144)] = 65536

    @model_validator(mode="after")
    def options_for_view(self) -> Self:
        if self.cursor is not None and self.view not in (
            "prompt",
            "raw_output",
            "turns",
        ):
            raise ValueError("This section does not support a cursor.")
        if "limit" in self.model_fields_set and self.view != "turns":
            raise ValueError("Only turns support a limit.")
        return self


class _AttemptIdentity(WireRecord):
    namespace: str
    run_id: RunIdentity
    attempt_id: AttemptIdentity
    node_path: EventNodePath
    node_kind: str
    attempt_number: int
    subgraph_attempt: int
    status: Literal["queued", "running", "succeeded", "failed", "cancelled"]
    error_class: str | None


class AttemptTraceHeader(_AttemptIdentity):
    view: TraceView


class SectionStatus(WireRecord):
    availability: Literal[
        "present", "truncated", "masked", "unavailable", "expired", "missing"
    ]
    source_bytes: int | None = None
    retained_bytes: int | None = None
    digest: TraceDigest | None = None


class TraceSpanSummary(WireRecord):
    span_id: str
    parent_span_id: str | None
    kind: Literal["attempt", "request_prepare", "model_turn", "tool_call", "validation"]
    name: Annotated[str, Field(min_length=1, max_length=256)]
    status: Literal["ok", "error", "cancelled", "unknown"]
    started_at: str | None
    ended_at: str | None
    duration_ms: int | None


class AttemptTraceOutlineResponse(_AttemptIdentity):
    view: Literal["outline"] = "outline"
    request_state: Literal["prepared", "dispatched", "unknown", "unavailable"]
    harness: str | None
    model: str | None
    instruction_digest: TraceDigest | None
    schema_digest: TraceDigest | None
    harness_wrapper_note: str | None
    sections: dict[TraceSection, SectionStatus]
    validation_diagnosis: ValidationDiagnosis | None
    spans: list[TraceSpanSummary]
    turn_count: int | None
    tool_call_count: int | None
    next_recommended_view: TraceSection | None


class AttemptTracePromptResponse(_AttemptIdentity):
    view: Literal["prompt"] = "prompt"
    request_state: RequestState
    render_profile: str
    instruction_digest: TraceDigest | None
    schema_digest: TraceDigest | None
    harness_wrapper_note: str | None
    prompt_chunk: str = Field(repr=False)
    offset_bytes: int
    total_bytes: int
    truncated: bool
    next_cursor: str | None
    resolved_inputs: JsonValue | None = Field(repr=False)
    resolved_inputs_truncated: bool


class AttemptTraceValidationResponse(_AttemptIdentity):
    view: Literal["validation"] = "validation"
    diagnosis: ValidationDiagnosis | None
    candidate_index: int | None
    schema_digest: TraceDigest | None


class AttemptTraceRawOutputResponse(_AttemptIdentity):
    view: Literal["raw_output"] = "raw_output"
    availability: Retained
    candidate_index: int
    content_chunk: str = Field(repr=False)
    offset_bytes: int
    total_bytes: int
    truncated: bool
    masked: bool
    next_cursor: str | None


class TraceTurnItem(WireRecord):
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


class AttemptTraceTurnsResponse(_AttemptIdentity):
    view: Literal["turns"] = "turns"
    availability: Retained
    turns: list[TraceTurnItem]
    next_cursor: str | None
    truncated: bool


AttemptTraceResponse = Annotated[
    AttemptTraceOutlineResponse
    | AttemptTracePromptResponse
    | AttemptTraceValidationResponse
    | AttemptTraceRawOutputResponse
    | AttemptTraceTurnsResponse,
    Field(discriminator="view"),
]
