import asyncio
import base64
import re

from kora.ir.coding import MAX_CODING_TURNS
from kora.ir.cost import MAX_TOKEN, TokenField
from kora.ir.json import JsonObject, JsonValue
from kora.ir.structured_json import (
    MAX_JSON_BYTES,
    StructuredOutputValidationError,
    decode_json,
    encode_snapshot,
)
from kora.observability.errors import raise_safe
from kora.plugins.harness.codex.personal import PersonalTurnError
from kora.plugins.harness.codex.personal_result import PersonalUsageSink
from kora.plugins.harness.pi.personal_stream import (
    PiStream,
    emit_usage,
    pi_result,
    require_assistant_identity,
    token_counts,
)
from kora.protocols.harness import SessionResult

_BUILTINS = frozenset(("read", "bash", "edit", "write"))
_MCP_TOOL = re.compile(r"mcp__[\w.-]+__[\w.-]+")
_INVALID = "pi_invalid_stream"


def _require(condition: bool) -> None:
    if not condition:
        raise PersonalTurnError(_INVALID)


def _object(value: JsonValue) -> JsonObject:
    if not isinstance(value, dict):
        raise PersonalTurnError(_INVALID)
    return value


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


def _content(value: JsonValue) -> int:
    images = 0
    for block in _blocks(value):
        if block.get("type") == "text":
            _require(isinstance(block.get("text"), str))
        else:
            data = block.get("data")
            if not isinstance(data, str) or not data:
                raise PersonalTurnError(_INVALID)
            _require(
                block.get("type") == "image"
                and block.get("mimeType")
                in ("image/png", "image/jpeg", "image/webp", "image/gif", "image/bmp")
            )
            base64.b64decode(data, validate=True)
            images += 1
    return images


class _Usage:
    def __init__(self, sink: PersonalUsageSink) -> None:
        self.sink = sink
        self.sequence = 0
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
        if counts != self.current:
            self.sequence += 1
            emit_usage(
                total, self.sink, team=False, sequence=self.sequence, partial=partial
            )
        if final:
            self.previous = total
            self.partial = partial
            self.current = {}
        else:
            self.current = counts


async def _paired(stream: PiStream, message: JsonObject) -> None:
    _match((await stream.expect("message_end")).get("message"), message)


def _system(message: JsonObject, tools: set[str], *, mcp: bool) -> None:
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
    _require(_BUILTINS <= tools)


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


async def _assistant(
    stream: PiStream,
    start: JsonObject,
    updates: _Updates,
    responses: set[str],
    usage: _Usage,
) -> tuple[JsonObject, str, list[JsonObject]]:
    require_assistant_identity(start, team=False)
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
    require_assistant_identity(message, team=False)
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
    stream: PiStream, usage: _Usage, *, mcp: bool, images: int
) -> tuple[str, int]:
    await stream.start()
    messages: list[JsonValue] = []
    tools: set[str] = set()
    ids: set[str] = set()
    responses: set[str] = set()
    for turn in range(1, MAX_CODING_TURNS + 1):
        await stream.expect("turn_start")
        start = _object((await stream.expect("message_start")).get("message"))
        if start.get("role") == "system":
            _system(start, tools, mcp=mcp)
            await _paired(stream, start)
            messages.append(start)
            start = _object((await stream.expect("message_start")).get("message"))
        if turn == 1:
            _require(bool(tools) and start.get("role") == "user")
            _require(_content(start.get("content")) == images)
            await _paired(stream, start)
            messages.append(start)
            start = _object((await stream.expect("message_start")).get("message"))
        message, text, calls = await _assistant(
            stream, start, _Updates(tools, ids), responses, usage
        )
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


async def read_coding_turn(
    reader: asyncio.StreamReader, sink: PersonalUsageSink, *, mcp: bool, images: int
) -> SessionResult:
    try:
        text, turns = await _read(
            PiStream(reader), _Usage(sink), mcp=mcp, images=images
        )
    except (OSError, ValueError, StructuredOutputValidationError):
        raise_safe(PersonalTurnError(_INVALID))
    if len(text.encode()) <= MAX_JSON_BYTES:
        fence = re.fullmatch(r"```(?:json)?\r?\n(.*)\r?\n```", text.strip(), re.DOTALL)
        if fence:
            text = fence[1]
    return pi_result(text, sink, turns=turns, team=False)
