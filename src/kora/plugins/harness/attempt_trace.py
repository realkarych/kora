from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Literal, cast

from kora.ir.json import JsonObject
from kora.ir.structured_json import StructuredOutputValidationError, decode_json
from kora.ir.vcs_ref_json import canonical_bytes
from kora.plugins.harness.codex.app_server_messages import (
    CompletedMessage,
    MessageRefused,
    decode_completed_message,
    message_identity,
    object_fields,
)
from kora.plugins.harness.codex.app_server_rpc import (
    Notification,
    RpcError,
    decode_message,
)
from kora.plugins.harness.codex.app_server_tools import ToolRefused, decode_tool
from kora.plugins.harness.codex.app_server_turn import TurnError, terminal_observation
from kora.plugins.harness.codex.personal import FRAME_BYTES, PersonalTurnError
from kora.plugins.harness.pi.personal_stream import require_assistant_identity
from kora.protocols.attempt_trace import AttemptTrace, TraceRefused, TraceWriter

Harness = Literal["codex", "pi", "claude"]
_PROCESS_TOOLS = frozenset(
    {
        "bash",
        "commandexecution",
        "exec_command",
        "shell",
        "shell_command",
        "write_stdin",
    }
)


def _instant(value: object) -> datetime | None:
    if value is None:
        return None
    if type(value) is not int or not 0 <= value <= 253402300799999:
        raise TraceRefused()
    return datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=value)


def _blocks(content: object) -> list[dict[str, object]]:
    if not isinstance(content, list):
        raise TraceRefused()
    return [object_fields(value) for value in cast("list[object]", content)]


def _text(content: object) -> Iterable[bytes]:
    if isinstance(content, str):
        yield content.encode()
        return
    for block in _blocks(content):
        if block.get("type") == "text":
            text = block.get("text")
            if not isinstance(text, str):
                raise TraceRefused()
            yield text.encode()


class HarnessTrace:
    """Observe the selected native stream independently of outcome validation."""

    def __init__(
        self,
        harness: Harness,
        *,
        writer: TraceWriter | None = None,
        thread_id: str | None = None,
        turn_id: str | None = None,
        team: bool = False,
    ) -> None:
        if harness not in ("codex", "pi", "claude"):
            raise TraceRefused()
        self.harness = harness
        self.team = team
        self.writer = writer or TraceWriter()
        try:
            self._thread = message_identity(thread_id) if harness == "codex" else ""
            self._turn = message_identity(turn_id) if harness == "codex" else ""
        except MessageRefused:
            raise TraceRefused() from None
        self._messages: dict[str, tuple[bytes, bool]] = {}
        self._pending: set[str] = set()
        self._calls: dict[str, str] = {}
        self._done = False
        self._events = 0
        self._media = False

    def media_input(self, description: str) -> None:
        self.writer.append("user", "message", (description.encode(),))
        self._media = True

    def feed(self, stream: int, data: bytes) -> None:
        if stream == 1:
            self.line(data)

    def line(self, line: bytes) -> None:
        if len(line) > FRAME_BYTES:
            self.writer.gap()
            return
        try:
            if self.harness == "codex":
                message = decode_message(line)
                if isinstance(message, Notification):
                    self.codex(message)
            else:
                event = decode_json(line, max_bytes=FRAME_BYTES)
                if not isinstance(event, dict):
                    raise TraceRefused()
                if self.harness == "claude":
                    self._claude(event)
                else:
                    self.pi(event)
        except (
            MessageRefused,
            RpcError,
            StructuredOutputValidationError,
            TraceRefused,
            ValueError,
        ):
            self.writer.gap()

    def _accept(self, harness: Harness) -> bool:
        self._events += 1
        bound = 2048 if harness == "codex" else 16_384
        if self.harness != harness or self._done or self._events > bound:
            self.writer.gap()
            return False
        return True

    def _call(self, identity: object, name: object, at: datetime | None) -> None:
        key = message_identity(identity)
        tool = message_identity(name)
        if key in self._calls or len(self._calls) >= 2048:
            raise TraceRefused()
        self.writer.append(
            "assistant", "tool_call", (), call_id=key, tool_name=tool, timestamp=at
        )
        self._calls[key] = tool

    def _result(
        self,
        identity: object,
        error: object,
        at: datetime | None,
        *,
        name: object = None,
        content: object = "",
    ) -> None:
        key = message_identity(identity)
        tool = self._calls.get(key)
        if type(error) is not bool:
            raise TraceRefused()
        if tool is None or (name is not None and name != tool):
            self.writer.gap()
            content = ""
        elif tool.casefold() in _PROCESS_TOOLS:
            content = ""
        self.writer.append(
            "tool",
            "tool_result",
            _text(content),
            call_id=key,
            tool_name=tool or (message_identity(name) if name is not None else None),
            is_error=error,
            timestamp=at,
        )
        self._calls.pop(key, None)

    def _message(
        self, message: CompletedMessage, at: datetime | None, *, terminal: bool = False
    ) -> None:
        self._pending.discard(message.message_id)
        data = message.text.encode()
        candidate = terminal or message.phase not in ("commentary", "partial_answer")
        observed = sha256(data).digest(), candidate
        previous = self._messages.get(message.message_id)
        if previous is not None:
            if terminal and previous == observed:
                return
            self.writer.gap()
            if not terminal:
                return
        self._messages[message.message_id] = observed
        self.writer.append(
            "assistant",
            "candidate" if candidate else "message",
            (data,),
            timestamp=at,
        )

    def codex(self, notice: Notification) -> None:
        if not self._accept("codex"):
            return
        try:
            self._codex(notice)
        except (MessageRefused, ToolRefused, TurnError, TraceRefused, UnicodeError):
            self.writer.gap()

    def _codex(self, notice: Notification) -> None:
        if notice.method not in (
            "item/started",
            "item/completed",
            "item/agentMessage/delta",
            "turn/completed",
        ):
            return
        params = object_fields(notice.params)
        if params.get("threadId") != self._thread:
            raise TraceRefused()
        at = _instant(notice.emitted_at_ms)
        if notice.method == "turn/completed":
            terminal = terminal_observation(params, self._thread)
            if terminal.turn_id != self._turn:
                raise TraceRefused()
            if terminal.final_message is not None:
                self._message(terminal.final_message, at, terminal=True)
            self._done = True
            if terminal.status != "completed":
                self.writer.gap()
            return
        if params.get("turnId") != self._turn:
            raise TraceRefused()
        if notice.method == "item/agentMessage/delta":
            self._pending.add(message_identity(params.get("itemId")))
            return
        message = decode_completed_message(notice, max_text_bytes=FRAME_BYTES)
        if message is not None:
            self._message(message, at)
            return
        item = object_fields(params.get("item"))
        kind = item.get("type")
        started = notice.method == "item/started"
        tool = decode_tool(notice)
        if tool is not None:
            if started:
                self._call(tool.item_id, tool.kind, at)
            else:
                failed = tool.status in (
                    "failed",
                    "declined",
                ) or tool.exit_code not in (None, 0)
                self._result(tool.item_id, failed, at, name=tool.kind)
        elif kind in ("mcpToolCall", "pluginToolCall", "dynamicToolCall"):
            key = item.get("callId", item.get("id"))
            if started:
                self._call(key, item.get("tool"), at)
            else:
                failed = item.get("status") in ("failed", "declined") or (
                    item.get("success") is False or item.get("error") is not None
                )
                result = item.get("result")
                if isinstance(result, dict):
                    failed |= cast("dict[str, object]", result).get("isError") is True
                self._result(key, failed, at, name=item.get("tool"))
        elif not started:
            if kind == "userMessage":
                if self._media:
                    return
                self.writer.append(
                    "user", "message", _text(item.get("content")), timestamp=at
                )
            elif kind == "function_call":
                self._call(item.get("call_id"), item.get("name"), at)
            elif kind == "function_call_output":
                self._result(
                    item.get("call_id"),
                    item.get("is_error", False),
                    at,
                    content=item.get("output", ""),
                )
            elif kind not in ("reasoning", "plan"):
                self.writer.gap()

    def pi(self, event: JsonObject) -> None:
        if not self._accept("pi"):
            return
        try:
            self._pi(event)
        except (MessageRefused, PersonalTurnError, TraceRefused, UnicodeError):
            self.writer.gap()

    def _pi(self, event: JsonObject) -> None:
        kind = event.get("type")
        if kind == "agent_settled":
            self._done = True
            if event.get("aborted") is not False:
                self.writer.gap()
            return
        if kind == "message_update":
            self._pending.add("assistant")
            return
        if kind != "message_end":
            if kind == "session":
                version = event.get("version")
                if type(version) is not int or version != 3:
                    self._done = True
                    raise TraceRefused()
            elif kind not in (
                "agent_start",
                "agent_end",
                "turn_start",
                "turn_end",
                "message_start",
                "tool_execution_start",
                "tool_execution_update",
                "tool_execution_end",
            ):
                self.writer.gap()
            return
        message = event.get("message")
        if not isinstance(message, dict):
            raise TraceRefused()
        role = message.get("role")
        content = message.get("content")
        at = _instant(message.get("timestamp"))
        if role == "assistant":
            require_assistant_identity(message, team=self.team)
            self._pending.discard("assistant")
            blocks = _blocks(content)
            calls = [block for block in blocks if block.get("type") == "toolCall"]
            if not calls and (
                message.get("stopReason") != "stop"
                or message.get("rawStopReason") != "completed"
                or "errorMessage" in message
            ):
                self.writer.gap()
            if any(
                block.get("type") not in ("text", "thinking", "toolCall")
                for block in blocks
            ):
                self.writer.gap()
            if any(block.get("type") == "text" for block in blocks):
                self.writer.append(
                    "assistant",
                    "message" if calls else "candidate",
                    _text(content),
                    timestamp=at,
                )
            for call in calls:
                self._call(call.get("id"), call.get("name"), at)
        elif role == "user":
            if self._media:
                return
            self.writer.append("user", "message", _text(content), timestamp=at)
        elif role == "toolResult":
            self._result(
                message.get("toolCallId"),
                message.get("isError"),
                at,
                name=message.get("toolName"),
                content=content,
            )
        elif role != "system":
            self.writer.gap()

    def _claude(self, event: JsonObject) -> None:
        if not self._accept("claude"):
            return
        stamp = event.get("timestamp")
        at = datetime.fromisoformat(stamp) if isinstance(stamp, str) else None
        kind = event.get("type")
        if kind == "result":
            self._done = True
            text = event.get("result")
            output = event.get("structured_output")
            if isinstance(text, str) and text:
                candidate = text.encode()
            elif isinstance(output, dict):
                candidate = canonical_bytes(output)
            else:
                raise TraceRefused()
            self.writer.append("assistant", "candidate", (candidate,), timestamp=at)
            return
        if kind not in ("assistant", "user"):
            return
        content = object_fields(event.get("message")).get("content")
        for block in _blocks(content):
            operation = block.get("type")
            if kind == "assistant" and operation == "text":
                self.writer.append(
                    "assistant", "message", _text(block.get("text")), timestamp=at
                )
            elif kind == "assistant" and operation == "tool_use":
                self._call(block.get("id"), block.get("name"), at)
            elif kind == "user" and operation == "tool_result":
                self._result(
                    block.get("tool_use_id"),
                    block.get("is_error", False),
                    at,
                    content=block.get("content", ""),
                )

    def finish(self) -> AttemptTrace:
        if not self._done or self._pending or self._calls:
            self.writer.gap()
        return self.writer.finish()
