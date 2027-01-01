import asyncio
import json

import pytest

from kora.ir.cost import MAX_TOKEN
from kora.ir.json import JsonObject, JsonValue
from kora.ir.node import ErrorClass
from kora.ir.structured_json import MAX_JSON_BYTES
from kora.plugins.harness.codex.personal import FRAME_BYTES, PersonalTurnError
from kora.plugins.harness.codex.personal_result import (
    CodexUsageSink,
    PersonalResultError,
    PersonalUsageSink,
)
from kora.plugins.harness.pi.personal_stream import read_pi_turn, read_team_turn
from kora.plugins.harness.pi.staged import PI_SUITE_VERSION

_PRIVATE = "private-fixture"
_USAGE: JsonObject = {
    "input": 7,
    "output": 11,
    "cacheRead": 13,
    "cacheWrite": 3,
    "reasoning": 5,
    "totalTokens": 34,
    "cost": {"total": 123.45},
}


class _Sink(PersonalUsageSink):
    message = "pi-chatgpt-turn"

    def __init__(self) -> None:
        super().__init__()
        self.observed = asyncio.Event()
        self.emissions = 0

    def emit(self, kind: str, data: JsonObject) -> None:
        super().emit(kind, data)
        self.emissions += 1
        self.observed.set()


class _TeamSink(CodexUsageSink):
    billing = "api_key"
    message = "pi-team-turn"


def _events(
    identity: JsonObject | None = None, /, **changes: JsonValue
) -> list[JsonObject]:
    system: JsonObject = {
        "role": "system",
        "content": "",
        "sections": {"prompt": _PRIVATE},
        "toolsAdded": [
            {"name": name, "description": _PRIVATE, "parameters": {}}
            for name in ("read", "write", "edit", "bash")
        ],
    }
    user: JsonObject = {"role": "user", "content": [{"type": "text", "text": "go"}]}
    start: JsonObject = {
        "role": "assistant",
        "api": "openai-codex-responses",
        "provider": "openai-codex",
        "model": "gpt-6-sol",
        **(identity or {}),
        "stopReason": "pending",
        "content": [],
    }
    final: JsonObject = {
        **start,
        "stopReason": "stop",
        "rawStopReason": "completed",
        "usage": _USAGE,
        "content": [
            {"type": "thinking", "thinking": _PRIVATE},
            {"type": "text", "text": '{"answer":'},
            {"type": "text", "text": '"a\u2028b\u2029c"}'},
        ],
        **changes,
    }
    content = final["content"]
    assert isinstance(content, list)
    updates: list[JsonObject] = []
    for index, block in enumerate(content):
        assert isinstance(block, dict)
        kind = block["type"]
        assert isinstance(kind, str)
        value = block.get(kind)
        for phase in ("start", "delta", "end"):
            update: JsonObject = {"type": f"{kind}_{phase}", "contentIndex": index}
            if phase == "delta":
                update["delta"] = value
            if phase == "end":
                update["content"] = value
            updates.append(
                {
                    "type": "message_update",
                    "usage": {
                        key: 0 for key in _USAGE if key not in ("cost", "reasoning")
                    },
                    "assistantMessageEvent": update,
                }
            )
    return [
        {"type": "session", "version": 3, "id": _PRIVATE},
        {"type": "agent_start"},
        {"type": "turn_start"},
        {"type": "message_start", "message": system},
        {"type": "message_end", "message": system},
        {"type": "message_start", "message": user},
        {"type": "message_end", "message": user},
        {"type": "message_start", "message": start},
        *updates,
        {"type": "message_end", "message": final},
        {"type": "turn_end", "message": final, "toolResults": []},
        {"type": "agent_end", "messages": [system, user, final], "willRetry": False},
        {"type": "agent_settled", "aborted": False},
    ]


def _wire(events: list[JsonObject]) -> bytes:
    return b"".join(
        json.dumps(event, ensure_ascii=False).encode() + b"\r\n" for event in events
    )


def _reader(data: bytes, *, limit: int = FRAME_BYTES) -> asyncio.StreamReader:
    reader = asyncio.StreamReader(limit=limit)
    reader.feed_data(data)
    reader.feed_eof()
    return reader


@pytest.mark.asyncio
async def test_settled_answer_and_subscription_use_only_final_message() -> None:
    sink = _Sink()
    events = _events()
    reader = _reader(_wire(events))

    result = await read_pi_turn(reader, sink)

    assert result.harness == "pi"
    assert result.installed_version == PI_SUITE_VERSION
    assert result.stop_reason == result.terminal_reason == "completed"
    assert result.turns == 1
    assert result.session_id is None
    assert result.output is not None
    assert result.output.source == "result_text"
    assert result.output.value == {"answer": "a\u2028b\u2029c"}
    assert _PRIVATE not in result.model_dump_json()
    assert result.usage == sink.ledger.rows()
    assert sink.emissions == 1
    (row,) = result.usage
    assert row.model == "gpt-6-sol"
    assert row.billing_class == result.billing_class == "subscription"
    assert row.reported_usd is None
    assert (row.input_tokens, row.cached_input_tokens, row.cache_creation_tokens) == (
        7,
        13,
        3,
    )
    assert (row.output_tokens, row.reasoning_tokens) == (11, 5)
    assert len(row.known_token_fields) == 5
    assert result.usage_coverage.completeness == "complete"


@pytest.mark.asyncio
async def test_missing_reasoning_and_placeholder_usage_stay_unknown() -> None:
    partial = {key: value for key, value in _USAGE.items() if key != "reasoning"}
    empty: JsonObject = dict.fromkeys(partial, 0)

    known = await read_pi_turn(_reader(_wire(_events(usage=partial))), _Sink())
    missing = await read_pi_turn(_reader(_wire(_events(usage=empty))), _Sink())

    (row,) = known.usage
    assert "reasoning_tokens" not in row.known_token_fields
    assert row.output_tokens == 11
    assert known.usage_coverage.completeness == "partial"
    assert missing.usage == ()
    assert missing.usage_coverage.completeness == "unavailable"
    assert missing.usage_coverage.observation_gap


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["", "[]", '{"x":1,"x":2}', '{"x":NaN}', "prefix {}"])
async def test_invalid_output_preserves_usage(text: str) -> None:
    sink = _Sink()
    reader = _reader(_wire(_events(content=[{"type": "text", "text": text}])))

    with pytest.raises(PersonalResultError) as caught:
        await read_pi_turn(reader, sink)

    assert caught.value.error_class == ErrorClass.ARTIFACT_INVALID
    assert caught.value.__context__ is None
    assert sink.emissions == 1
    assert sink.ledger.rows()[0].input_tokens == 7


@pytest.mark.asyncio
async def test_output_byte_limit_applies_before_canonicalization() -> None:
    text = "{}" + " " * MAX_JSON_BYTES
    reader = _reader(_wire(_events(content=[{"type": "text", "text": text}])))
    sink = _Sink()

    with pytest.raises(PersonalResultError):
        await read_pi_turn(reader, sink)

    assert sink.emissions == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changes",
    [
        {"model": "other"},
        {"responseModel": ""},
        {"provider": "openai"},
        {"api": "openai-responses"},
        {"stopReason": "error", "errorMessage": _PRIVATE},
        {"stopReason": "aborted"},
        {"stopReason": "length"},
        {"rawStopReason": "incomplete"},
        {"content": [{"type": "toolCall", "name": _PRIVATE}]},
        {"content": [{"type": "text", "text": 1}]},
    ],
)
async def test_refuses_unsafe_or_unsuccessful_assistant(changes: JsonObject) -> None:
    reader = _reader(_wire(_events(**changes)))

    with pytest.raises(PersonalTurnError) as caught:
        await read_pi_turn(reader, _Sink())

    assert str(caught.value) == "pi_invalid_stream"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("index", "changes"),
    [
        (0, {"version": 3.0}),
        (3, {"message": {"role": "system", "content": "", "toolsAdded": ["read"]}}),
        (5, {"message": {"role": "toolResult"}}),
        (7, {"message": {"role": "assistant", "stopReason": "pending"}}),
        (8, {"type": "auto_retry_start"}),
        (8, {"type": "tool_execution_start"}),
        (8, {"assistantMessageEvent": {"type": "toolcall_start", "contentIndex": 0}}),
        (8, {"assistantMessageEvent": {"type": "error", "error": _PRIVATE}}),
        (-4, {"type": "message_start"}),
        (-3, {"toolResults": [{"role": "toolResult"}]}),
        (-3, {"message": {"role": "assistant"}}),
        (-2, {"willRetry": True}),
        (-2, {"messages": []}),
        (-1, {"aborted": True}),
        (-1, {"aborted": 0}),
    ],
)
async def test_refuses_conflicting_events(index: int, changes: JsonObject) -> None:
    events = _events()
    events[index].update(changes)
    reader = _reader(_wire(events))

    with pytest.raises(PersonalTurnError) as caught:
        await read_pi_turn(reader, _Sink())

    assert str(caught.value) == "pi_invalid_stream"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changes",
    [
        {"totalTokens": 39},
        {"reasoning": 12},
        {"input": True, "totalTokens": 28},
        {"cacheWrite": -1, "totalTokens": 30},
        {"cacheRead": 13.0},
        {"input": MAX_TOKEN + 1, "totalTokens": MAX_TOKEN + 28},
        {"output": None},
    ],
)
async def test_untrusted_usage_never_reaches_ledger(changes: JsonObject) -> None:
    sink = _Sink()
    reader = _reader(_wire(_events(usage=_USAGE | changes)))

    with pytest.raises(PersonalTurnError):
        await read_pi_turn(reader, sink)

    assert sink.emissions == 0
    assert sink.ledger.rows() == ()


@pytest.mark.asyncio
async def test_strict_framing_sequence_and_limits() -> None:
    events = _events()
    data = _wire(events)
    invalid = [
        b"",
        data[:-1],
        data + b"\n",
        data + data,
        _wire(events[:-1]),
        _wire(events[:10] + events[7:]),
        data.replace(b'"input": 7', b'"input": 1, "input": 7'),
        data.replace(b'"version": 3', b'"version": NaN'),
        data.replace(b"private-fixture", b"\xff"),
        b" " * FRAME_BYTES + data,
    ]

    for payload in invalid:
        with pytest.raises(PersonalTurnError) as caught:
            await read_pi_turn(_reader(payload, limit=FRAME_BYTES * 2), _Sink())

        assert str(caught.value) == "pi_invalid_stream"
        assert caught.value.__context__ is None


@pytest.mark.asyncio
@pytest.mark.parametrize(("count", "padding"), [(16_384, 0), (16, 1 << 20)])
async def test_update_stream_is_bounded(count: int, padding: int) -> None:
    events = _events()
    update = b" " * padding + _wire(events[9:10])
    reader = _reader(_wire(events[:9]) + update * count + _wire(events[10:]))
    sink = _Sink()

    with pytest.raises(PersonalTurnError) as caught:
        await read_pi_turn(reader, sink)

    assert str(caught.value) == "pi_invalid_stream"
    assert sink.emissions == 0


@pytest.mark.asyncio
async def test_read_error_does_not_leak_details() -> None:
    reader = asyncio.StreamReader()
    reader.set_exception(OSError(_PRIVATE))

    with pytest.raises(PersonalTurnError) as caught:
        await read_pi_turn(reader, _Sink())

    assert str(caught.value) == "pi_invalid_stream"
    assert caught.value.__context__ is None


@pytest.mark.asyncio
async def test_cancellation_waiting_for_eof_preserves_observation() -> None:
    sink = _Sink()
    reader = asyncio.StreamReader()
    reader.feed_data(_wire(_events()))
    task = asyncio.create_task(read_pi_turn(reader, sink))

    async with asyncio.timeout(5):
        await sink.observed.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    coverage = sink.ledger.coverage(result_seen=False)

    assert sink.emissions == 1
    assert coverage.completeness == "partial"


@pytest.mark.asyncio
async def test_pi_reports_model_from_personal_response() -> None:
    data = _wire(_events(responseModel="new-model")).replace(
        b"gpt-6-sol", b"owner-model"
    )
    reader = _reader(data)

    result = await read_pi_turn(reader, _Sink())

    assert result.usage[0].model == "new-model"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("provider", "api", "model"),
    [
        ("anthropic", "anthropic-messages", "claude-sonnet-5-5"),
        ("openai", "openai-responses", "gpt-5.4"),
    ],
)
async def test_personal_pi_accepts_the_selected_provider(
    provider: str, api: str, model: str
) -> None:
    identity: JsonObject = {"provider": provider, "api": api, "model": model}
    reader = _reader(_wire(_events(identity)))

    result = await read_pi_turn(reader, _Sink())

    assert result.usage[0].model == model
    assert result.billing_class == "subscription"


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["provider", "api"])
@pytest.mark.parametrize("value", ["", "bad\nidentifier", None, 1])
async def test_personal_pi_refuses_invalid_identifiers(
    field: str, value: JsonValue
) -> None:
    sink = _Sink()
    reader = _reader(_wire(_events({field: value})))

    with pytest.raises(PersonalTurnError, match="pi_invalid_stream"):
        await read_pi_turn(reader, sink)

    assert sink.emissions == 0


@pytest.mark.asyncio
async def test_personal_pi_refuses_the_team_provider_before_usage() -> None:
    identity: JsonObject = {
        "provider": "kora-team",
        "api": "openai-responses",
        "model": "gpt-5.4",
    }
    reader = _reader(_wire(_events(identity)))
    sink = _Sink()

    with pytest.raises(PersonalTurnError, match="pi_invalid_stream"):
        await read_pi_turn(reader, sink)

    assert sink.emissions == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["provider", "api", "model", "responseModel"])
async def test_team_pi_requires_the_pinned_identity(field: str) -> None:
    identity: JsonObject = {
        "provider": "kora-team",
        "api": "openai-responses",
        "model": "gpt-5.4",
        "responseModel": "gpt-5.4",
    }
    valid = _events(identity)
    invalid = _events({**identity, field: "other"})
    for events in (valid, invalid):
        system = events[3]["message"]
        assert isinstance(system, dict)
        system["toolsAdded"] = []
    sink = _TeamSink()

    result = await read_team_turn(_reader(_wire(valid)), _TeamSink())
    with pytest.raises(PersonalTurnError, match="pi_invalid_stream"):
        await read_team_turn(_reader(_wire(invalid)), sink)

    assert result.usage[0].model == "gpt-5.4"
    assert sink.ledger.rows() == ()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("response", "emissions"), [("actual-model", 2), ("gpt-6-sol", 1)]
)
async def test_final_response_model_with_unchanged_usage(
    response: str, emissions: int
) -> None:
    events = _events(responseModel=response)
    events[-5]["usage"] = _USAGE
    reader = _reader(_wire(events))
    sink = _Sink()

    result = await read_pi_turn(reader, sink)

    (row,) = result.usage
    assert row.model == sink.model == response
    assert (row.input_tokens, row.output_tokens) == (7, 11)
    assert sink.emissions == emissions


@pytest.mark.asyncio
@pytest.mark.parametrize("declare_empty", [False, True])
async def test_one_tool_free_turn_requires_a_matching_subscription(
    declare_empty: bool,
) -> None:
    events = _events()
    system = events[3]["message"]
    assert isinstance(system, dict)
    if declare_empty:
        system["toolsAdded"] = []
    else:
        del system["toolsAdded"]
    reader = _reader(_wire(events))
    sink = _Sink()

    answer = await read_pi_turn(reader, sink, restricted_model="gpt-6-sol")

    assert answer.turns == 1
    assert sink.tools_disabled


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "violation",
    [
        "tools",
        "no_system",
        "extra_turn",
        "provider",
        "api",
        "model",
        "start_model",
        "response_model",
        "team",
        "mcp",
        "incomplete",
    ],
)
async def test_unverified_turn_never_attests_tool_isolation(violation: str) -> None:
    identity: JsonObject = {}
    if violation in ("provider", "api", "model"):
        identity[violation] = "different"
    changes: JsonObject = {}
    if violation == "response_model":
        changes["responseModel"] = "different"
    events = _events(identity, **changes)
    system = events[3]["message"]
    assistant = events[7]["message"]
    assert isinstance(system, dict)
    assert isinstance(assistant, dict)
    if violation != "tools":
        del system["toolsAdded"]
    if violation == "start_model":
        assistant["responseModel"] = "different"
    if violation == "no_system":
        del events[3:5]
    if violation == "extra_turn":
        events[-2:-2] = events[2:-2]
    if violation == "incomplete":
        events.pop()
    reader = _reader(_wire(events))
    sink = _Sink()

    with pytest.raises(PersonalTurnError):
        await read_pi_turn(
            reader,
            sink,
            restricted_model="gpt-6-sol",
            team=violation == "team",
            mcp=violation == "mcp",
        )

    assert not sink.tools_disabled
