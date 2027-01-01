import asyncio
import json

import pytest

from kora.ir.cost import MAX_TOKEN
from kora.ir.json import JsonObject, JsonValue
from kora.ir.structured_json import MAX_JSON_BYTES
from kora.plugins.harness.codex.personal import FRAME_BYTES, PersonalTurnError
from kora.plugins.harness.codex.personal_result import PersonalResultError
from kora.plugins.harness.pi.personal import PiUsageSink
from kora.plugins.harness.pi.personal_stream import read_pi_turn, read_team_turn

_ZERO: JsonObject = dict.fromkeys(
    ("input", "output", "cacheRead", "cacheWrite", "totalTokens"), 0
)
_USAGE: JsonObject = {
    "input": 5,
    "output": 4,
    "reasoning": 2,
    "cacheRead": 3,
    "cacheWrite": 1,
    "totalTokens": 13,
}
_MCP = "mcp__fixture__read"


def _events(
    turns: int = 2,
    *,
    answer: str = '{"ok":true}',
    first: JsonObject = _USAGE,
    mcp: bool = False,
    codemode: bool = False,
    image: bool = True,
    prompt: str = "private",
) -> list[JsonObject]:
    events: list[JsonObject] = []
    messages: list[JsonValue] = []

    def send(kind: str, **fields: JsonValue) -> None:
        events.append({"type": kind, **fields})

    def pair(message: JsonObject) -> None:
        send("message_start", message=message)
        send("message_end", message=message)
        messages.append(message)

    def update(
        kind: str, index: int, usage: JsonObject = _ZERO, **fields: JsonValue
    ) -> None:
        send(
            "message_update",
            usage=usage,
            assistantMessageEvent={"type": kind, "contentIndex": index, **fields},
        )

    send("session", version=3)
    send("agent_start")
    for i in range(turns):
        send("turn_start")
        if i == 0 or mcp and i == 1:
            names = ["read", "bash", "write", "edit"] if i == 0 else [_MCP]
            if mcp and i == 0:
                names.append("tool_search")
            if codemode:
                names.append("codemode")
            pair(
                {
                    "role": "system",
                    "content": "",
                    "sections": {},
                    "toolsAdded": [
                        {"name": name, "description": "private", "parameters": {}}
                        for name in names
                    ],
                }
            )
        if i == 0:
            content: list[JsonValue] = [{"type": "text", "text": prompt}]
            if image:
                content.append(
                    {"type": "image", "mimeType": "image/png", "data": "YQ=="}
                )
            pair({"role": "user", "content": content})
        usage = first if i == 0 else _USAGE
        tools = ["bash", "read"] if i < turns - 1 else []
        if mcp and tools:
            tools = ["tool_search" if i == 0 else _MCP]
        if codemode and tools:
            tools = ["codemode"]
        calls: list[JsonObject] = [
            {
                "type": "toolCall",
                "id": f"call_{i}_{k}",
                "name": name,
                "arguments": {"n": 1},
            }
            for k, name in enumerate(tools)
        ]
        assistant: JsonObject = {
            "role": "assistant",
            "provider": "openai-codex",
            "api": "openai-codex-responses",
            "model": "gpt-6-sol",
            "responseId": f"resp_{i}",
        }
        pending: JsonObject = (
            {**calls[0], "arguments": {}}
            if calls
            else {"type": "thinking", "thinking": ""}
        )
        send(
            "message_start",
            message={
                **assistant,
                "stopReason": "pending",
                "content": [pending],
                "usage": _ZERO,
            },
        )
        blocks: list[JsonValue] = []
        for k, call in enumerate(calls):
            update("toolcall_start", k, id=call["id"], toolName=call["name"])
            update("toolcall_delta", k, delta='{"n":1}')
            update(
                "toolcall_end",
                k,
                usage if k == len(calls) - 1 else _ZERO,
                toolCall=call,
            )
            blocks.append(call)
        if not calls:
            update("thinking_start", 0)
            update("thinking_delta", 0, delta="private")
            update("thinking_delta", 0, delta="\n\n")
            update("thinking_end", 0, content="private")
            update("text_start", 1)
            update("text_delta", 1, usage, delta=answer)
            update("text_end", 1, usage, content=answer)
            blocks.extend(
                [
                    {"type": "thinking", "thinking": "private"},
                    {"type": "text", "text": answer, "textSignature": "private"},
                ]
            )
        final: JsonObject = {
            **assistant,
            "content": blocks,
            "usage": usage,
            "stopReason": "toolUse" if calls else "stop",
            "rawStopReason": "completed",
        }
        send("message_end", message=final)
        messages.append(final)
        results: list[JsonValue] = []
        for call in calls:
            send(
                "tool_execution_start",
                toolCallId=call["id"],
                toolName=call["name"],
                args=call["arguments"],
            )
        for call in reversed(calls):
            key: JsonObject = {"toolCallId": call["id"], "toolName": call["name"]}
            if call["name"] == "bash":
                send(
                    "tool_execution_update",
                    **key,
                    args=call["arguments"],
                    partialResult={"content": []},
                )
            result: JsonObject = {"content": [{"type": "text", "text": "private"}]}
            if call["name"] == "codemode":
                child: JsonObject = {
                    "toolCallId": f"{call['id']}/1",
                    "parentToolCallId": call["id"],
                    "toolName": _MCP,
                }
                send("tool_execution_start", **child, args={})
                send(
                    "tool_execution_end", **child, result={"content": []}, isError=False
                )
                result["details"] = {
                    "calls": [{"id": child["toolCallId"], "name": _MCP, "status": "ok"}]
                }
            failed = call["name"] == "bash"
            send("tool_execution_end", **key, result=result, isError=failed)
            results.insert(
                0, {"role": "toolResult", **key, **result, "isError": failed}
            )
        for item in results:
            assert isinstance(item, dict)
            pair(item)
        send("turn_end", message=final, toolResults=results)
    send("agent_end", messages=messages, willRetry=False)
    send("agent_settled", aborted=False)
    return events


def _wire(events: list[JsonObject]) -> bytes:
    return b"".join(json.dumps(event).encode() + b"\n" for event in events)


def coding_wire(
    *, image: bool = True, answer: str = '{"ok":true}', prompt: str = "private"
) -> bytes:
    return _wire(_events(image=image, answer=answer, prompt=prompt))


def _reader(data: bytes) -> asyncio.StreamReader:
    reader = asyncio.StreamReader(limit=FRAME_BYTES)
    reader.feed_data(data)
    reader.feed_eof()
    return reader


@pytest.mark.asyncio
@pytest.mark.parametrize("mcp", [False, True])
async def test_parallel_or_deferred_tools_and_fenced_final_json(*, mcp: bool) -> None:
    sink = PiUsageSink()
    data = _wire(_events(3, answer='```json\n{"ok":true}\n```', mcp=mcp))

    result = await read_pi_turn(_reader(data), sink, mcp=mcp, images=1)

    assert result.output is not None
    assert result.output.value == {"ok": True}
    assert "private" not in result.model_dump_json()
    assert result.turns == 3
    assert result.usage == sink.ledger.rows()
    (row,) = result.usage
    assert row.billing_class == "subscription"
    assert row.model == "gpt-6-sol"
    assert row.observation_sequence == 3
    assert (row.input_tokens, row.output_tokens, row.reasoning_tokens) == (15, 12, 6)
    assert (row.cached_input_tokens, row.cache_creation_tokens) == (9, 3)
    assert result.usage_coverage.completeness == "complete"


@pytest.mark.asyncio
async def test_partial_and_missing_usage_remain_visible() -> None:
    partial = {key: value for key, value in _USAGE.items() if key != "reasoning"}

    known = await read_pi_turn(
        _reader(_wire(_events(first=partial))), PiUsageSink(), mcp=False, images=1
    )
    gap = await read_pi_turn(
        _reader(_wire(_events(first=_ZERO))), PiUsageSink(), mcp=False, images=1
    )

    assert known.usage[0].input_tokens == 10
    assert known.usage[0].reasoning_tokens == 2
    assert "reasoning_tokens" not in known.usage[0].known_token_fields
    assert known.usage_coverage.completeness == "partial"
    assert gap.usage[0].input_tokens == 5
    assert gap.usage_coverage.observation_gap
    assert gap.usage_coverage.completeness == "partial"


@pytest.mark.asyncio
async def test_coding_stream_is_refused_by_other_modes() -> None:
    data = _wire(_events(3, mcp=True))

    with pytest.raises(PersonalTurnError):
        await read_pi_turn(_reader(data), PiUsageSink(), mcp=False, images=1)
    with pytest.raises(PersonalTurnError):
        await read_pi_turn(_reader(data), PiUsageSink(), mcp=True, images=0)
    with pytest.raises(PersonalTurnError):
        await read_pi_turn(_reader(data), PiUsageSink())
    with pytest.raises(PersonalTurnError):
        await read_team_turn(_reader(data), PiUsageSink())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer",
    [
        "prefix {}",
        "```json\n{}\n``` extra",
        "[]",
        '{"k":0,"k":1}',
        "{} " + " " * MAX_JSON_BYTES,
    ],
    ids=["prose", "suffix", "array", "duplicate", "size"],
)
async def test_invalid_final_output_retains_cost(answer: str) -> None:
    sink = PiUsageSink()
    data = _wire(_events(answer=answer))

    with pytest.raises(PersonalResultError):
        await read_pi_turn(_reader(data), sink, mcp=False, images=1)

    assert sink.ledger.rows()[0].input_tokens == 10


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("before", "after"),
    [
        ('"version": 3', '"version": 3.0'),
        ('"version": 3', '"version": 3, "version": 3'),
        ('"read"', '"other"'),
        ('"YQ=="', '"!"'),
        ('"openai-codex"', '"kora-team"'),
        ('"openai-codex-responses"', '"openai-responses"'),
        ('"gpt-6-sol"', '"gpt-5.4"'),
        ('"resp_0"', '"wrong"'),
        ('"contentIndex": 0', '"contentIndex": false'),
        ('"toolcall_delta"', '"toolcall_start"'),
        ('"toolcall_end"', '"text_end"'),
        ('"n": 1', '"n": true'),
        ('"tool_execution_start"', '"tool_execution_end"'),
        ('"toolCallId": "call_0_0"', '"toolCallId": "call_0_1"'),
        ('"tool_execution_update"', '"auto_retry_start"'),
        ('"isError": false', '"isError": 0'),
        ('"role": "toolResult"', '"role": "user"'),
        ('"turn_end"', '"agent_end"'),
        ('"willRetry": false', '"willRetry": true'),
        ('"aborted": false', '"aborted": 0'),
        ('"totalTokens": 13', '"totalTokens": 12'),
        ('"input": 5', '"input": 5.0'),
    ],
)
async def test_refuses_corrupt_stream(before: str, after: str) -> None:
    data = _wire(_events())
    changed = data.replace(before.encode(), after.encode(), 1)

    with pytest.raises(PersonalTurnError) as caught:
        await read_pi_turn(_reader(changed), PiUsageSink(), mcp=False, images=1)

    assert changed != data
    assert caught.value.args == ("pi_invalid_stream",)
    assert caught.value.__context__ is None


@pytest.mark.asyncio
async def test_failed_truncated_or_replayed_turns_keep_last_observed_counts() -> None:
    data = _wire(_events(3))
    bad = [
        data.replace(b'"stopReason": "stop"', b'"stopReason": "error"', 1),
        data[: data.rindex(b'{"type": "message_end", "message": {"role": "assistant"')],
        data[:-1],
        data + b"\n",
    ]
    cases = [(payload, 15) for payload in bad]
    cases.extend(
        [
            (data.replace(b"resp_2", b"resp_0"), 10),
            (data.replace(b"call_1_0", b"call_0_0"), 5),
        ]
    )

    for payload, expected in cases:
        sink = PiUsageSink()

        with pytest.raises(PersonalTurnError):
            await read_pi_turn(_reader(payload), sink, mcp=False, images=1)

        assert sink.ledger.rows()[0].input_tokens == expected
        assert sink.ledger.coverage(result_seen=False).completeness == "partial"


@pytest.mark.asyncio
async def test_cumulative_overflow_preserves_prior_row() -> None:
    first = {**_ZERO, "input": MAX_TOKEN, "totalTokens": MAX_TOKEN}
    sink = PiUsageSink()

    with pytest.raises(PersonalTurnError):
        await read_pi_turn(
            _reader(_wire(_events(first=first))), sink, mcp=False, images=1
        )

    assert sink.ledger.rows()[0].input_tokens == MAX_TOKEN


@pytest.mark.asyncio
async def test_coding_session_turn_bound() -> None:
    accepted = _reader(_wire(_events(128)))
    refused = _reader(_wire(_events(129)))

    result = await read_pi_turn(accepted, PiUsageSink(), mcp=False, images=1)
    with pytest.raises(PersonalTurnError):
        await read_pi_turn(refused, PiUsageSink(), mcp=False, images=1)

    assert result.turns == 128
    assert result.usage[0].input_tokens == 640


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["error", "length", "aborted"])
async def test_first_failed_assistant_preserves_observation(stop: str) -> None:
    wire = _wire(_events(1))
    changed = wire.replace(
        b'"stopReason": "stop"', f'"stopReason": "{stop}"'.encode(), 1
    )
    sink = PiUsageSink()

    with pytest.raises(PersonalTurnError):
        await read_pi_turn(_reader(changed), sink, mcp=False, images=1)

    assert sink.ledger.rows()[0].output_tokens == 4
    assert not sink.ledger.result_seen


@pytest.mark.asyncio
async def test_incremental_counts_replace_only_the_current_round() -> None:
    events = _events()
    last_delta = next(e for e in reversed(events) if e["type"] == "message_update")
    last_delta["usage"] = {**_USAGE, "output": 5, "totalTokens": 14}
    sink = PiUsageSink()

    with pytest.raises(PersonalTurnError):
        await read_pi_turn(_reader(_wire(events)), sink, mcp=False, images=1)

    (row,) = sink.ledger.rows()
    assert row.input_tokens == 10
    assert row.output_tokens == 9
    assert row.observation_sequence == 3


@pytest.mark.asyncio
async def test_codemode_child_must_belong_to_an_active_call_and_match_summary() -> None:
    data = _wire(_events(codemode=True))
    orphan = data.replace(
        b'"parentToolCallId": "call_0_0"', b'"parentToolCallId": "other"'
    )
    wrong = data.replace(b'"status": "ok"', b'"status": "error"')

    result = await read_pi_turn(_reader(data), PiUsageSink(), mcp=True, images=1)
    for payload in (orphan, wrong):
        with pytest.raises(PersonalTurnError):
            await read_pi_turn(_reader(payload), PiUsageSink(), mcp=True, images=1)

    assert result.turns == 2
    assert result.usage[0].input_tokens == 10
