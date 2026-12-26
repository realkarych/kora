import asyncio
from dataclasses import dataclass
from typing import Literal

from pydantic import ValidationError

from kora.ir.cost import MAX_TOKEN, TokenField, UsageCoverage
from kora.ir.json import JsonObject, JsonValue, parse_json_object
from kora.ir.structured_json import (
    MAX_JSON_BYTES,
    StructuredOutputValidationError,
    decode_json,
)
from kora.ir.validation_diagnosis import root_object_mismatch
from kora.observability.errors import raise_safe
from kora.plugins.harness.codex.personal import FRAME_BYTES, PersonalTurnError
from kora.plugins.harness.codex.personal_result import (
    CodexUsageSink,
    PersonalResultError,
)
from kora.plugins.harness.pi.staged import PI_SUITE_VERSION
from kora.plugins.harness.trace_capture import observe_stdout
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


@dataclass(frozen=True, slots=True)
class _Profile:
    provider: str
    api: str
    model: str
    billing: Literal["api_key", "subscription"]
    message: str


_PERSONAL = _Profile(
    "openai-codex", "openai-codex-responses", MODEL, "subscription", "pi-chatgpt-turn"
)
_TEAM = _Profile("kora-team", "openai-responses", "gpt-5.4", "api_key", "pi-team-turn")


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


def token_counts(usage: JsonObject) -> dict[TokenField, int]:
    inputs = _count(usage.get("input"))
    reads = _count(usage.get("cacheRead"))
    writes = _count(usage.get("cacheWrite"))
    output = _count(usage.get("output"))
    total = _count(usage.get("totalTokens"))
    _require(total == inputs + reads + writes + output)
    counts: dict[TokenField, int] = {
        "input_tokens": inputs,
        "cached_input_tokens": reads,
        "cache_creation_tokens": writes,
        "output_tokens": output,
    }
    if "reasoning" in usage:
        reasoning = _count(usage["reasoning"])
        _require(reasoning <= output)
        counts["reasoning_tokens"] = reasoning
    return counts


def emit_usage(
    counts: dict[TokenField, int],
    sink: CodexUsageSink,
    *,
    team: bool,
    sequence: int = 1,
    partial: bool = False,
) -> None:
    profile = _TEAM if team else _PERSONAL
    known = set(counts)
    if partial:
        known.discard("reasoning_tokens")
    if not any(counts.values()):
        sink.observe_dropped("usage")
        return
    observed_at = SystemClock().now()
    coverage = UsageCoverage(
        version=1,
        observation_id=f"pi-{profile.billing}-{sequence}",
        observation_sequence=sequence,
        observed_at=observed_at,
        completeness="complete" if "reasoning_tokens" in known else "partial",
        attribution_gap=False,
        observation_gap=False,
    )
    data = UsageData(
        observation_id=f"pi-{profile.billing}-{sequence}",
        observation_sequence=sequence,
        observed_at=observed_at,
        message_id=profile.message,
        model=profile.model,
        input_tokens=counts.get("input_tokens", 0),
        cached_input_tokens=counts.get("cached_input_tokens", 0),
        cache_creation_tokens=counts.get("cache_creation_tokens", 0),
        output_tokens=counts.get("output_tokens", 0),
        reasoning_tokens=counts.get("reasoning_tokens", 0),
        known_token_fields=frozenset(known),
        basis="price_table",
        billing_class=profile.billing,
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


def _assistant(message: JsonObject, profile: _Profile) -> None:
    _require(
        message.get("role") == "assistant"
        and message.get("provider") == profile.provider
        and message.get("api") == profile.api
        and message.get("model") == profile.model
        and message.get("responseModel", profile.model) == profile.model
    )


def require_assistant_identity(message: JsonObject, *, team: bool) -> None:
    _assistant(message, _TEAM if team else _PERSONAL)


def _update(event: JsonObject) -> None:
    update = _object(event.get("assistantMessageEvent"))
    _require(isinstance(event.get("usage"), dict))
    _count(update.get("contentIndex"))
    match update.get("type"):
        case "text_start" | "thinking_start":
            return
        case "text_delta" | "thinking_delta":
            _require(isinstance(update.get("delta"), str))
        case "text_end" | "thinking_end":
            _require(isinstance(update.get("content"), str))
        case _:
            raise PersonalTurnError(_INVALID)


class PiStream:
    def __init__(self, reader: asyncio.StreamReader) -> None:
        self.reader = reader
        self.remaining = _MAX_BYTES
        self.events = _MAX_EVENTS

    async def expect(self, *kinds: str) -> JsonObject:
        line = await self.reader.readline()
        self.remaining -= len(line)
        self.events -= 1
        _require(self.remaining >= 0 and self.events >= 0 and line.endswith(b"\n"))
        event = _object(decode_json(line, max_bytes=FRAME_BYTES))
        _require(event.get("type") in kinds)
        observe_stdout(line)
        return event

    async def start(self) -> None:
        version = (await self.expect("session")).get("version")
        _require(type(version) is int and version == 3)
        await self.expect("agent_start")


async def _read(
    reader: asyncio.StreamReader, sink: CodexUsageSink, profile: _Profile
) -> str:
    stream = PiStream(reader)
    await stream.start()
    expect = stream.expect
    await expect("turn_start")
    messages: list[JsonValue] = []
    while True:
        message = _object((await expect("message_start")).get("message"))
        role = message.get("role")
        if role != "user":
            _require(
                not messages
                and role == "system"
                and message.get("toolsAdded", []) == []
                and isinstance(message.get("sections", {}), dict)
            )
        if not isinstance(message.get("content"), str):
            _text(message.get("content"))
        _require((await expect("message_end")).get("message") == message)
        messages.append(message)
        if role == "user":
            break

    start = _object((await expect("message_start")).get("message"))
    _assistant(start, profile)
    _require(start.get("stopReason") == "pending" and start.get("content") == [])
    while True:
        event = await expect("message_update", "message_end")
        if event["type"] == "message_end":
            break
        _update(event)
    final = _object(event.get("message"))
    _assistant(final, profile)
    emit_usage(token_counts(_object(final.get("usage"))), sink, team=profile is _TEAM)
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
    reader: asyncio.StreamReader, sink: CodexUsageSink, *, team: bool = False
) -> SessionResult:
    profile = _TEAM if team else _PERSONAL
    try:
        text = await _read(reader, sink, profile)
    except (OSError, ValueError, StructuredOutputValidationError):
        raise_safe(PersonalTurnError(_INVALID))
    return pi_result(text, sink, turns=1, team=team)


def pi_result(
    text: str, sink: CodexUsageSink, *, turns: int, team: bool
) -> SessionResult:
    profile = _TEAM if team else _PERSONAL
    payload = text.encode("utf-8")
    output = None
    diagnosis = None
    try:
        value = decode_json(payload)
        if isinstance(value, dict):
            output = OutputCandidate(source="result_text", value=value)
        else:
            diagnosis = root_object_mismatch(value)
    except StructuredOutputValidationError as error:
        diagnosis = error.diagnosis
    except ValidationError:
        output = None
    diagnostic = None
    if output is None:
        if not team:
            raise PersonalResultError(diagnosis=diagnosis)
        diagnostic = (
            "output_text_limit"
            if len(payload) > MAX_JSON_BYTES
            else "output_invalid_json"
        )
    return SessionResult(
        harness="pi",
        installed_version=PI_SUITE_VERSION,
        session_id=None,
        billing_class=profile.billing,
        stop_reason="completed",
        terminal_reason="completed",
        api_error_status=None,
        error_class=None,
        error_summary=None,
        output=output,
        output_diagnostic=diagnostic,
        usage=sink.ledger.rows(),
        usage_coverage=sink.ledger.coverage(result_seen=True),
        turns=turns,
        denials=DenialSample(items=(), total=0),
        denials_complete=True,
        unconfirmed_calls=UnconfirmedSample(items=(), total=0),
        policy_bypass=False,
    )
