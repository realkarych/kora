import json
import threading
from collections.abc import Callable
from errno import EBADF, ENOTCONN
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socket import SHUT_RD, socket
from time import monotonic
from typing import Final, cast

KEY: Final[str] = "fixture-key-value"
BODY_LIMIT: Final[int] = 8_000_000
STOP_SECONDS: Final[float] = 5.0


def sse(events: list[tuple[str, dict[str, object]]]) -> bytes:
    chunks = [
        f"event: {name}\ndata: {json.dumps(payload, separators=(',', ':'))}\n\n"
        for name, payload in events
    ]
    return "".join(chunks).encode("ascii")


def tool_stream(
    model: str,
    name: str,
    payload: dict[str, object],
    index: int = 0,
    conversation: str = "",
    *,
    input_tokens: int = 8,
    output_tokens: int = 24,
) -> bytes:
    message: dict[str, object] = {
        "id": f"msg_scripted_tool_{conversation}{index}",
        "type": "message",
        "role": "assistant",
        "content": [],
        "model": model,
        "stop_reason": None,
        "stop_sequence": None,
        "usage": {"input_tokens": input_tokens, "output_tokens": 1},
    }
    return sse(
        [
            ("message_start", {"type": "message_start", "message": message}),
            (
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {
                        "type": "tool_use",
                        "id": f"toolu_scripted_{conversation}{index}",
                        "name": name,
                        "input": {},
                    },
                },
            ),
            (
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {
                        "type": "input_json_delta",
                        "partial_json": json.dumps(payload, separators=(",", ":")),
                    },
                },
            ),
            ("content_block_stop", {"type": "content_block_stop", "index": 0}),
            (
                "message_delta",
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "tool_use", "stop_sequence": None},
                    "usage": {"output_tokens": output_tokens},
                },
            ),
            ("message_stop", {"type": "message_stop"}),
        ]
    )


def end_stream(model: str, request_id: int = 0) -> bytes:
    message: dict[str, object] = {
        "id": f"msg_scripted_end_{request_id}",
        "type": "message",
        "role": "assistant",
        "content": [],
        "model": model,
        "stop_reason": None,
        "stop_sequence": None,
        "usage": {"input_tokens": 12, "output_tokens": 1},
    }
    return sse(
        [
            ("message_start", {"type": "message_start", "message": message}),
            (
                "content_block_start",
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "text", "text": ""},
                },
            ),
            (
                "content_block_delta",
                {
                    "type": "content_block_delta",
                    "index": 0,
                    "delta": {"type": "text_delta", "text": "done"},
                },
            ),
            ("content_block_stop", {"type": "content_block_stop", "index": 0}),
            (
                "message_delta",
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                    "usage": {"output_tokens": 4},
                },
            ),
            ("message_stop", {"type": "message_stop"}),
        ]
    )


def mapping(value: object) -> dict[str, object] | None:
    if not isinstance(value, dict):
        return None
    parsed: dict[str, object] = {}
    for key, item in cast("dict[object, object]", value).items():
        if not isinstance(key, str):
            return None
        parsed[key] = item
    return parsed


def objects(value: object) -> list[object] | None:
    if not isinstance(value, list):
        return None
    return list(cast("list[object]", value))


def tool_results(document: dict[str, object]) -> list[dict[str, object]]:
    found: list[dict[str, object]] = []
    for message in objects(document.get("messages")) or []:
        for block in objects((mapping(message) or {}).get("content")) or []:
            fields = mapping(block)
            if fields is not None and fields.get("type") == "tool_result":
                found.append(fields)
    return found


def publisher_message(
    document: dict[str, object], offered_calls: dict[str, str]
) -> None:
    assert document.get("mcp_servers", []) == []
    tools = objects(document.get("tools", []))
    assert tools is not None
    assert len(tools) <= 1
    for raw in tools:
        tool = mapping(raw)
        assert tool is not None
        assert tool.get("name") == "Write"
        assert tool.get("type", "custom") == "custom"
        assert mapping(tool.get("input_schema")) is not None
    messages = objects(document.get("messages"))
    assert messages is not None
    for raw in messages:
        message = mapping(raw)
        assert message is not None
        publisher_content(message.get("content"), offered_calls)


def publisher_content(content: object, offered_calls: dict[str, str]) -> None:
    if isinstance(content, str):
        return
    blocks = objects(content)
    assert blocks is not None
    for raw in blocks:
        block = mapping(raw)
        assert block is not None
        kind = block.get("type")
        if kind == "tool_use":
            identity = block.get("id")
            assert isinstance(identity, str)
            assert identity in offered_calls
            assert block.get("name") == offered_calls[identity]
        elif kind == "tool_result":
            identity = block.get("tool_use_id")
            assert isinstance(identity, str)
            assert identity in offered_calls
            publisher_content(block.get("content", ""), {})
        else:
            assert kind in (
                "text",
                "thinking",
                "redacted_thinking",
                "image",
                "document",
            )


class ScriptedState:
    def __init__(
        self,
        calls: list[tuple[str, dict[str, object]]],
        subagent_calls: list[tuple[str, dict[str, object]]] | None = None,
    ) -> None:
        self.calls = calls
        self.subagent_calls = [] if subagent_calls is None else subagent_calls
        self.server_tool_requests: list[list[str]] = []
        self.bodies: list[str] = []
        self.paths: list[str] = []
        self.clients: list[str] = []
        self.authorized: list[bool] = []
        self.lock = threading.Condition()
        self.messages_bodies: list[str | None] = []
        self.observe_cli: Callable[[], tuple[int, int]] | None = None
        self.original_cli: tuple[int, int] | None = None
        self.tool_responses: list[str] = []

    def observed_requests(self) -> tuple[list[str], list[str], int]:
        with self.lock:
            return list(self.bodies), list(self.clients), self.authorized.count(False)


class ScriptedServer(ThreadingHTTPServer):
    def __init__(self, state: ScriptedState) -> None:
        self.state = state
        self._requests: dict[socket, threading.Thread] = {}
        self._requests_lock = threading.Lock()
        super().__init__(("127.0.0.1", 0), ScriptedHandler)

    def process_request(
        self, request: socket | tuple[bytes, socket], client_address: tuple[str, int]
    ) -> None:
        if not isinstance(request, socket):
            raise TypeError("the scripted server requires a stream socket")
        thread = threading.Thread(
            target=self._serve_request, args=(request, client_address), daemon=True
        )
        with self._requests_lock:
            self._requests[request] = thread
        try:
            thread.start()
        except RuntimeError:
            with self._requests_lock:
                del self._requests[request]
            raise

    def _serve_request(self, request: socket, client_address: tuple[str, int]) -> None:
        try:
            self.process_request_thread(request, client_address)
        finally:
            with self._requests_lock:
                del self._requests[request]

    def stop_requests(self, deadline: float) -> None:
        with self._requests_lock:
            requests = tuple(self._requests.items())
        shutdown_failure: OSError | None = None
        for request, _ in requests:
            try:
                request.shutdown(SHUT_RD)
            except OSError as error:
                if error.errno not in (EBADF, ENOTCONN) and shutdown_failure is None:
                    shutdown_failure = error
        for _, thread in requests:
            thread.join(max(0.0, deadline - monotonic()))
        if any(thread.is_alive() for _, thread in requests):
            raise AssertionError("the scripted requests did not stop")
        if shutdown_failure is not None:
            raise shutdown_failure

    def wait_for_request_closure(self) -> None:
        deadline = monotonic() + STOP_SECONDS
        with self._requests_lock:
            requests = tuple(self._requests.values())
        for thread in requests:
            thread.join(max(0.0, deadline - monotonic()))
        with self._requests_lock:
            assert not self._requests


class ScriptedHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: object) -> None:
        return None

    def do_POST(self) -> None:
        server = self.server
        if not isinstance(server, ScriptedServer):
            self._send(500, b"", "text/plain")
            return
        host = self.client_address[0]
        authorized = self.headers.get("x-api-key") == KEY
        order = self._record(server, host, authorized)
        length_text = self.headers.get("content-length", "")
        if not length_text.isdecimal():
            self._send(400, b"", "text/plain")
            return
        length = int(length_text)
        if length > BODY_LIMIT:
            self._send(413, b"", "text/plain")
            return
        body = self.rfile.read(length)
        if len(body) != length:
            return
        try:
            decoded = body.decode("utf-8")
        except UnicodeDecodeError:
            self._send(400 if authorized else 401, b"", "text/plain")
            return
        with server.state.lock:
            server.state.bodies.append(decoded)
            if order is not None:
                server.state.messages_bodies[order] = decoded
        if not authorized:
            self._send(401, b"", "text/plain")
            return
        if self.path.partition("?")[0] == "/v1/messages/count_tokens":
            self._send(200, b'{"input_tokens":1}', "application/json")
            return
        if order is None:
            self._send(404, b"", "text/plain")
            return
        try:
            value: object = json.loads(body)
        except json.JSONDecodeError:
            self._send(400, b"", "text/plain")
            return
        parsed = mapping(value)
        if parsed is None or parsed.get("stream") is not True:
            self._send(400, b"", "text/plain")
            return
        model = parsed.get("model")
        if order == 0 and server.state.observe_cli is not None:
            original = server.state.observe_cli()
            with server.state.lock:
                server.state.original_cli = original
        model_name = model if isinstance(model, str) else "claude-sonnet-4-5"
        tools = [mapping(value) or {} for value in objects(parsed.get("tools")) or []]
        server_tools = sorted(
            name
            for tool in tools
            if tool.get("type") not in (None, "custom")
            and isinstance(name := tool.get("name"), str)
        )
        with server.state.lock:
            request_id = len(server.state.server_tool_requests)
            server.state.server_tool_requests.append(server_tools)
        has_client_tool = any(tool.get("type") in (None, "custom") for tool in tools)
        subagent = "cc_is_subagent=true" in json.dumps(parsed.get("system"))
        calls = server.state.subagent_calls if subagent else server.state.calls
        index = len(tool_results(parsed))
        if not has_client_tool or index >= len(calls):
            self._send(200, end_stream(model_name, request_id), "text/event-stream")
            return
        name, inputs = calls[index]
        payload = tool_stream(
            model_name, name, inputs, index, "subagent_" if subagent else ""
        )
        self._send(200, payload, "text/event-stream")
        if server.state.observe_cli is not None:
            with server.state.lock:
                server.state.tool_responses.append(name)

    def _record(
        self, server: ScriptedServer, host: str, authorized: bool
    ) -> int | None:
        messages = self.path.partition("?")[0] == "/v1/messages"
        with server.state.lock:
            server.state.paths.append(self.path)
            server.state.clients.append(host)
            server.state.authorized.append(authorized)
            if not messages:
                return None
            order = len(server.state.messages_bodies)
            server.state.messages_bodies.append(None)
            server.state.lock.notify_all()
            return order

    def _send(self, status: int, payload: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("content-type", content_type)
        self.send_header("content-length", str(len(payload)))
        self.send_header("connection", "close")
        self.end_headers()
        self.wfile.write(payload)


def serve(state: ScriptedState) -> tuple[ScriptedServer, threading.Thread, str]:
    server = ScriptedServer(state)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, f"http://127.0.0.1:{port}"


def stop_server(server: ScriptedServer, thread: threading.Thread) -> None:
    server.shutdown()
    deadline = monotonic() + STOP_SECONDS
    try:
        try:
            server.server_close()
        finally:
            server.stop_requests(deadline)
    finally:
        thread.join(max(0.0, deadline - monotonic()))
    if thread.is_alive():
        raise AssertionError("the scripted server did not stop")
