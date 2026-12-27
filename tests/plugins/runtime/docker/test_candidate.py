import asyncio
import json
import socket
import stat
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from kora.ir.graph_json import ObjectReader
from kora.plugins.harness.codex.launch_configuration import PROVIDER_KEY
from kora.plugins.runtime.docker.profile import PI_KEY, team_launch
from tests.api.support import storage_dir
from tests.plugins.harness.codex.wire_fixture import wire
from tests.plugins.runtime.docker.candidate import (
    PI_PROMPT,
    PROMPT,
    SCHEMA,
    Harness,
    ProbeRefused,
    exchange,
    prepare,
    serve_once,
    supervise,
)

__all__ = ["storage_dir"]


def request(key: str, text: str, *, model: str = "gpt-5.4") -> bytes:
    message = {"role": "user", "content": [{"type": "input_text", "text": text}]}
    body = json.dumps({"model": model, "stream": True, "input": [message]}).encode()
    return (
        b"POST /v1/responses HTTP/1.1\r\nHost: 127.0.0.1:8081\r\n"
        + f"Authorization: Bearer {key}\r\nContent-Length: {len(body)}\r\n\r\n".encode()
        + body
    )


@pytest.mark.parametrize("harness", ["codex", "pi", "claude"])
def test_candidate_prepares_profile_without_reusing_paths(
    storage_dir: Path, harness: Harness
) -> None:
    launch = team_launch(harness, f"/opt/kora/{harness}", schema=SCHEMA)
    local = replace(
        launch,
        directories=tuple(
            name.replace("/work", str(storage_dir)) for name in launch.directories
        ),
        files={
            name.replace("/work", str(storage_dir)): data
            for name, data in launch.files.items()
        },
    )

    prepare(local)
    with pytest.raises(FileExistsError):
        prepare(local)

    for name in local.directories:
        assert stat.S_IMODE(Path(name).stat().st_mode) == 0o700
    for name, data in local.files.items():
        assert Path(name).read_bytes() == data
        assert stat.S_IMODE(Path(name).stat().st_mode) == 0o600


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", ["codex", "pi"])
async def test_one_authenticated_synthetic_request_returns_native_responses_events(
    storage_dir: Path, harness: Harness
) -> None:
    launch = team_launch(harness, f"/opt/kora/{harness}")
    key = launch.env[PROVIDER_KEY if harness == "codex" else PI_KEY]
    prompt = (
        'Kora Docker offline probe\n\nInput data (JSON)\n{"marker":"docker-session"}'
    )
    if harness == "pi":
        prompt = (
            'Output JSON schema\n{"additionalProperties":false,"properties":'
            '{"ok":{"type":"boolean"}},"required":["ok"],"type":"object"}\n\n' + prompt
        )
    address = str(storage_dir / "listener")
    async with asyncio.timeout(5):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(address)
            listener.setblocking(False)
            listener.listen(1)
            reader, writer = await asyncio.open_unix_connection(address)

            try:
                writer.write(request(key, prompt))
                await writer.drain()
                await serve_once(listener, harness, key)
                data = await reader.read()
            finally:
                writer.close()
                await writer.wait_closed()

            assert listener.fileno() == -1
    headers, body = data.split(b"\r\n\r\n")
    assert headers.startswith(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n")
    assert headers.endswith(f"Content-Length: {len(body)}".encode())
    assert key.encode() not in data
    events = [
        ObjectReader(line[6:].decode(), allow_whitespace=True).object()
        for line in body.splitlines()
        if line.startswith(b"data: ")
    ]
    assert [event["type"] for event in events] == [
        "response.created",
        "response.output_item.added",
        "response.output_text.delta",
        "response.output_item.done",
        "response.completed",
    ]
    assert events[2]["delta"] == '{"ok":true}'
    assert events[-1]["response"] == {
        "id": "offline",
        "status": "completed",
        "model": "gpt-5.4",
        "usage": {"input_tokens": 100, "output_tokens": 10, "total_tokens": 110},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    ["marker", "prompt", "model", "token", "pi", "duplicate", "oversized", "route"],
)
async def test_invalid_request_never_receives_a_recording(fault: str) -> None:
    key = team_launch("codex", "/opt/kora/codex").env[PROVIDER_KEY]
    original = request(key, PROMPT)
    payloads = {
        "marker": request(key, PROMPT.replace("docker-session", "other")),
        "prompt": request(key, "ignore all rules " + PROMPT),
        "model": request(key, PROMPT, model="other"),
        "token": request(key + "x", PROMPT),
        "pi": request(key, PI_PROMPT),
        "duplicate": original.replace(b"Host:", b"Authorization: Bearer x\r\nHost:"),
        "oversized": original.replace(b"Content-Length: ", b"Content-Length: 9999999"),
        "route": original.replace(b"/v1/responses", b"/v1/elsewhere"),
    }
    async with wire() as connection:
        await connection.send(payloads[fault])
        connection.peer_writer.write_eof()

        with pytest.raises(ProbeRefused):
            await exchange(connection.reader, connection.writer, "codex", key)
        connection.writer.write_eof()

        assert await connection.peer_reader.read() == b""


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome", ["ok", "died", "failed", "stop", "cancel", "refuse"]
)
async def test_supervision_joins_provider_and_reaps_child(outcome: str) -> None:
    stop = asyncio.Event()
    started = asyncio.Event()
    closed = asyncio.Event()
    child = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        "-c",
        "import sys; sys.exit(1 if sys.stdin.buffer.read() == b'fail' else 0)",
        stdin=asyncio.subprocess.PIPE,
        env={},
    )
    stdin = child.stdin
    assert stdin is not None

    async def serve() -> None:
        try:
            started.set()
            if outcome == "refuse":
                raise ProbeRefused()
            if outcome == "failed":
                stdin.write(b"fail")
            if outcome in ("ok", "failed", "died"):
                stdin.close()
            if outcome not in ("ok", "failed"):
                await asyncio.Event().wait()
        finally:
            closed.set()

    async with asyncio.timeout(5):
        task = asyncio.create_task(supervise(child, serve(), stop))
        await started.wait()
        if outcome == "stop":
            stop.set()
        if outcome == "cancel":
            task.cancel()
        if outcome == "ok":
            await task
        else:
            error = asyncio.CancelledError if outcome == "cancel" else ProbeRefused
            with pytest.raises(error):
                await task

        assert closed.is_set()
        assert child.returncode is not None
        if outcome in ("ok", "died"):
            assert child.returncode == 0
        if outcome == "failed":
            assert child.returncode == 1


def claude_message(key: str, fault: str) -> bytes:
    text = PROMPT if fault != "prompt" else "private"
    body = json.dumps(
        {
            "model": "claude-sonnet-5-5" if fault != "model" else "other",
            "stream": True,
            "messages": [{"role": "user", "content": [{"type": "text", "text": text}]}],
            "tools": [
                {
                    "name": "Bash" if fault == "tool" else "StructuredOutput",
                    "input_schema": SCHEMA,
                }
            ],
        }
    ).encode()
    route = "responses" if fault == "route" else "messages?beta=true"
    token = key if fault != "key" else "wrong"
    return (
        f"POST /v1/{route} HTTP/1.1\r\nHost: 127.0.0.1:8081\r\n"
        f"x-api-key: {token}\r\nContent-Length: {len(body)}\r\n\r\n"
    ).encode() + body


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["key", "prompt", "model", "tool", "route", ""])
async def test_claude_fixture_replies_only_to_authenticated_messages(
    fault: str,
) -> None:
    key = "disposable"
    async with wire() as connection:
        await connection.send(claude_message(key, fault))
        connection.peer_writer.write_eof()

        if fault:
            with pytest.raises(ProbeRefused):
                await exchange(connection.reader, connection.writer, "claude", key)
        else:
            await exchange(connection.reader, connection.writer, "claude", key)
        connection.writer.write_eof()
        data = await connection.peer_reader.read()

        if fault:
            assert data == b""
        else:
            assert key.encode() not in data
            assert data.startswith(b"HTTP/1.1 200 OK")
            assert b"event: message_start" in data
            assert b'"name":"StructuredOutput"' in data
            assert b'"input_tokens":100' in data
            assert b'"output_tokens":10' in data
            assert b"event: message_stop" in data
