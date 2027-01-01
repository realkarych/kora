import asyncio
import base64
import re
from dataclasses import dataclass
from hashlib import sha256
from typing import Literal

from pydantic import ValidationError

from kora.ir.agent_workspace import MAX_PERSONAL_TURNS
from kora.ir.cost import MAX_TOKEN, TokenField, UsageCoverage
from kora.ir.json import JsonObject, JsonValue, parse_json_object
from kora.ir.structured_json import (
    MAX_JSON_BYTES,
    StructuredOutputValidationError,
    decode_json,
    encode_snapshot,
)
from kora.ir.validation_diagnosis import root_object_mismatch
from kora.observability.errors import raise_safe
from kora.plugins.harness.codex.personal import (
    FRAME_BYTES,
    PersonalTurnError,
    TurnStage,
)
from kora.plugins.harness.codex.personal_result import (
    CodexUsageSink,
    PersonalResultError,
    PersonalUsageSink,
)
from kora.plugins.harness.pi.staged import PI_SUITE_VERSION
from kora.plugins.harness.trace_capture import observe_stdout
from kora.plugins.harness.video import VideoInput
from kora.protocols.harness import (
    DenialSample,
    OutputCandidate,
    SessionResult,
    UnconfirmedSample,
    UsageData,
)
from kora.protocols.time import SystemClock

_BUILTINS = frozenset(("read", "bash", "edit", "write"))
_MCP_TOOL = re.compile(r"mcp__[\w.-]+__[\w.-]+")
MODEL = "gpt-6-sol"
_MAX_BYTES = 16 * 1024 * 1024
_MAX_EVENTS = 16_384
_INVALID = "pi_invalid_stream"


@dataclass(frozen=True, slots=True)
class _Profile:
    billing: Literal["api_key", "subscription"]
    message: str


_PERSONAL = _Profile("subscription", "pi-chatgpt-turn")
_TEAM = _Profile("api_key", "pi-team-turn")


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
    model: str,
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
        model=model,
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


def require_assistant_identity(
    message: JsonObject, *, team: bool, restricted_model: str | None = None
) -> str:
    _require(message.get("role") == "assistant")
    provider = _id(message.get("provider"))
    api = _id(message.get("api"))
    model = _id(message.get("model"))
    response = _id(message.get("responseModel", model))
    if team:
        _require(
            provider == "kora-team"
            and api == "openai-responses"
            and model == response == "gpt-5.4"
        )
    elif restricted_model is not None:
        _require(
            provider == "openai-codex"
            and api == "openai-codex-responses"
            and model == response == restricted_model
        )
    else:
        _require(provider != "kora-team")
    return response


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

    async def _event(self, *kinds: str) -> tuple[JsonObject, bytes]:
        line = await self.reader.readline()
        self.remaining -= len(line)
        self.events -= 1
        _require(self.remaining >= 0 and self.events >= 0)
        if not line.endswith(b"\n"):
            raise PersonalTurnError(_INVALID, stage=TurnStage.STREAM_INCOMPLETE)
        try:
            event = decode_json(line, max_bytes=FRAME_BYTES)
        except StructuredOutputValidationError:
            raise_safe(PersonalTurnError(_INVALID, stage=TurnStage.RESPONSE_INVALID))
        if not isinstance(event, dict) or event.get("type") not in kinds:
            raise PersonalTurnError(_INVALID, stage=TurnStage.RESPONSE_INVALID)
        return event, line

    async def expect(self, *kinds: str) -> JsonObject:
        event, line = await self._event(*kinds)
        observe_stdout(line)
        return event

    async def confirm_video(
        self, start: JsonObject, images: int, video: VideoInput
    ) -> None:
        try:
            _require(_content(start.get("content"), video) == images)
            end, line = await self._event("message_end")
            _match(end.get("message"), start)
            video.confirm()
        except (PersonalTurnError, ValueError):
            raise_safe(
                PersonalTurnError("media_not_delivered", stage=TurnStage.MEDIA_DELIVERY)
            )
        observe_stdout(line)

    async def start(self) -> None:
        version = (await self.expect("session")).get("version")
        _require(type(version) is int and version == 3)
        await self.expect("agent_start")


async def _read_team(reader: asyncio.StreamReader, sink: CodexUsageSink) -> str:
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
    require_assistant_identity(start, team=True)
    _require(start.get("stopReason") == "pending" and start.get("content") == [])
    while True:
        event = await expect("message_update", "message_end")
        if event["type"] == "message_end":
            break
        _update(event)
    final = _object(event.get("message"))
    model = require_assistant_identity(final, team=True)
    emit_usage(token_counts(_object(final.get("usage"))), sink, team=True, model=model)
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


async def read_team_turn(
    reader: asyncio.StreamReader, sink: CodexUsageSink
) -> SessionResult:
    try:
        text = await _read_team(reader, sink)
    except (OSError, ValueError, StructuredOutputValidationError):
        raise_safe(PersonalTurnError(_INVALID))
    return pi_result(text, sink, turns=1, team=True)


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


def _blocks(value: JsonValue) -> list[JsonObject]:
    if not isinstance(value, list):
        raise PersonalTurnError(_INVALID)
    return [_object(item) for item in value]


def _id(value: JsonValue) -> str:
    if not isinstance(value, str) or not value or not value.isprintable():
        raise PersonalTurnError(_INVALID)
    return value


def _match(actual: JsonValue, expected: JsonValue) -> None:
    _require(encode_snapshot(actual) == encode_snapshot(expected))


def _content(value: JsonValue, video: VideoInput | None = None) -> int:
    images = 0
    described = False
    for block in _blocks(value):
        if block.get("type") == "text":
            text = block.get("text")
            if not isinstance(text, str):
                raise PersonalTurnError(_INVALID)
            if video is not None and video.description and video.description in text:
                described = True
        else:
            data = block.get("data")
            if not isinstance(data, str) or not data:
                raise PersonalTurnError(_INVALID)
            _require(
                block.get("type") == "image"
                and block.get("mimeType")
                in ("image/png", "image/jpeg", "image/webp", "image/gif", "image/bmp")
            )
            decoded = base64.b64decode(data, validate=True)
            if video is not None:
                _require(
                    video.mode == "frames"
                    and images < len(video.hashes)
                    and block.get("mimeType") == "image/jpeg"
                    and sha256(decoded).digest() == video.hashes[images]
                )
            images += 1
    if video is not None:
        _require(described and images == len(video.hashes) and images > 0)
    return images


class _Usage:
    def __init__(self, sink: CodexUsageSink, *, team: bool = False) -> None:
        self.team = team
        self.sink = sink
        self.sequence = 0
        self.model: str
        self.emitted_model: str | None = None
        self.previous: dict[TokenField, int] = {}
        self.current: dict[TokenField, int] = {}
        self.partial = False

    def observe(self, value: JsonValue, *, final: bool = False) -> None:
        counts = token_counts(_object(value))
        _require(all(counts.get(k, -1) >= n for k, n in self.current.items()))
        if not any(counts.values()):
            if final:
                self.sink.observe_dropped("usage")
            return
        total = self.previous.copy()
        for field, count in counts.items():
            total[field] = total.get(field, 0) + count
            _require(total[field] <= MAX_TOKEN)
        partial = self.partial or "reasoning_tokens" not in counts
        if counts != self.current or self.model != self.emitted_model:
            self.sequence += 1
            emit_usage(
                total,
                self.sink,
                team=self.team,
                model=self.model,
                sequence=self.sequence,
                partial=partial,
            )
            self.emitted_model = self.model
        if final:
            self.previous = total
            self.partial = partial
            self.current = {}
        else:
            self.current = counts


async def _paired(stream: PiStream, message: JsonObject) -> None:
    _match((await stream.expect("message_end")).get("message"), message)


def _system(message: JsonObject, tools: set[str], *, mcp: bool, no_tools: bool) -> None:
    _require(
        isinstance(message.get("content"), str)
        and isinstance(message.get("sections", {}), dict)
        and "toolsRemoved" not in message
    )
    for tool in _blocks(message.get("toolsAdded", [])):
        name = _id(tool.get("name"))
        _require(
            name not in tools
            and isinstance(tool.get("parameters"), dict)
            and isinstance(tool.get("description"), str)
            and (
                name in _BUILTINS
                or mcp
                and (
                    name in ("codemode", "tool_search")
                    or _MCP_TOOL.fullmatch(name) is not None
                )
            )
        )
        tools.add(name)
    _require(not tools if no_tools else _BUILTINS <= tools)


class _Updates:
    def __init__(self, tools: set[str], ids: set[str]) -> None:
        self.tools = tools
        self.ids = ids
        self.blocks: list[JsonObject] = []
        self.active: JsonObject | None = None
        self.parts: list[str] = []

    def accept(self, update: JsonObject) -> None:
        index = update.get("contentIndex")
        _require(type(index) is int and index == len(self.blocks))
        kind = update.get("type")
        if self.active is None:
            match kind:
                case "thinking_start":
                    self.active = {"type": "thinking"}
                case "text_start":
                    self.active = {"type": "text"}
                case "toolcall_start":
                    name = _id(update.get("toolName"))
                    identity = _id(update.get("id"))
                    _require(name in self.tools and identity not in self.ids)
                    self.ids.add(identity)
                    self.active = {"type": "toolCall", "id": identity, "name": name}
                case _:
                    raise PersonalTurnError(_INVALID)
            return
        block = self.active
        field = _id(block["type"])
        if kind == f"{field.lower()}_delta":
            delta = update.get("delta")
            if not isinstance(delta, str):
                raise PersonalTurnError(_INVALID)
            self.parts.append(delta)
            return
        _require(kind == f"{field.lower()}_end")
        content = "".join(self.parts)
        if field == "toolCall":
            call = _object(update.get("toolCall"))
            block["arguments"] = _object(call.get("arguments"))
            _match(call, block)
            if self.parts:
                _match(decode_json(content.encode()), block["arguments"])
        else:
            value = update.get("content")
            if field == "thinking" and self.parts and self.parts[-1] == "\n\n":
                content = content.removesuffix("\n\n")
            _require(isinstance(value, str) and (not self.parts or content == value))
            block[field] = value
        self.blocks.append(block)
        self.parts.clear()
        self.active = None

    def finish(self, message: JsonObject) -> tuple[str, list[JsonObject]]:
        blocks = _blocks(message.get("content"))
        _require(self.active is None and len(blocks) == len(self.blocks))
        text: list[str] = []
        calls: list[JsonObject] = []
        for block, expected in zip(blocks, self.blocks, strict=True):
            kind = _id(expected["type"])
            if kind == "toolCall":
                _match(block, expected)
                calls.append(block)
            else:
                _require(
                    block.get("type") == kind and block.get(kind) == expected[kind]
                )
                if kind == "text":
                    text.append(str(block["text"]))
        return "".join(text), calls


async def _assistant_response(
    stream: PiStream,
    start: JsonObject,
    updates: _Updates,
    responses: set[str],
    usage: _Usage,
    restricted_model: str | None,
) -> tuple[JsonObject, str, list[JsonObject]]:
    usage.model = require_assistant_identity(
        start, team=usage.team, restricted_model=restricted_model
    )
    _require(start.get("stopReason") == "pending" and "errorMessage" not in start)
    if "responseId" in start:
        _require(_id(start["responseId"]) not in responses)
    pending = _blocks(start.get("content"))
    _require(len(pending) <= 1)
    if "usage" in start:
        usage.observe(start["usage"])
    while True:
        event = await stream.expect("message_update", "message_end")
        if event["type"] == "message_end":
            break
        usage.observe(event.get("usage"))
        updates.accept(_object(event.get("assistantMessageEvent")))
    message = _object(event.get("message"))
    _require(
        all(message.get(key) == start.get(key) for key in ("provider", "api", "model"))
    )
    usage.model = require_assistant_identity(
        message, team=usage.team, restricted_model=restricted_model
    )
    if isinstance(usage.sink, PersonalUsageSink):
        usage.sink.model = usage.model
    response = message.get("responseId")
    if "responseId" in start or "responseId" in message:
        identity = _id(response)
        _require(
            start.get("responseId", identity) == identity and identity not in responses
        )
        responses.add(identity)
    usage.observe(message.get("usage"), final=True)
    _require(
        message.get("rawStopReason") == "completed" and "errorMessage" not in message
    )
    text, calls = updates.finish(message)
    if pending:
        _require(bool(updates.blocks))
        first = updates.blocks[0]
        kind = _id(first["type"])
        if kind == "toolCall":
            _match(pending[0], {**first, "arguments": {}})
        else:
            _match(pending[0], {"type": kind, kind: ""})
    _require(message.get("stopReason") == ("toolUse" if calls else "stop"))
    return message, text, calls


def _child_results(result: JsonObject, expected: dict[str, tuple[str, str]]) -> None:
    details = _object(result.get("details", {}))
    for item in _blocks(details.get("calls", [])):
        identity = _id(item.get("id"))
        _require(item.get("status") in ("ok", "error"))
        _require(expected.pop(identity, None) == (item.get("name"), item.get("status")))
    _require(not expected)


async def _executions(
    stream: PiStream, calls: list[JsonObject], ids: set[str]
) -> dict[str, JsonObject]:
    active: dict[str, JsonObject] = {}
    completed: dict[str, JsonObject] = {}
    children: dict[str, dict[str, tuple[str, str]]] = {}
    started = 0
    while len(completed) < len(calls):
        event = await stream.expect(
            "tool_execution_start", "tool_execution_update", "tool_execution_end"
        )
        identity = _id(event.get("toolCallId"))
        name = _id(event.get("toolName"))
        parent = _id(event["parentToolCallId"]) if "parentToolCallId" in event else None
        if event["type"] == "tool_execution_start":
            args = _object(event.get("args"))
            if parent is None:
                _require(started < len(calls))
                call = calls[started]
                _require(identity == call["id"] and name == call["name"])
                _match(args, call["arguments"])
                started += 1
                if name == "codemode":
                    children[identity] = {}
            else:
                _require(
                    parent in children
                    and identity not in ids
                    and identity.rpartition("/")[0] == parent
                    and identity.rpartition("/")[2].isdecimal()
                    and (name in _BUILTINS or _MCP_TOOL.fullmatch(name) is not None)
                )
                ids.add(identity)
                children[parent][identity] = (name, "running")
            active[identity] = event
            continue
        _require(identity in active)
        start = active[identity]
        _require(start["toolName"] == name and start.get("parentToolCallId") == parent)
        if event["type"] == "tool_execution_update":
            _match(event.get("args"), start["args"])
            _content(_object(event.get("partialResult")).get("content"))
            continue
        result = _object(event.get("result"))
        _content(result.get("content"))
        failed = event.get("isError")
        _require(type(failed) is bool and result.get("isError", failed) is failed)
        del active[identity]
        if parent is not None:
            children[parent][identity] = (name, "error" if failed else "ok")
        else:
            if name == "codemode":
                _child_results(result, children.pop(identity))
            completed[identity] = event
    _require(not active)
    return completed


async def _results(
    stream: PiStream, calls: list[JsonObject], ids: set[str]
) -> list[JsonValue]:
    completed = await _executions(stream, calls, ids)
    results: list[JsonValue] = []
    for call in calls:
        event = completed[_id(call["id"])]
        result = _object(event["result"])
        message = _object((await stream.expect("message_start")).get("message"))
        _require(
            message.get("role") == "toolResult"
            and message.get("toolCallId") == call["id"]
            and message.get("toolName") == call["name"]
            and message.get("isError") is event["isError"]
        )
        _match(message.get("content"), result["content"])
        _match(message.get("details"), result.get("details"))
        await _paired(stream, message)
        results.append(message)
    return results


async def _read(
    stream: PiStream,
    usage: _Usage,
    *,
    mcp: bool,
    images: int,
    video: VideoInput | None,
    restricted_model: str | None,
) -> tuple[str, int]:
    no_tools = restricted_model is not None
    if no_tools:
        _require(
            not mcp and not usage.team and (video is None or video.mode == "frames")
        )
    await stream.start()
    messages: list[JsonValue] = []
    tools: set[str] = set()
    ids: set[str] = set()
    responses: set[str] = set()
    for turn in range(1, MAX_PERSONAL_TURNS + 1):
        await stream.expect("turn_start")
        start = _object((await stream.expect("message_start")).get("message"))
        if no_tools:
            _require(turn == 1 and start.get("role") == "system")
        if start.get("role") == "system":
            _system(start, tools, mcp=mcp, no_tools=no_tools)
            await _paired(stream, start)
            messages.append(start)
            start = _object((await stream.expect("message_start")).get("message"))
        if turn == 1:
            _require((no_tools or bool(tools)) and start.get("role") == "user")
            if video is None:
                _require(_content(start.get("content")) == images)
                await _paired(stream, start)
            else:
                await stream.confirm_video(start, images, video)
            messages.append(start)
            start = _object((await stream.expect("message_start")).get("message"))
        message, text, calls = await _assistant_response(
            stream, start, _Updates(tools, ids), responses, usage, restricted_model
        )
        if no_tools:
            _require(not calls)
        results = await _results(stream, calls, ids)
        messages.append(message)
        messages.extend(results)
        end = await stream.expect("turn_end")
        _match(end.get("message"), message)
        _match(end.get("toolResults"), results)
        if not calls:
            agent = await stream.expect("agent_end")
            _require(agent.get("willRetry") is False)
            _match(agent.get("messages"), messages)
            _require((await stream.expect("agent_settled")).get("aborted") is False)
            _require(await stream.reader.read(1) == b"")
            return text, turn
    raise PersonalTurnError(_INVALID)


async def read_pi_turn(
    reader: asyncio.StreamReader,
    sink: CodexUsageSink,
    *,
    team: bool = False,
    mcp: bool = False,
    restricted_model: str | None = None,
    images: int = 0,
    video: VideoInput | None = None,
) -> SessionResult:
    try:
        text, turns = await _read(
            PiStream(reader),
            _Usage(sink, team=team),
            mcp=mcp,
            restricted_model=restricted_model,
            images=images,
            video=video,
        )
    except (OSError, ValueError, StructuredOutputValidationError):
        raise_safe(PersonalTurnError(_INVALID))
    if len(text.encode()) <= MAX_JSON_BYTES:
        fence = re.fullmatch(r"```(?:json)?\r?\n(.*)\r?\n```", text.strip(), re.DOTALL)
        if fence:
            text = fence[1]
    result = pi_result(text, sink, turns=turns, team=team)
    if restricted_model is not None and isinstance(sink, PersonalUsageSink):
        sink.tools_disabled = True
    return result
