import asyncio
import json
import math
import re
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, cast

from kora.plugins.harness.trace_capture import begin_codex, observe_stdout

if TYPE_CHECKING:
    from kora.protocols.harness import NativeLaunchReader, NativeLaunchWriter

BeforeWrite = Callable[[], Awaitable[None] | None]
MODERATION_METADATA_METHOD = "turn/moderationMetadata"
READ_SIZE = 8192
MAX_ENCODING_DEPTH = 64
MAX_DECODING_DEPTH = 64
JSON_STRUCTURE = re.compile(rb'["\[\]{}\\]')
MAX_ENCODING_INTEGER_BITS = 1024
MAX_DECODING_INTEGER_DIGITS = 1024
MIN_RPC_INTEGER: int = -(1 << 63)
MAX_RPC_INTEGER: int = (1 << 63) - 1


class RpcFailure(StrEnum):
    BUSY = "rpc_busy"
    UNUSABLE = "rpc_unusable"
    DEADLINE = "rpc_deadline"
    DISCONNECTED = "rpc_disconnected"
    TRUNCATED = "rpc_truncated"
    FRAME_LIMIT = "rpc_frame_limit"
    MESSAGE_LIMIT = "rpc_message_limit"
    INVALID_FRAME = "rpc_invalid_frame"
    INVALID_OUTBOUND = "rpc_invalid_outbound"
    UNEXPECTED_REPLY = "rpc_unexpected_reply"
    REQUEST_ID = "rpc_request_id"
    OBSERVER_REFUSED = "rpc_observer_refused"
    SERVER_REQUEST = "rpc_server_request"
    DECLINE_STOPPED = "rpc_decline_stopped"
    REMOTE_ERROR = "rpc_remote_error"


class RpcError(Exception):
    def __init__(self, reason: RpcFailure) -> None:
        self.reason = reason
        super().__init__(reason.value)


@dataclass(frozen=True)
class Notification:
    method: str
    params: object
    emitted_at_ms: int | None


@dataclass(frozen=True)
class Reply:
    request_id: int
    result: object
    refused: bool


@dataclass(frozen=True, repr=False, slots=True)
class ServerRequest:
    request_id: int
    method: str
    params: dict[str, object]


@dataclass(frozen=True, repr=False, slots=True)
class DeclineControl:
    stop: asyncio.Event
    seen_request_ids: set[int]
    observe: Callable[[Notification], None]
    match: Callable[[ServerRequest], None]
    resolve: Callable[[Notification], int | None]
    require_live: Callable[[], None]


@dataclass(frozen=True, repr=False)
class ControlRequest:
    requested: asyncio.Event
    method: str
    params: dict[str, object]
    accept: Callable[[object], None]


def unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError
        result[key] = value
    return result


def finite_number(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError
    return value


def bounded_integer(text: str) -> int:
    if len(text) > MAX_DECODING_INTEGER_DIGITS:
        raise ValueError
    return int(text)


def admits_json_depth(frame: bytes) -> bool:
    depth = 0
    in_string = False
    escaped_at = -1
    for match in JSON_STRUCTURE.finditer(frame):
        position = match.start()
        if position == escaped_at:
            continue
        token = match[0]
        if token == b'"':
            in_string = not in_string
        elif in_string:
            if token == b"\\":
                escaped_at = position + 1
        elif token in (b"[", b"{"):
            depth += 1
            if depth > MAX_DECODING_DEPTH:
                return False
        elif token in (b"]", b"}"):
            depth -= 1
            if depth < 0:
                return False
    return True


def decode_object(frame: bytes) -> dict[str, object] | None:
    if not admits_json_depth(frame):
        return None
    try:
        value: object = json.loads(
            frame.decode("utf-8"),
            object_pairs_hook=unique_object,
            parse_float=finite_number,
            parse_int=bounded_integer,
            parse_constant=finite_number,
        )
    except (ValueError, RecursionError):
        return None
    return cast("dict[str, object]", value) if isinstance(value, dict) else None


def rpc_integer(value: object) -> bool:
    return type(value) is int and MIN_RPC_INTEGER <= value <= MAX_RPC_INTEGER


def remote_error(value: object) -> bool:
    if not isinstance(value, dict):
        return False
    fields = cast("dict[str, object]", value)
    return (
        fields.keys() <= {"code", "message", "data"}
        and rpc_integer(fields.get("code"))
        and isinstance(fields.get("message"), str)
    )


def decode_message(
    frame: bytes, *, allow_server_request: bool = False
) -> Notification | Reply | ServerRequest:
    fields = decode_object(frame)
    if fields is None or fields.get("jsonrpc", "2.0") != "2.0":
        raise RpcError(RpcFailure.INVALID_FRAME)
    method = fields.get("method")
    if isinstance(method, str) and method:
        if "id" in fields:
            request_id = fields["id"]
            params = fields.get("params")
            if (
                allow_server_request
                and fields.keys() <= {"jsonrpc", "id", "method", "params"}
                and rpc_integer(request_id)
                and isinstance(params, dict)
            ):
                return ServerRequest(
                    cast("int", request_id), method, cast("dict[str, object]", params)
                )
            raise RpcError(RpcFailure.SERVER_REQUEST)
        emitted_at_ms = fields.get("emittedAtMs")
        if fields.keys() <= {"jsonrpc", "method", "params", "emittedAtMs"} and (
            emitted_at_ms is None or rpc_integer(emitted_at_ms)
        ):
            return Notification(
                method, fields.get("params"), cast("int | None", emitted_at_ms)
            )
    request_id = fields.get("id")
    if rpc_integer(request_id):
        request_id = cast("int", request_id)
        if "result" in fields and fields.keys() <= {"jsonrpc", "id", "result"}:
            return Reply(request_id, fields["result"], refused=False)
        if fields.keys() <= {"jsonrpc", "id", "error"} and remote_error(
            fields.get("error")
        ):
            return Reply(request_id, None, refused=True)
    raise RpcError(RpcFailure.INVALID_FRAME)


def admit_encoding(value: object, remaining: int, depth: int) -> int:
    if remaining < 1:
        raise RpcError(RpcFailure.FRAME_LIMIT)
    if depth > MAX_ENCODING_DEPTH:
        raise RpcError(RpcFailure.INVALID_OUTBOUND)
    if value is None or value is True:
        size = 4
    elif value is False:
        size = 5
    elif type(value) is int:
        if value.bit_length() > MAX_ENCODING_INTEGER_BITS:
            raise RpcError(RpcFailure.INVALID_OUTBOUND)
        size = len(str(value))
    elif type(value) is float and math.isfinite(value):
        size = len(repr(value))
    elif type(value) is str:
        size = len(value) + 2
    elif type(value) is list:
        items = cast("list[object]", value)
        remaining -= 2 + max(len(items) - 1, 0)
        for item in items:
            remaining = admit_encoding(item, remaining, depth + 1)
        size = 0
    elif type(value) is dict:
        entries = cast("dict[object, object]", value)
        remaining -= 2 + len(entries) + max(len(entries) - 1, 0)
        for key, item in entries.items():
            if type(key) is not str:
                raise RpcError(RpcFailure.INVALID_OUTBOUND)
            remaining = admit_encoding(key, remaining, depth + 1)
            remaining = admit_encoding(item, remaining, depth + 1)
        size = 0
    else:
        raise RpcError(RpcFailure.INVALID_OUTBOUND)
    if size > remaining:
        raise RpcError(RpcFailure.FRAME_LIMIT)
    return remaining - size


def encode_frame(message: dict[str, object], limit: int) -> bytes:
    admit_encoding(message, limit, 0)
    try:
        payload = json.dumps(
            message, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        ).encode("utf-8")
    except (ValueError, RecursionError):
        payload = b""
    if not payload:
        raise RpcError(RpcFailure.INVALID_OUTBOUND)
    if len(payload) > limit:
        raise RpcError(RpcFailure.FRAME_LIMIT)
    return payload + b"\n"


class AppServerRpc:
    def __init__(
        self,
        reader: "NativeLaunchReader",
        writer: "NativeLaunchWriter",
        *,
        clock: Callable[[], float],
        next_request_id: Callable[[], int],
        max_frame_bytes: int,
        max_messages: int,
        max_read_bytes: int = READ_SIZE,
    ) -> None:
        if max_frame_bytes < 1 or max_messages < 1 or max_read_bytes < 1:
            raise ValueError("invalid app-server RPC budget")
        self._clock = clock
        self._reader = reader
        self._writer = writer
        self._max_frame_bytes = max_frame_bytes
        self._read_size = min(READ_SIZE, max_read_bytes)
        self._remaining_messages = max_messages
        self._lookahead = b""
        self._next_request_id = next_request_id
        self._used_request_ids: set[int] = set()
        self._busy = False
        self._unusable = False
        self._turn_start_pending = False

    @property
    def turn_start_pending(self) -> bool:
        return self._turn_start_pending

    def check_deadline(self, deadline: float) -> None:
        if self._clock() >= deadline:
            raise RpcError(RpcFailure.DEADLINE)

    def snapshot_object(self, value: dict[str, object]) -> dict[str, object]:
        document = decode_object(encode_frame(value, self._max_frame_bytes)[:-1])
        if document is None:
            raise RpcError(RpcFailure.INVALID_OUTBOUND)
        return document

    @asynccontextmanager
    async def _operation(self, deadline: float) -> AsyncGenerator[None]:
        if self._unusable:
            raise RpcError(RpcFailure.UNUSABLE)
        if self._busy:
            raise RpcError(RpcFailure.BUSY)
        self._busy = True
        completed = False
        timeout = asyncio.timeout_at(deadline)
        try:
            async with timeout:
                self.check_deadline(deadline)
                yield
                self.check_deadline(deadline)
            completed = True
        except TimeoutError:
            if not timeout.expired():
                raise
        else:
            return
        finally:
            self._busy = False
            if not completed:
                self._unusable = True
                self._lookahead = b""
                self._used_request_ids.clear()
        raise RpcError(RpcFailure.DEADLINE)

    async def _read_line(
        self, deadline: float, after_read: Callable[[], None] | None
    ) -> bytes:
        frame = bytearray()
        chunk = self._lookahead
        self._lookahead = b""
        while True:
            self.check_deadline(deadline)
            if not chunk:
                allowance = self._max_frame_bytes - len(frame) + 1
                chunk = await self._read_chunk(
                    min(self._read_size, allowance), after_read
                )
                if not chunk:
                    raise RpcError(
                        RpcFailure.TRUNCATED if frame else RpcFailure.DISCONNECTED
                    )
            newline = chunk.find(b"\n")
            if newline >= 0:
                self._lookahead = chunk[newline + 1 :]
                frame.extend(chunk[:newline])
                return bytes(frame)
            frame.extend(chunk)
            if len(frame) > self._max_frame_bytes:
                raise RpcError(RpcFailure.FRAME_LIMIT)
            chunk = b""

    async def _read_chunk(
        self, size: int, after_read: Callable[[], None] | None
    ) -> bytes:
        try:
            chunk = await self._reader.read(size)
        except OSError:
            chunk = None
        if after_read is not None:
            after_read()
        if chunk is None:
            raise RpcError(RpcFailure.DISCONNECTED)
        return chunk

    def _require_observation_capacity(self) -> None:
        if not self._remaining_messages:
            raise RpcError(RpcFailure.MESSAGE_LIMIT)

    async def _read_ready(self, deadline: float, *, terminal: bool = False) -> bool:
        self.check_deadline(deadline)
        if not terminal:
            self._require_observation_capacity()
        try:
            async with asyncio.timeout(0):
                chunk = await self._read_chunk(
                    min(self._read_size, self._max_frame_bytes + 1), None
                )
        except TimeoutError:
            return False
        if not chunk:
            if terminal:
                return False
            raise RpcError(RpcFailure.DISCONNECTED)
        self._lookahead = chunk
        return True

    async def _receive_message(
        self,
        deadline: float,
        *,
        allow_server_request: bool = False,
        after_read: Callable[[], None] | None = None,
    ) -> Notification | Reply | ServerRequest:
        self._require_observation_capacity()
        frame = await self._read_line(deadline, after_read)
        self.check_deadline(deadline)
        message = decode_message(frame, allow_server_request=allow_server_request)
        self.check_deadline(deadline)
        if (
            isinstance(message, Notification)
            and message.method != MODERATION_METADATA_METHOD
        ):
            observe_stdout(frame)
        self._remaining_messages -= 1
        return message

    async def _receive(self, deadline: float) -> Notification | Reply:
        message = await self._receive_message(deadline)
        if isinstance(message, ServerRequest):
            raise RpcError(RpcFailure.SERVER_REQUEST)
        return message

    async def _send(
        self,
        message: dict[str, object],
        deadline: float,
        before_write: BeforeWrite | None = None,
    ) -> None:
        frame = encode_frame(message, self._max_frame_bytes)
        self.check_deadline(deadline)
        if before_write is not None:
            pending = before_write()
            if pending is not None:
                await pending
                self.check_deadline(deadline)
        if message.get("method") == "turn/start":
            self._turn_start_pending = True
            begin_codex()
        try:
            self._writer.write(frame)
            await self._writer.drain()
        except OSError:
            raise RpcError(RpcFailure.DISCONNECTED) from None

    async def _request(
        self,
        method: str,
        params: dict[str, object],
        deadline: float,
        before_write: BeforeWrite | None = None,
    ) -> int:
        self._require_observation_capacity()
        request_id = self._next_request_id()
        if not rpc_integer(request_id) or request_id in self._used_request_ids:
            raise RpcError(RpcFailure.REQUEST_ID)
        self._used_request_ids.add(request_id)
        await self._send(
            {"id": request_id, "method": method, "params": params},
            deadline,
            before_write,
        )
        return request_id

    @staticmethod
    def _notification(message: Notification | Reply) -> Notification:
        if isinstance(message, Reply):
            raise RpcError(RpcFailure.UNEXPECTED_REPLY)
        return message

    @staticmethod
    def _dispatch(
        message: Notification, observe: Callable[[Notification], bool | None]
    ) -> None:
        if observe(message) is False:
            raise RpcError(RpcFailure.OBSERVER_REFUSED)

    async def call(
        self,
        method: str,
        params: dict[str, object],
        *,
        deadline: float,
        observe: Callable[[Notification], bool | None],
        observe_before_send: Callable[[Notification], bool | None] | None = None,
        before_write: BeforeWrite | None = None,
        check_buffered: bool = False,
    ) -> object:
        async with self._operation(deadline):
            observe_buffered = (
                observe if observe_before_send is None else observe_before_send
            )
            while self._lookahead or (
                check_buffered and await self._read_ready(deadline)
            ):
                message_before_request = self._notification(
                    await self._receive(deadline)
                )
                self._dispatch(message_before_request, observe_buffered)
            request_id = await self._request(method, params, deadline, before_write)
            while isinstance(message := await self._receive(deadline), Notification):
                self._dispatch(message, observe)
            if message.request_id != request_id:
                raise RpcError(RpcFailure.UNEXPECTED_REPLY)
        if method == "turn/start":
            self._turn_start_pending = False
        if message.refused:
            raise RpcError(RpcFailure.REMOTE_ERROR)
        return message.result

    async def observe_trailing(
        self,
        *,
        deadline: float,
        observe: Callable[[Notification], bool | None],
    ) -> None:
        async with self._operation(deadline):
            while self._lookahead or await self._read_ready(deadline, terminal=True):
                message = self._notification(await self._receive(deadline))
                self._dispatch(message, observe)

    async def receive_until(
        self,
        *,
        deadline: float,
        observe: Callable[[Notification], bool | None],
        complete: Callable[[], bool],
        control: ControlRequest,
    ) -> None:
        async with self._operation(deadline):
            requested = asyncio.create_task(
                control.requested.wait(), name="codex-rpc-stop"
            )
            reading: asyncio.Task[Notification | Reply] | None = None
            request_id: int | None = None
            acknowledged = False
            try:
                while not complete() or (request_id is not None and not acknowledged):
                    self.check_deadline(deadline)
                    if reading is None:
                        reading = asyncio.create_task(
                            self._receive(deadline), name="codex-rpc-read"
                        )
                    pending: set[asyncio.Task[object]] = {reading}
                    if request_id is None and not complete():
                        pending.add(requested)
                    await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                    if reading.done():
                        message = reading.result()
                        reading = None
                        if isinstance(message, Notification):
                            self._dispatch(message, observe)
                        else:
                            if message.request_id != request_id or acknowledged:
                                raise RpcError(RpcFailure.UNEXPECTED_REPLY)
                            if message.refused:
                                raise RpcError(RpcFailure.REMOTE_ERROR)
                            control.accept(message.result)
                            acknowledged = True
                    if request_id is None and requested.done() and not complete():
                        request_id = await self._request(
                            control.method, control.params, deadline
                        )
            finally:
                owned: list[asyncio.Task[object]] = [requested]
                if reading is not None:
                    owned.append(reading)
                for task in owned:
                    task.cancel()
                await asyncio.gather(*owned, return_exceptions=True)

    def _require_decline_live(self, control: DeclineControl) -> None:
        if control.stop.is_set():
            raise RpcError(RpcFailure.DECLINE_STOPPED)
        control.require_live()

    async def _decline_with_read_ahead(
        self,
        pending: ServerRequest,
        control: DeclineControl,
        deadline: float,
        require_live: Callable[[], None],
    ) -> bool:
        self._require_observation_capacity()
        ahead = asyncio.create_task(
            self._read_chunk(
                min(self._read_size, self._max_frame_bytes + 1), require_live
            ),
            name="codex-rpc-read-ahead",
        )
        try:
            await asyncio.wait({ahead}, timeout=0)
            declined = not ahead.done()
            if declined:
                control.match(pending)
                await self._send(
                    {"id": pending.request_id, "result": {"decision": "decline"}},
                    deadline,
                    require_live,
                )
                require_live()
            chunk = await ahead
            if not chunk:
                raise RpcError(RpcFailure.DISCONNECTED)
            self._lookahead = chunk
            return declined
        finally:
            ahead.cancel()
            await asyncio.gather(ahead, return_exceptions=True)

    async def _receive_declining_turn(
        self,
        *,
        deadline: float,
        observe: Callable[[Notification], bool | None],
        complete: Callable[[], bool],
        control: DeclineControl,
    ) -> None:
        def require_live() -> None:
            self._require_decline_live(control)

        async with self._operation(deadline):
            pending: ServerRequest | None = None
            declined = False
            while not complete():
                require_live()
                if pending is not None and not self._lookahead:
                    declined = await self._decline_with_read_ahead(
                        pending, control, deadline, require_live
                    )
                    if declined:
                        pending = None
                message = await self._receive_message(
                    deadline, allow_server_request=True, after_read=require_live
                )
                require_live()
                if isinstance(message, ServerRequest):
                    if (
                        pending is not None
                        or declined
                        or message.request_id in control.seen_request_ids
                    ):
                        raise RpcError(RpcFailure.SERVER_REQUEST)
                    control.match(message)
                    control.seen_request_ids.add(message.request_id)
                    pending = message
                else:
                    notification = self._notification(message)
                    control.observe(notification)
                    resolved = control.resolve(notification)
                    if resolved is not None:
                        control.seen_request_ids.add(resolved)
                        if pending is not None and pending.request_id == resolved:
                            pending = None
                    self._dispatch(notification, observe)

    async def notify(
        self,
        method: str,
        *,
        deadline: float,
        before_write: Callable[[], None] | None = None,
    ) -> None:
        async with self._operation(deadline):
            await self._send({"method": method}, deadline, before_write)

    async def receive(
        self,
        *,
        deadline: float,
        observe: Callable[[Notification], bool | None] | None = None,
    ) -> Notification:
        async with self._operation(deadline):
            notification = self._notification(await self._receive(deadline))
            if observe is not None:
                self._dispatch(notification, observe)
            return notification
