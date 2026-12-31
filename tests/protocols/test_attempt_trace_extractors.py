import json
from base64 import b64encode
from datetime import UTC, datetime
from hashlib import sha256
from typing import Literal

import pytest
from pydantic import ValidationError

from kora.conformance.capture import Capture
from kora.conformance.common import context_for
from kora.ir.json import JsonObject
from kora.models.graphs import OpaqueObject
from kora.models.team_http_worker import (
    MAX_COMPLETE_REQUEST_BYTES,
    MAX_SESSION_JSON_BYTES,
    MAX_SUMMARY_JSON_BYTES,
    MAX_TRACE_BASE64_BYTES,
    WorkerAgentCompleteRequest,
    WorkerAgentResultPayload,
    WorkerAgentSealRequest,
    WorkerAgentSealResponse,
    WorkerAttemptTrace,
)
from kora.observability.redaction import MASK
from kora.plugins.harness.attempt_trace import HarnessTrace
from kora.plugins.harness.codex.app_server_output import (
    OutputRefused,
    final_message_candidate,
)
from kora.plugins.harness.codex.app_server_rpc import Notification
from kora.plugins.harness.codex.app_server_turn import terminal_observation
from kora.plugins.runtime.docker.attempt_trace import AttachedTrace
from kora.protocols.attempt_trace import (
    DEFAULT_MAX_TRACE_BYTES,
    TRACE_VERSION,
    AttemptTrace,
    TraceWriter,
)
from tests.ir.standard_output_cases import output_input
from tests.plugins.harness.codex.test_app_server_output import (
    THREAD,
    TURN,
    item,
    terminal_frame,
    terminal_params,
)
from tests.protocols.effective_artifact_cases import prepared

_PRIVATE = "private-never-retained"
_REQUEST = "e" * 64
_BINDING: dict[str, object] = {
    "worker_id": "worker",
    "incarnation_id": "incarnation",
    "execution_domain_id": "domain",
    "dispatcher_id": "dispatcher",
    "lease_epoch": 1,
    "request_digest": _REQUEST,
}


def _item(kind: str, *, method: str = "item/completed", **data: object) -> Notification:
    return Notification(
        method,
        {"threadId": THREAD, "turnId": TURN, "item": {"type": kind, **data}},
        1000,
    )


def _pi(content: list[JsonObject], *, team: bool = False) -> JsonObject:
    message: JsonObject = {
        "role": "assistant",
        "provider": "kora-team" if team else "openai-codex",
        "api": "openai-responses" if team else "openai-codex-responses",
        "model": "gpt-5.4" if team else "gpt-6-sol",
        "content": list(content),
        "timestamp": 1000,
        "stopReason": "stop",
        "rawStopReason": "completed",
    }
    return {"type": "message_end", "message": message}


def _pi_line(event: JsonObject) -> bytes:
    return json.dumps(event, ensure_ascii=False).encode() + b"\r\n"


def _answer(text: str, *, team: bool = False) -> JsonObject:
    return _pi(
        [
            {"type": "thinking", "thinking": _PRIVATE, "signature": _PRIVATE},
            {"type": "text", "text": text},
        ],
        team=team,
    )


def test_codex_terminal_summary_captured_before_actual_json_refusal() -> None:
    capture = HarnessTrace("codex", thread_id=THREAD, turn_id=TURN)
    invalid = '  {"x": 🌲\n'
    params = terminal_params([item(invalid)])
    message = terminal_observation(params, THREAD).final_message
    assert message is not None

    capture.line(terminal_frame(params))
    with pytest.raises(OutputRefused):
        final_message_candidate(message, thread_id=THREAD, turn_id=TURN)
    trace = capture.finish()

    assert trace.summary.candidate_count == 1
    assert trace.candidates[0].text == invalid
    assert trace.candidates[0].source_bytes == len(invalid.encode())
    assert trace.turns[0].kind == "candidate"
    assert not trace.summary.gaps_detected


def test_codex_deduplicates_terminal_echo_and_excludes_private_streams() -> None:
    capture = HarnessTrace("codex", thread_id=THREAD, turn_id=TURN)
    visible = ' {"ok": true}\n'
    final = item(visible)
    events = [
        _item("reasoning", text=_PRIVATE, encryptedContent=_PRIVATE),
        _item("userMessage", content=[{"type": "text", "text": "question"}]),
        _item("agentMessage", id="m1", phase="commentary", text="progress"),
        _item("agentMessage", id="m2", phase="final_answer", text="bad!"),
        Notification(
            "item/agentMessage/delta",
            {
                "threadId": THREAD,
                "turnId": TURN,
                "itemId": final["id"],
                "delta": _PRIVATE,
            },
            None,
        ),
        _item("agentMessage", id=final["id"], phase="final_answer", text=visible),
        Notification("turn/completed", terminal_params([final]), None),
    ]

    for event in events:
        capture.codex(event)
    trace = capture.finish()

    assert [turn.text for turn in trace.turns] == [
        "question",
        "progress",
        "bad!",
        visible,
    ]
    assert [c.text for c in trace.candidates] == ["bad!", visible]
    assert [c.candidate_index for c in trace.candidates] == [0, 1]
    assert trace.turns[1].timestamp == datetime(1970, 1, 1, 0, 0, 1, tzinfo=UTC)
    assert not trace.summary.gaps_detected
    assert _PRIVATE.encode() not in trace.payload


def test_codex_tools_pair_by_id_across_interleaved_calls_and_hide_process_output() -> (
    None
):
    capture = HarnessTrace("codex", thread_id=THREAD, turn_id=TURN)
    events = [
        _item(
            "commandExecution",
            method="item/started",
            id="a",
            status="inProgress",
            command=_PRIVATE,
            env={"x": _PRIVATE},
        ),
        _item("function_call", call_id="b", name="lookup", arguments=_PRIVATE),
        _item("function_call_output", call_id="b", output="visible", is_error=False),
        _item(
            "commandExecution",
            id="a",
            status="failed",
            exitCode=2,
            aggregatedOutput=_PRIVATE,
            stderr=_PRIVATE,
        ),
        Notification("turn/completed", terminal_params([item()]), None),
    ]

    for event in events:
        capture.codex(event)
    trace = capture.finish()

    assert [t.call_id for t in trace.turns] == ["a", "b", "b", "a", None]
    assert [t.is_error for t in trace.turns] == [False, False, False, True, False]
    assert trace.turns[2].text == "visible"
    assert trace.turns[2].tool_name == "lookup"
    assert trace.turns[3].kind == "tool_result"
    assert trace.summary.tool_call_count == 2
    assert not trace.summary.gaps_detected
    assert _PRIVATE.encode() not in trace.payload


def test_foreign_and_incomplete_codex_messages_only_mark_gaps() -> None:
    capture = HarnessTrace("codex", thread_id=THREAD, turn_id=TURN)
    foreign = terminal_params([item(_PRIVATE)], thread="foreign")
    dangling = Notification(
        "item/agentMessage/delta",
        {"threadId": THREAD, "turnId": TURN, "itemId": "missing", "delta": _PRIVATE},
        None,
    )

    capture.codex(dangling)
    capture.line(terminal_frame(foreign))
    capture.line(terminal_frame(terminal_params([item(_PRIVATE)], turn="foreign")))
    capture.line(terminal_frame(terminal_params([item("ok")])))
    trace = capture.finish()

    assert trace.summary.gaps_detected
    assert [c.text for c in trace.candidates] == ["ok"]
    assert _PRIVATE.encode() not in trace.payload


def test_pi_retains_preparse_text_when_kora_rejects_schema(
    effective_capture: Capture,
) -> None:
    schema = prepared(
        output_input({"type": "object", "properties": {"count": {"type": "integer"}}})
    )
    capture = HarnessTrace("pi")
    answer = ' \n{"count": "three"}  '
    events: list[JsonObject] = [
        {"type": "session", "version": 3, "profile": _PRIVATE},
        {"type": "message_end", "message": {"role": "system", "content": _PRIVATE}},
        {"type": "message_end", "message": {"role": "user", "content": "go"}},
        {
            "type": "message_update",
            "assistantMessageEvent": {"type": "thinking_delta", "delta": _PRIVATE},
        },
        _answer(answer),
        {"type": "turn_end", "message": _answer(answer)["message"]},
        {"type": "agent_settled", "aborted": False},
    ]

    for event in events:
        capture.line(_pi_line(event))
    decision = schema.validate_json(answer.encode(), context_for(effective_capture))
    trace = capture.finish()

    assert decision.outcome == "invalid"
    assert [t.text for t in trace.turns] == ["go", answer]
    assert trace.summary.candidate_count == 1
    assert trace.candidates[0].text == answer
    assert not trace.summary.gaps_detected
    assert _PRIVATE.encode() not in trace.payload


def test_pi_tool_results_preserve_failures_without_thinking_or_arguments() -> None:
    capture = HarnessTrace("pi")
    call = _pi(
        [
            {"type": "text", "text": "checking"},
            {
                "type": "toolCall",
                "name": "read",
                "id": "call_1",
                "arguments": {"path": _PRIVATE},
            },
        ]
    )
    reply: JsonObject = {
        "type": "message_end",
        "message": {
            "role": "toolResult",
            "toolCallId": "call_1",
            "isError": True,
            "content": [
                {"type": "text", "text": "failed"},
                {"type": "image", "data": _PRIVATE},
            ],
            "details": {"stderr": _PRIVATE},
        },
    }

    capture.pi(call)
    capture.pi(reply)
    capture.pi(_answer("invalid"))
    capture.pi({"type": "agent_settled", "aborted": False})
    trace = capture.finish()

    assert [turn.kind for turn in trace.turns] == [
        "message",
        "tool_call",
        "tool_result",
        "candidate",
    ]
    assert trace.turns[1].tool_name == trace.turns[2].tool_name == "read"
    assert trace.turns[1].call_id == trace.turns[2].call_id == "call_1"
    assert trace.turns[2].is_error
    assert trace.turns[2].text == "failed"
    assert not trace.summary.gaps_detected
    assert _PRIVATE.encode() not in trace.payload


def test_pi_mismatched_profile_bad_frames_and_unmatched_calls_mark_gaps() -> None:
    capture = HarnessTrace("pi")

    capture.line(b'{"type":"message_end","type":"other"}\n')
    capture.pi(_answer(_PRIVATE, team=True))
    capture.pi(_pi([{"type": "toolCall", "id": "unfinished", "name": "read"}]))
    capture.pi({"type": "agent_settled", "aborted": False})
    trace = capture.finish()

    assert trace.summary.gaps_detected
    assert trace.summary.raw_output_availability == "unavailable"
    assert trace.summary.tool_call_count == 1
    assert _PRIVATE.encode() not in trace.payload


def test_pi_masks_credentials_split_between_visible_blocks() -> None:
    capture = HarnessTrace("pi")
    event = _pi(
        [
            {"type": "text", "text": "ghp_"},
            {"type": "thinking", "thinking": _PRIVATE},
            {"type": "text", "text": "A" * 36},
        ]
    )

    capture.pi(event)
    trace = capture.finish()

    assert trace.candidates[0].text == MASK
    assert trace.summary.masked
    assert b"ghp_" not in trace.payload


@pytest.mark.parametrize("harness", ["codex", "pi"])
def test_attach_stdio_joins_stdout_only_and_preserves_invalid_candidate(
    harness: Literal["codex", "pi"],
) -> None:
    capture = AttachedTrace(harness, thread_id=THREAD, turn_id=TURN)
    invalid = "🌲 malformed"
    if harness == "codex":
        wire = terminal_frame(terminal_params([item(invalid)]))
    else:
        wire = _pi_line(_answer(invalid, team=True)) + _pi_line(
            {"type": "agent_settled", "aborted": False}
        )
    forged = _pi_line(_answer(_PRIVATE, team=True)) + terminal_frame(
        terminal_params([item(_PRIVATE)])
    )

    for byte in wire:
        capture.feed(1, bytes([byte]))
        capture.feed(2, forged)
    trace = capture.finish()

    assert [c.text for c in trace.candidates] == [invalid]
    assert not trace.summary.gaps_detected
    assert _PRIVATE.encode() not in trace.payload


def test_attach_stdio_partial_eof_cannot_create_a_candidate() -> None:
    capture = AttachedTrace("pi")

    capture.feed(1, _pi_line(_answer(_PRIVATE, team=True))[:-2])
    trace = capture.finish()

    assert trace.summary.gaps_detected
    assert trace.summary.availability == "unavailable"
    assert _PRIVATE.encode() not in trace.payload


def test_claude_does_not_capture_pi_frames() -> None:
    capture = HarnessTrace("claude")

    capture.line(_pi_line(_answer(_PRIVATE)))
    trace = capture.finish()

    assert trace.summary.availability == "unavailable"
    assert trace.summary.raw_output_availability == "unavailable"
    assert trace.summary.turns_availability == "unavailable"
    assert trace.turns == trace.candidates == ()


def _trace(data: bytes = b"bad-json") -> AttemptTrace:
    writer = TraceWriter()
    writer.append("assistant", "candidate", [data])
    return writer.finish()


def _seal() -> WorkerAgentSealResponse:
    return WorkerAgentSealResponse(
        accepted="seal",
        attempt_id="att_one",
        request_digest=_REQUEST,
        attempt_trace_version=TRACE_VERSION,
    )


def _attachment(trace: AttemptTrace) -> dict[str, object]:
    return {
        "format_version": TRACE_VERSION,
        "digest": trace.digest,
        "payload_base64": b64encode(trace.payload).decode(),
    }


def _failure() -> WorkerAgentCompleteRequest:
    return WorkerAgentCompleteRequest.model_validate(
        {**_BINDING, "error_class": "artifact_invalid"}
    )


def test_old_worker_and_server_omit_all_negotiation_fields() -> None:
    request = WorkerAgentSealRequest.model_validate(_BINDING)
    old = WorkerAgentSealResponse(
        accepted="seal", attempt_id="att_one", request_digest=_REQUEST
    )
    failure = _failure()

    unchanged = failure.with_attempt_trace(old, _trace())

    assert request.model_dump(mode="json") == _BINDING
    assert "attempt_trace" not in old.model_dump_json()
    assert "attempt_trace" not in unchanged.model_dump_json()
    assert unchanged is failure


def test_negotiated_failure_attachment_round_trips_with_no_result() -> None:
    failure = _failure()
    trace = _trace(b"a" * DEFAULT_MAX_TRACE_BYTES)

    complete = failure.with_attempt_trace(_seal(), trace)
    wire = complete.model_dump_json()
    parsed = WorkerAgentCompleteRequest.model_validate_json(wire)

    assert parsed.result is None
    assert parsed.error_class == "artifact_invalid"
    assert parsed.attempt_trace is not None
    assert parsed.attempt_trace.decode() == trace
    assert parsed.attempt_trace_version == TRACE_VERSION
    assert len(wire.encode()) <= MAX_COMPLETE_REQUEST_BYTES
    assert parsed.attempt_trace.payload_base64 not in repr(parsed.attempt_trace)


@pytest.mark.parametrize(
    "change",
    [
        {"format_version": "attempt-trace/2"},
        {"digest": "0" * 64},
        {"payload_base64": "not-base64"},
        {"payload_base64": "a" * (MAX_TRACE_BASE64_BYTES + 1)},
        {"extra": _PRIVATE},
    ],
)
def test_attachment_rejects_malformed_or_oversized_fields(
    change: dict[str, object],
) -> None:
    altered = {**_attachment(_trace()), **change}

    with pytest.raises(ValidationError) as raised:
        WorkerAttemptTrace.model_validate(altered)

    assert _PRIVATE not in str(raised.value)


def test_rehashed_unmasked_evidence_is_refused_by_the_worker_model(
    effective_capture: Capture,
) -> None:
    trace = _trace(_PRIVATE.encode())
    unmasked = _attachment(trace)

    effective_capture.scope.admit(_PRIVATE)
    with pytest.raises(ValidationError) as raised:
        WorkerAttemptTrace.model_validate(unmasked)

    assert _PRIVATE not in str(raised.value)
    assert _failure().with_attempt_trace(_seal(), trace).attempt_trace is None


def test_invalid_format_with_correct_digest_cannot_be_attached() -> None:
    raw = b"{}"
    forged = {
        "format_version": TRACE_VERSION,
        "digest": sha256(raw).hexdigest(),
        "payload_base64": b64encode(raw).decode(),
    }

    with pytest.raises(ValidationError):
        WorkerAttemptTrace.model_validate(forged)


def test_trace_cannot_replace_outcome_or_skip_version_negotiation() -> None:
    request = {**_BINDING, "attempt_trace": _attachment(_trace())}

    with pytest.raises(ValidationError):
        WorkerAgentCompleteRequest.model_validate(
            {**request, "error_class": "artifact_invalid"}
        )
    with pytest.raises(ValidationError):
        WorkerAgentCompleteRequest.model_validate(
            {**request, "attempt_trace_version": TRACE_VERSION}
        )


def test_success_attachment_yields_to_the_actual_encoded_envelope_limit() -> None:
    payload = WorkerAgentResultPayload(
        summary=OpaqueObject({"x": "a" * (MAX_SUMMARY_JSON_BYTES - 8)}),
        session=OpaqueObject({"x": "b" * (MAX_SESSION_JSON_BYTES - 8)}),
        model="model",
        source_binding_digest="e" * 64,
    )
    success = WorkerAgentCompleteRequest.model_validate({**_BINDING, "result": payload})
    trace = _trace(b"a" * DEFAULT_MAX_TRACE_BYTES)

    large = success.with_attempt_trace(_seal(), trace)
    small = success.with_attempt_trace(_seal(), _trace())

    assert large is success
    assert small.attempt_trace is not None
    assert small.result == success.result
    assert len(small.model_dump_json().encode()) <= MAX_COMPLETE_REQUEST_BYTES
    with pytest.raises(ValidationError):
        WorkerAgentCompleteRequest.model_validate(
            {
                **success.model_dump(),
                "attempt_trace_version": TRACE_VERSION,
                "attempt_trace": _attachment(trace),
            }
        )


def test_pi_shell_result_keeps_correlation_and_never_copies_process_output() -> None:
    capture = HarnessTrace("pi")
    call = _pi([{"type": "toolCall", "name": "bash", "id": "b1"}])
    result: JsonObject = {
        "type": "message_end",
        "message": {
            "role": "toolResult",
            "toolCallId": "b1",
            "toolName": "bash",
            "isError": False,
            "content": [{"type": "text", "text": _PRIVATE}],
        },
    }

    capture.pi(call)
    capture.pi(result)
    capture.pi({"type": "agent_settled", "aborted": False})
    trace = capture.finish()

    assert trace.turns[1].call_id == "b1"
    assert trace.turns[1].text == ""
    assert _PRIVATE.encode() not in trace.payload


def test_unknown_pi_wire_version_stops_capture() -> None:
    capture = HarnessTrace("pi")

    capture.pi({"type": "session", "version": 4})
    capture.pi(_answer(_PRIVATE))
    trace = capture.finish()

    assert trace.summary.gaps_detected
    assert trace.summary.availability == "unavailable"
    assert _PRIVATE.encode() not in trace.payload


def test_changed_terminal_summary_keeps_actual_parse_input_and_marks_gap() -> None:
    capture = HarnessTrace("codex", thread_id=THREAD, turn_id=TURN)
    final = item("malformed final candidate")
    earlier = _item("agentMessage", id=final["id"], text="earlier candidate")

    capture.codex(earlier)
    capture.line(terminal_frame(terminal_params([final])))
    trace = capture.finish()

    assert trace.summary.gaps_detected
    assert [c.text for c in trace.candidates] == [
        "earlier candidate",
        "malformed final candidate",
    ]


def test_claude_tool_times_and_raw_output_exclude_reasoning_and_shell_data() -> None:
    capture = HarnessTrace("claude")
    start = "2026-12-21T10:23:04.563Z"
    end = "2026-12-21T10:23:05.000Z"
    answer = ' { "review" : true } '
    events = [
        {
            "type": "assistant",
            "timestamp": start,
            "message": {
                "content": [
                    {"type": "thinking", "thinking": _PRIVATE},
                    {"type": "text", "text": "checking"},
                    {
                        "type": "tool_use",
                        "id": "exec",
                        "name": "Bash",
                        "input": {"command": _PRIVATE},
                    },
                ]
            },
        },
        {
            "type": "user",
            "timestamp": end,
            "message": {
                "content": [
                    {"type": "tool_result", "tool_use_id": "exec", "content": _PRIVATE},
                ]
            },
        },
        {"type": "result", "structured_output": {"review": True}, "result": answer},
    ]

    for event in events:
        capture.line(json.dumps(event).encode() + b"\n")
    trace = capture.finish()

    assert [turn.kind for turn in trace.turns] == [
        "message",
        "tool_call",
        "tool_result",
        "candidate",
    ]
    assert trace.turns[1].timestamp == datetime.fromisoformat(start)
    assert trace.turns[2].timestamp == datetime.fromisoformat(end)
    assert trace.turns[2].text == ""
    assert trace.turns[1].call_id == trace.turns[2].call_id == "exec"
    assert trace.candidates[0].text == answer
    assert _PRIVATE.encode() not in trace.payload
    assert not trace.summary.gaps_detected


@pytest.mark.parametrize(
    ("completion", "expected_failed"),
    [
        ({"status": "completed", "result": {"content": [{"text": _PRIVATE}]}}, False),
        ({"status": "completed", "result": {"isError": True}}, True),
        ({"status": "failed", "error": {"message": _PRIVATE}}, True),
    ],
)
def test_codex_captures_plugin_tool_call_without_gap(
    completion: dict[str, object], expected_failed: bool
) -> None:
    capture = HarnessTrace("codex", thread_id=THREAD, turn_id=TURN)
    answer = '{"ok": true}'
    final = item(answer)
    events = [
        _item(
            "pluginToolCall",
            method="item/started",
            id="plug_1",
            pluginId="extra@local",
            server="owner",
            tool="echo",
            arguments={"secret": _PRIVATE},
        ),
        Notification(
            "item/completed",
            {
                "threadId": THREAD,
                "turnId": TURN,
                "item": {
                    "type": "pluginToolCall",
                    "id": "plug_1",
                    "pluginId": "extra@local",
                    "server": "owner",
                    "tool": "echo",
                    **completion,
                },
            },
            1000,
        ),
        _item("agentMessage", id=final["id"], phase="final_answer", text=answer),
        Notification("turn/completed", terminal_params([final]), 1001),
    ]

    for event in events:
        capture.codex(event)
    trace = capture.finish()

    assert [turn.kind for turn in trace.turns] == [
        "tool_call",
        "tool_result",
        "candidate",
    ]
    assert trace.turns[0].tool_name == trace.turns[1].tool_name == "echo"
    assert trace.turns[0].call_id == trace.turns[1].call_id == "plug_1"
    assert trace.turns[1].is_error is expected_failed
    assert trace.summary.tool_call_count == 1
    assert trace.summary.candidate_count == 1
    assert not trace.summary.gaps_detected
    assert trace.candidates[0].text == answer
    assert _PRIVATE.encode() not in trace.payload
