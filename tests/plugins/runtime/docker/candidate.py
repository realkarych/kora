import asyncio
import hmac
import json
import os
import signal
import socket
import sys
from collections.abc import Coroutine
from pathlib import Path
from typing import Literal

from kora.ir.graph_json import ObjectReader
from kora.ir.json import JsonObject, JsonValue
from kora.ir.vcs_ref_json import canonical_bytes
from kora.plugins.harness.claude.personal_stream import MODEL as CLAUDE_MODEL
from kora.plugins.harness.codex.launch_configuration import PROVIDER_KEY
from kora.plugins.runtime.docker.profile import (
    CLAUDE_KEY,
    MODEL,
    PI_KEY,
    WORKSPACE,
    DockerTeamLaunch,
    team_launch,
)
from tests.plugins.harness.claude.scripted_model import tool_stream

Harness = Literal["codex", "pi", "claude"]
KEYS = {"codex": PROVIDER_KEY, "pi": PI_KEY, "claude": CLAUDE_KEY}
PROMPT = 'Kora Docker offline probe\n\nInput data (JSON)\n{"marker":"docker-session"}'
SCHEMA: JsonObject = {
    "type": "object",
    "properties": {"ok": {"type": "boolean"}},
    "required": ["ok"],
    "additionalProperties": False,
}
PI_PROMPT = "Output JSON schema\n" + canonical_bytes(SCHEMA).decode() + "\n\n" + PROMPT
ADDRESS = ("127.0.0.1", 8081)
HEADER_LIMIT = 16_384
BODY_LIMIT = 1 << 20


class ProbeRefused(Exception):
    pass


def response() -> bytes:
    identity = {
        "type": "message",
        "id": "message",
        "role": "assistant",
        "phase": "final_answer",
    }
    text = '{"ok":true}'
    events: list[dict[str, object]] = [
        {"type": "response.created", "response": {"id": "offline"}},
        {
            "type": "response.output_item.added",
            "output_index": 0,
            "item": {**identity, "content": []},
        },
        {
            "type": "response.output_text.delta",
            "item_id": "message",
            "output_index": 0,
            "content_index": 0,
            "delta": text,
        },
        {
            "type": "response.output_item.done",
            "output_index": 0,
            "item": {**identity, "content": [{"type": "output_text", "text": text}]},
        },
        {
            "type": "response.completed",
            "response": {
                "id": "offline",
                "status": "completed",
                "model": MODEL,
                "usage": {
                    "input_tokens": 100,
                    "output_tokens": 10,
                    "total_tokens": 110,
                },
            },
        },
    ]
    body = "".join(
        f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events
    ).encode()
    return event_stream(body)


def event_stream(body: bytes) -> bytes:
    return (
        b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n"
        + f"Content-Length: {len(body)}\r\n\r\n".encode()
        + body
    )


def request_size(headers: bytes, key: str, harness: Harness) -> int:
    first, *lines = headers[:-4].split(b"\r\n")
    routes = (b"POST /v1/responses HTTP/1.1",)
    header, value_expected = b"authorization", b"Bearer " + key.encode()
    if harness == "claude":
        routes = (
            b"POST /v1/messages HTTP/1.1",
            b"POST /v1/messages?beta=true HTTP/1.1",
        )
        header, value_expected = b"x-api-key", key.encode()
    if len(headers) > HEADER_LIMIT or first not in routes:
        raise ProbeRefused()
    fields: dict[bytes, bytes] = {}
    for line in lines:
        name, colon, value = line.partition(b":")
        name = name.lower()
        if not colon or not name or name.strip() != name or name in fields:
            raise ProbeRefused()
        fields[name] = value.strip(b" \t")
    size = fields.get(b"content-length", b"")
    if (
        fields.get(b"host") != b"127.0.0.1:8081"
        or b"transfer-encoding" in fields
        or not key
        or not hmac.compare_digest(fields.get(header, b""), value_expected)
        or len(size) > 7
        or not size.isdigit()
        or not 0 < int(size) <= BODY_LIMIT
    ):
        raise ProbeRefused()
    return int(size)


def last(value: JsonValue) -> JsonObject:
    if not isinstance(value, list) or not value or not isinstance(value[-1], dict):
        raise ProbeRefused()
    return value[-1]


def claude_response(body: JsonObject) -> bytes:
    message = last(body.get("messages"))
    content = message.get("content")
    tools = body.get("tools")
    if (
        body.get("model") != CLAUDE_MODEL
        or body.get("stream") is not True
        or message.get("role") != "user"
        or not isinstance(tools, list)
        or len(tools) != 1
        or last(tools).get("name") != "StructuredOutput"
        or body.get("mcp_servers")
    ):
        raise ProbeRefused()
    if isinstance(content, list):
        text = last(content)
        if text.get("type") != "text":
            raise ProbeRefused()
        content = text.get("text")
    if content != PROMPT:
        raise ProbeRefused()
    return event_stream(
        tool_stream(
            CLAUDE_MODEL,
            "StructuredOutput",
            {"ok": True},
            input_tokens=100,
            output_tokens=10,
        )
    )


async def exchange(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    harness: Harness,
    key: str,
) -> None:
    size = request_size(await reader.readuntil(b"\r\n\r\n"), key, harness)
    payload = await reader.readexactly(size)
    body = ObjectReader(payload.decode(), allow_whitespace=True).object()
    if harness == "claude":
        writer.write(claude_response(body))
        await writer.drain()
        return
    message = last(body.get("input"))
    content = last(message.get("content"))
    if (
        body.get("model") != MODEL
        or body.get("stream") is not True
        or message.get("role") != "user"
        or content.get("type") != "input_text"
        or content.get("text") != (PI_PROMPT if harness == "pi" else PROMPT)
        or (harness == "pi" and body.get("tools"))
    ):
        raise ProbeRefused()
    writer.write(response())
    await writer.drain()


async def serve_once(listener: socket.socket, harness: Harness, key: str) -> None:
    connection, _ = await asyncio.get_running_loop().sock_accept(listener)
    listener.close()
    with connection:
        reader, writer = await asyncio.open_connection(
            sock=connection, limit=HEADER_LIMIT
        )
        try:
            await exchange(reader, writer, harness, key)
        finally:
            writer.close()
            await writer.wait_closed()


async def supervise(
    child: asyncio.subprocess.Process,
    provider: Coroutine[object, object, None],
    stop: asyncio.Event,
) -> None:
    serving = asyncio.create_task(provider)
    exiting = asyncio.create_task(child.wait())
    stopping = asyncio.create_task(stop.wait())
    try:
        async with asyncio.timeout(90):
            await asyncio.wait(
                (serving, exiting, stopping), return_when=asyncio.FIRST_COMPLETED
            )
            if stop.is_set() or not serving.done():
                raise ProbeRefused()
            serving.result()
            await asyncio.wait((exiting, stopping), return_when=asyncio.FIRST_COMPLETED)
            if stop.is_set() or exiting.result() != 0:
                raise ProbeRefused()
    finally:
        serving.cancel()
        stopping.cancel()
        try:
            if child.returncode is None:
                child.terminate()
                if not (await asyncio.wait((exiting,), timeout=2))[0]:
                    child.kill()
        except ProcessLookupError:
            pass
        await asyncio.gather(serving, exiting, stopping, return_exceptions=True)


def prepare(launch: DockerTeamLaunch) -> None:
    for directory in launch.directories:
        Path(directory).mkdir(mode=0o700)
    for name, data in launch.files.items():
        descriptor = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(descriptor, "wb") as file:
            file.write(data)


async def run(harness: Harness) -> None:
    if (
        os.uname().sysname != "Linux"
        or not sys.flags.isolated
        or os.geteuid() == 0
        or Path.cwd() != WORKSPACE
        or any(WORKSPACE.iterdir())
        or {name for _, name in socket.if_nameindex()} != {"lo"}
    ):
        raise ProbeRefused()
    if harness == "claude":
        expected = canonical_bytes(SCHEMA) + b"\n"
        with os.fdopen(os.dup(0), "rb", buffering=0) as stream:
            if stream.readline(len(expected)) != expected:
                raise ProbeRefused()
    launch = team_launch(harness, f"/opt/kora/{harness}", schema=SCHEMA)
    prepare(launch)
    key = launch.env[KEYS[harness]]
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGTERM, stop.set)
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.setblocking(False)
            listener.bind(ADDRESS)
            listener.listen(1)
            child = await asyncio.create_subprocess_exec(
                *launch.argv,
                cwd=launch.cwd,
                env=launch.env,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await supervise(child, serve_once(listener, harness, key), stop)
    finally:
        loop.remove_signal_handler(signal.SIGTERM)


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in ("codex", "pi", "claude"):
        raise SystemExit(78)
    try:
        asyncio.run(run(sys.argv[1]))
    except (
        ProbeRefused,
        OSError,
        ValueError,
        asyncio.IncompleteReadError,
        asyncio.LimitOverrunError,
    ):
        raise SystemExit(1) from None
