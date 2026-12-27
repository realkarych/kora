import asyncio
import json
import os
import socket
import sys
from pathlib import Path
from typing import cast

import pytest
from anyio import create_memory_object_stream
from mcp import types
from mcp.shared.message import ServerMessageMetadata, SessionMessage

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.client.settings import ClientSettings
from kora.conformance.capture import Capture, captured
from kora.db.connection import Database
from kora.ir.json import JsonObject, parse_json_object
from kora.mcp.results import MCP_COMPONENT
from kora.mcp.stdio import create_authoring_server
from kora.models.errors import ValidationDetails
from kora.observability import LoggingSettings
from tests.api.deployment_cases import (
    HARNESS,
    NAMESPACE,
    deployment_token,
    preparer,
    skeleton_ir,
    write_graph,
)
from tests.api.support import api_capture, application, deployment_services
from tests.cli.test_compile_command import (
    EXAMPLE,
    LIVE_CLAUDE_EXAMPLE,
    PRIVATE_FORMAT,
    compile_json,
    findings_from,
    live_claude_verifier,
    write_over_token_limit,
)
from tests.client.support import closed_origin, running_app
from tests.mcp.compile_peer import GatedCompiler
from tests.mcp.session import (
    DEADLINE_SECONDS,
    INITIALIZE,
    StdioSession,
    compile_parameters,
    start,
)
from tests.support.observability import FakeClock

__all__ = ["api_capture", "preparer"]

BUSY = "A graph compilation is already in progress."


@pytest.mark.asyncio
async def test_mcp_deploy_without_files(
    database: Database,
    preparer: DeploymentPreparer,
    api_capture: Capture,
    tmp_path: Path,
) -> None:
    token = await deployment_token(database, NAMESPACE)
    app = application(
        database, api_capture, deployment_services(database, preparer, HARNESS)
    )
    graph = write_graph(tmp_path, "skeleton.ir.json", skeleton_ir())
    refused = write_graph(tmp_path, "refused.ir.json", skeleton_ir(harness="claude"))

    async with running_app(app) as origin:
        session = await start(
            {"KORA_URL": origin, "KORA_MCP_TOKEN": token, "KORA_LOG_LEVEL": "DEBUG"}
        )
        listed = await session.request("tools/list", {})
        published = await session.call(graph)
        rejected = await session.call(refused)
        malformed = await session.call(tmp_path / "absent.ir.json")
        code, stderr = await session.close()

    tools = cast("list[JsonObject]", cast("JsonObject", listed["result"])["tools"])
    published_content = cast("JsonObject", published["structuredContent"])
    rejected_content = cast("JsonObject", rejected["structuredContent"])
    assert [tool["name"] for tool in tools] == [
        "kora_deploy",
        "kora_compile",
        "kora_set_default",
        "kora_stage_candidate",
        "kora_preflight",
    ]
    assert "local file path" in str(tools[0]["description"])
    assert "compiled IR document" in str(tools[1]["description"])
    assert "kora_deploy" in str(tools[1]["description"])
    assert published.get("isError") is not True
    assert cast("str", published_content["graph_version_id"]).startswith("gv_")
    assert published_content["reused"] is False
    assert rejected["isError"] is True
    assert cast("JsonObject", rejected_content["error"])["code"] == "API003"
    assert malformed["isError"] is True
    assert all(line["jsonrpc"] == "2.0" for line in session.lines)
    events = [
        cast("JsonObject", json.loads(line))
        for line in stderr.splitlines()
        if line.startswith(b"{")
    ]
    finished = [event for event in events if event["event"] == "mcp.tool.finished"]
    assert code == 0
    assert [event["outcome"] for event in finished] == [
        "ok",
        "api_error",
        "document_error",
    ]
    assert token.encode() not in stderr


@pytest.mark.asyncio
async def test_mcp_uses_only_its_own_credential(
    database: Database,
    preparer: DeploymentPreparer,
    api_capture: Capture,
    tmp_path: Path,
) -> None:
    cli_token = await deployment_token(database, NAMESPACE)
    other_token = await deployment_token(database, "other")
    app = application(
        database, api_capture, deployment_services(database, preparer, HARNESS)
    )
    graph = write_graph(tmp_path, "skeleton.ir.json", skeleton_ir())

    async with running_app(app) as origin:
        unconfigured = await asyncio.create_subprocess_exec(
            sys.executable,
            "-I",
            "-m",
            "kora",
            "mcp",
            "--server",
            "authoring",
            env={
                "PATH": os.environ["PATH"],
                "KORA_URL": origin,
                "KORA_TOKEN": cli_token,
            },
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        startup = await asyncio.wait_for(unconfigured.communicate(), DEADLINE_SECONDS)
        refused_origin = await asyncio.create_subprocess_exec(
            sys.executable,
            "-I",
            "-m",
            "kora",
            "mcp",
            "--server",
            "authoring",
            "--url",
            "http://localhost:9",
            env={"PATH": os.environ["PATH"], "KORA_MCP_TOKEN": other_token},
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        origin_startup = await asyncio.wait_for(
            refused_origin.communicate(), DEADLINE_SECONDS
        )
        session = await start(
            {"KORA_URL": origin, "KORA_TOKEN": cli_token, "KORA_MCP_TOKEN": other_token}
        )
        refused = await session.call(graph)
        code, _ = await session.close()

    error = cast(
        "JsonObject", cast("JsonObject", refused["structuredContent"])["error"]
    )
    assert unconfigured.returncode == 78
    assert startup[0] == b""
    assert b"KORA_MCP_TOKEN: missing" in startup[1]
    assert refused_origin.returncode == 78
    assert origin_startup[0] == b""
    assert b"--url: invalid" in origin_startup[1]
    assert refused["isError"] is True
    assert error["code"] == "API005"
    assert code == 0


@pytest.mark.asyncio
async def test_mcp_refuses_invalid_calls_and_reports_transport_failures(
    tmp_path: Path,
) -> None:
    graph = write_graph(tmp_path, "skeleton.ir.json", skeleton_ir())
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        closed = f"http://127.0.0.1:{probe.getsockname()[1]}"
    session = await start({"KORA_URL": closed, "KORA_MCP_TOKEN": "token"})

    unknown = await session.request(
        "tools/call", {"name": "kora_trigger", "arguments": {"path": str(graph)}}
    )
    extra = await session.request(
        "tools/call",
        {"name": "kora_deploy", "arguments": {"path": str(graph), "url": closed}},
    )
    null_byte = await session.call(Path(str(tmp_path) + "/\x00.json"))
    unreachable = await session.call(graph)
    code, _ = await session.close()

    unknown_result = cast("JsonObject", unknown["result"])
    extra_result = cast("JsonObject", extra["result"])
    record = cast("JsonObject", unreachable["structuredContent"])
    assert unknown_result["isError"] is True
    assert extra_result["isError"] is True
    assert null_byte["isError"] is True
    assert unreachable["isError"] is True
    assert cast("JsonObject", record["error"])["origin"] == "client"
    assert cast("JsonObject", record["error"])["code"] == "CLT001"
    assert code == 0


@pytest.mark.asyncio
async def test_compile_live_claude_example_is_deterministic() -> None:
    relative = Path(os.path.relpath(LIVE_CLAUDE_EXAMPLE))
    session = await start(
        {"KORA_URL": closed_origin(), "KORA_MCP_TOKEN": "private-mcp-credential"}
    )

    first = await compile_json(LIVE_CLAUDE_EXAMPLE)
    repeated = await compile_json(relative)
    compiled = await session.compile(relative)
    code, _ = await session.close()

    assert (first.code, repeated.code, code) == (0, 0, 0)
    assert first.stdout == repeated.stdout
    assert first.stdout.endswith(b"\n")
    assert not first.stdout.endswith(b"\n\n")
    assert compiled.get("isError") is not True
    cli_ir = parse_json_object(json.loads(first.stdout))
    assert compiled["structuredContent"] == cli_ir
    live_claude_verifier(cli_ir)


@pytest.mark.asyncio
async def test_mcp_compile_matches_cli_and_recovers_after_refusal(
    tmp_path: Path,
) -> None:
    original = EXAMPLE.read_bytes()
    neighbor = tmp_path / "graph.py"
    neighbor.write_bytes(original)
    deep = tmp_path / "invalid.py"
    deep.write_bytes(
        original.replace(b'"checked"', b"(" * 50 + b'"checked"' + b")" * 50)
    )
    wide = write_over_token_limit(tmp_path / "private-wide.py")
    relative = Path(os.path.relpath(EXAMPLE))
    credential = "private-mcp-credential"
    session = await start(
        {
            "KORA_URL": closed_origin(),
            "KORA_MCP_TOKEN": credential,
            "KORA_LOG_LEVEL": "DEBUG",
        }
    )

    first = await session.compile(relative)
    refused = await session.compile(deep)
    token_refusal = await session.compile(wide)
    format_error = await session.compile(relative, PRIVATE_FORMAT)
    recovered = await session.compile(neighbor)
    code, stderr = await session.close()
    cli_success = await compile_json(EXAMPLE)
    cli_refusal = await compile_json(deep)
    cli_token_refusal = await compile_json(wide)

    assert code == cli_success.code == 0
    assert first.get("isError") is not True
    assert first == recovered
    assert first["structuredContent"] == parse_json_object(
        json.loads(cli_success.stdout)
    )
    assert refused["isError"] is True
    mcp_findings = ValidationDetails.model_validate(refused["structuredContent"])
    assert mcp_findings == findings_from(cli_refusal)
    (finding,) = mcp_findings.errors
    assert finding.code == "DSL016"
    assert finding.location is not None
    assert finding.location.file == "invalid.py"
    assert str(tmp_path) not in json.dumps(refused)
    assert "nesting limit" in finding.message
    assert finding.hint is None
    assert token_refusal["isError"] is True
    token_findings = ValidationDetails.model_validate(
        token_refusal["structuredContent"]
    )
    assert token_findings == findings_from(cli_token_refusal)
    (token_error,) = token_findings.errors
    assert "1024-token limit" in token_error.message
    assert token_error.location is not None
    assert token_error.location.file == "private-wide.py"
    assert token_error.hint is not None
    assert "BaseModel" in token_error.hint
    assert format_error["isError"] is True
    assert PRIVATE_FORMAT not in json.dumps(format_error)
    assert all(response["jsonrpc"] == "2.0" for response in session.lines)
    events = [parse_json_object(json.loads(line)) for line in stderr.splitlines()]
    completed = [
        record for record in events if record.get("event") == "mcp.tool.finished"
    ]
    assert [record["tool"] for record in completed] == ["kora_compile"] * 5
    assert [record["outcome"] for record in completed] == [
        "ok",
        "invalid",
        "invalid",
        "usage_error",
        "ok",
    ]
    assert not any(record.get("component") == "client" for record in events)
    for private in (
        str(tmp_path).encode(),
        b"private-",
        b"invalid.py",
        b"Summarize the repository.",
        b"printf",
    ):
        assert private not in stderr


@pytest.mark.asyncio
async def test_mcp_compile_retains_the_slot_through_cancelled_physical_work(
    tmp_path: Path,
) -> None:
    blocked = tmp_path / "blocked.py"
    blocked.write_bytes(EXAMPLE.read_bytes())
    compiler = GatedCompiler(blocked)
    settled = asyncio.Event()
    upstream, requests = create_memory_object_stream[SessionMessage | Exception]()
    responses, downstream = create_memory_object_stream[SessionMessage]()
    settings = ClientSettings(closed_origin(), "token")

    async def record_settlement() -> None:
        settled.set()

    async def send(message: JsonObject, *, cancelled_job: bool = False) -> None:
        metadata = (
            ServerMessageMetadata(on_request_unanswered=record_settlement)
            if cancelled_job
            else None
        )
        await upstream.send(
            SessionMessage(
                types.jsonrpc_message_adapter.validate_python(message), metadata
            )
        )

    async def request(
        sequence: int, method: str, params: JsonObject, *, held: bool = False
    ) -> None:
        await send(
            {"jsonrpc": "2.0", "id": sequence, "method": method, "params": params},
            cancelled_job=held,
        )

    with captured(
        MCP_COMPONENT, LoggingSettings(), "compile-test", FakeClock().now
    ) as capture:
        async with settings.client(capture.diagnostics) as client, downstream:
            server = create_authoring_server(
                client, capture.diagnostics, compile_source=compiler
            )
            serving = asyncio.create_task(
                server.run(requests, responses, server.create_initialization_options())
            )
            try:
                async with asyncio.timeout(DEADLINE_SECONDS):
                    await request(1, "initialize", INITIALIZE)
                    await downstream.receive()
                    await send(
                        {"jsonrpc": "2.0", "method": "notifications/initialized"}
                    )
                    await request(
                        2, "tools/call", compile_parameters(blocked), held=True
                    )
                    await compiler.opened.wait()
                    await send(
                        {
                            "jsonrpc": "2.0",
                            "method": "notifications/cancelled",
                            "params": {"requestId": 2},
                        }
                    )
                    await request(3, "tools/call", compile_parameters(EXAMPLE))
                    busy = (await downstream.receive()).message
                    selected_while_blocked = list(compiler.selected)
                    still_open = not compiler.closed.is_set()
                    not_settled = not settled.is_set()
                    compiler.release.set()
                    await settled.wait()
                    await request(4, "tools/call", compile_parameters(EXAMPLE))
                    reused = (await downstream.receive()).message
            finally:
                compiler.release.set()
                await upstream.aclose()
                await asyncio.wait_for(serving, DEADLINE_SECONDS)

    assert isinstance(busy, types.JSONRPCResponse)
    assert busy.id == 3
    busy_result = types.CallToolResult.model_validate(busy.result)
    assert busy_result.is_error
    assert busy_result.content == [types.TextContent(text=BUSY)]
    assert selected_while_blocked == [blocked]
    assert still_open
    assert not_settled
    assert compiler.closed.is_set()
    assert compiler.selected == [blocked, EXAMPLE]
    assert isinstance(reused, types.JSONRPCResponse)
    assert reused.id == 4
    reused_result = types.CallToolResult.model_validate(reused.result)
    assert not reused_result.is_error
    assert reused_result.structured_content is not None


@pytest.mark.asyncio
async def test_mcp_compile_joins_the_active_read_before_stdio_eof_exit() -> None:
    controller, peer = socket.socketpair()
    with controller, peer:
        controller.setblocking(False)
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "tests.mcp.compile_peer",
            str(peer.fileno()),
            str(EXAMPLE),
            cwd=EXAMPLE.parents[2],
            env={"PATH": os.environ["PATH"]},
            pass_fds=(peer.fileno(),),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        peer.close()
        session = StdioSession(process)
        loop = asyncio.get_running_loop()

        try:
            async with asyncio.timeout(DEADLINE_SECONDS):
                await session.initialize()
                request = await session.begin_request(
                    "tools/call", compile_parameters(EXAMPLE)
                )
                opened = await loop.sock_recv(controller, 1)
                assert process.stdin is not None
                process.stdin.close()
                waiting_at_eof = await loop.sock_recv(controller, 1)
                await loop.sock_sendall(controller, b"R")
                closed = await loop.sock_recv(controller, 1)
                final = await session.response(request)
                code, stderr = await session.close()
        finally:
            if process.returncode is None:
                process.kill()
                await process.communicate()

    assert (opened, waiting_at_eof, closed) == (b"O", b"E", b"C")
    assert (code, stderr) == (0, b"")
    assert "result" not in final
    assert cast("JsonObject", final["error"])["message"] == "Connection closed"
