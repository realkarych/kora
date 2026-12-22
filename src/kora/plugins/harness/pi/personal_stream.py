import asyncio

from pydantic import ValidationError

from kora.ir.cost import MAX_TOKEN, TokenField, UsageCoverage
from kora.ir.json import JsonObject, JsonValue, parse_json_object
from kora.ir.structured_json import StructuredOutputValidationError, decode_json
from kora.observability.errors import raise_safe
from kora.plugins.harness.codex.personal import FRAME_BYTES, PersonalTurnError
from kora.plugins.harness.codex.personal_result import (
    PersonalResultError,
    PersonalUsageSink,
)
from kora.plugins.harness.pi.staged import PI_SUITE_VERSION
from kora.protocols.harness import (
    DenialSample,
    OutputCandidate,
    SessionResult,
    UnconfirmedSample,
    UsageData,
)
from kora.protocols.time import SystemClock

MODEL = "gpt-6-sol"
_MAX_BYTES = 16 * 1024 * 1024
_MAX_EVENTS = 16_384
_INVALID = "pi_invalid_stream"


def _require(condition: bool) -> None:
    if not condition:
        raise PersonalTurnError(_INVALID)


def _object(value: JsonValue) -> JsonObject:
    if not isinstance(value, dict):
        raise PersonalTurnError(_INVALID)
    return value


def _count(value: JsonValue) -> int:
    if type(value) is not int or not 0 <= value <= MAX_TOKEN:
        raise PersonalTurnError(_INVALID)
    return value


def _observe(usage: JsonObject, sink: PersonalUsageSink) -> None:
    inputs = _count(usage.get("input"))
    reads = _count(usage.get("cacheRead"))
    writes = _count(usage.get("cacheWrite"))
    output = _count(usage.get("output"))
    total = _count(usage.get("totalTokens"))
    _require(total == inputs + reads + writes + output)
    known: set[TokenField] = {
        "input_tokens",
        "cached_input_tokens",
        "cache_creation_tokens",
        "output_tokens",
    }
    reasoning = 0
    if "reasoning" in usage:
        reasoning = _count(usage["reasoning"])
        _require(reasoning <= output)
        known.add("reasoning_tokens")
    if total == 0:
        sink.observe_dropped("usage")
        return
    observed_at = SystemClock().now()
    coverage = UsageCoverage(
        version=1,
        observation_id="pi-subscription-1",
        observation_sequence=1,
        observed_at=observed_at,
        completeness="complete" if "reasoning" in usage else "partial",
        attribution_gap=False,
        observation_gap=False,
    )
    data = UsageData(
        observation_id="pi-subscription-1",
        observation_sequence=1,
        observed_at=observed_at,
        message_id="pi-chatgpt-turn",
        model=MODEL,
        input_tokens=inputs,
        cached_input_tokens=reads,
        cache_creation_tokens=writes,
        output_tokens=output,
        reasoning_tokens=reasoning,
        known_token_fields=frozenset(known),
        basis="price_table",
        billing_class="subscription",
        coverage=coverage,
    )
    sink.emit("usage", parse_json_object(data.model_dump(mode="json")))


def _text(content: JsonValue, *, assistant: bool = False) -> str:
    if not isinstance(content, list):
        raise PersonalTurnError(_INVALID)
    parts: list[str] = []
    for item in content:
        block = _object(item)
        if assistant and block.get("type") == "thinking":
            _require(isinstance(block.get("thinking"), str))
            continue
        text = block.get("text")
        if block.get("type") != "text" or not isinstance(text, str):
            raise PersonalTurnError(_INVALID)
        parts.append(text)
    return "".join(parts)


def _assistant(message: JsonObject) -> None:
    _require(
        message.get("role") == "assistant"
        and message.get("provider") == "openai-codex"
        and message.get("api") == "openai-codex-responses"
        and message.get("model") == MODEL
        and message.get("responseModel", MODEL) == MODEL
    )


def _update(event: JsonObject) -> None:
    update = _object(event.get("assistantMessageEvent"))
    kind = update.get("type")
    _require(
        kind in (
            "text_start",
            "text_delta",
            "text_end",
            "thinking_start",
            "thinking_delta",
            "thinking_end",
        )
        and isinstance(event.get("usage"), dict)
    )
    _count(update.get("contentIndex"))
    if kind in ("text_delta", "thinking_delta"):
        _require(isinstance(update.get("delta"), str))
    if kind in ("text_end", "thinking_end"):
        _require(isinstance(update.get("content"), str))


async def _read(reader: asyncio.StreamReader, sink: PersonalUsageSink) -> str:
    remaining = _MAX_BYTES
    events = _MAX_EVENTS

    async def expect(*kinds: str) -> JsonObject:
        nonlocal remaining, events
        line = await reader.readline()
        remaining -= len(line)
        events -= 1
        _require(remaining >= 0 and events >= 0 and line.endswith(b"\n"))
        event = _object(decode_json(line, max_bytes=FRAME_BYTES))
        _require(event.get("type") in kinds)
        return event

    version = (await expect("session")).get("version")
    _require(type(version) is int and version == 3)
    await expect("agent_start")
    await expect("turn_start")
    messages: list[JsonValue] = []
    message = _object((await expect("message_start")).get("message"))
    if message.get("role") == "system":
        _require(
            message.get("toolsAdded", []) == []
            and isinstance(message.get("sections", {}), dict)
        )
        if not isinstance(message.get("content"), str):
            _text(message.get("content"))
        _require((await expect("message_end")).get("message") == message)
        messages.append(message)
        message = _object((await expect("message_start")).get("message"))
    _require(message.get("role") == "user")
    if not isinstance(message.get("content"), str):
        _text(message.get("content"))
    _require((await expect("message_end")).get("message") == message)
    messages.append(message)

    start = _object((await expect("message_start")).get("message"))
    _assistant(start)
    _require(start.get("stopReason") == "pending" and start.get("content") == [])
    event = await expect("message_update", "message_end")
    while event["type"] == "message_update":
        _update(event)
        event = await expect("message_update", "message_end")
    final = _object(event.get("message"))
    _assistant(final)
    _observe(_object(final.get("usage")), sink)
    _require(
        final.get("stopReason") == "stop"
        and final.get("rawStopReason") == "completed"
        and "errorMessage" not in final
    )
    text = _text(final.get("content"), assistant=True)
    messages.append(final)
    turn = await expect("turn_end")
    _require(turn.get("message") == final and turn.get("toolResults") == [])
    end = await expect("agent_end")
    _require(end.get("willRetry") is False and end.get("messages") == messages)
    _require((await expect("agent_settled")).get("aborted") is False)
    _require(await reader.read(1) == b"")
    return text


async def read_pi_turn(
    reader: asyncio.StreamReader, sink: PersonalUsageSink
) -> SessionResult:
    try:
        text = await _read(reader, sink)
    except (OSError, ValueError, StructuredOutputValidationError):
        raise_safe(PersonalTurnError(_INVALID))
    try:
        value = decode_json(text.encode("utf-8"))
        if not isinstance(value, dict):
            raise PersonalResultError()
        output = OutputCandidate(source="result_text", value=value)
    except (StructuredOutputValidationError, ValidationError):
        raise_safe(PersonalResultError())
    return SessionResult(
        harness="pi",
        installed_version=PI_SUITE_VERSION,
        session_id=None,
        billing_class="subscription",
        stop_reason="completed",
        terminal_reason="completed",
        api_error_status=None,
        error_class=None,
        error_summary=None,
        output=output,
        output_diagnostic=None,
        usage=sink.ledger.rows(),
        usage_coverage=sink.ledger.coverage(result_seen=True),
        turns=1,
        denials=DenialSample(items=(), total=0),
        denials_complete=True,
        unconfirmed_calls=UnconfirmedSample(items=(), total=0),
        policy_bypass=False,
    )
