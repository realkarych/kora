import asyncio
import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Literal

from kora.db.bootstrap import BootstrapResult
from kora.ir.json import JsonObject
from kora.models.run_events import RunEventPage
from kora.standalone.personal_service import PersonalService
from tests.engine.graph_output_cases import child
from tests.mcp.test_stdio_deploy import StdioSession, start


@asynccontextmanager
async def tools(
    origin: str,
    issued: BootstrapResult,
    role: Literal["authoring", "operating"],
    private_input: str,
) -> AsyncGenerator[StdioSession]:
    cli, token = issued.cli_credential, issued.mcp_credential
    if cli is None or token is None or cli == token:
        raise AssertionError("Expected distinct initial credentials")
    session = await start({"KORA_URL": origin, "KORA_MCP_TOKEN": token}, role)
    try:
        yield session
    finally:
        code, stderr = await session.close()
        assert code == 0
        transcript = json.dumps(session.lines)
        if any(value in transcript for value in (cli, token)) or any(
            value.encode() in stderr for value in (cli, token, private_input)
        ):
            raise AssertionError("MCP exposed a credential or logged a private input")


async def tool(
    session: StdioSession,
    name: str,
    arguments: JsonObject,
    *,
    error: Literal["API003", "API005"] | None = None,
) -> JsonObject:
    reply = await session.request("tools/call", {"name": name, "arguments": arguments})
    result = child(reply, "result")
    assert result.get("isError", False) is (error is not None)
    document = child(result, "structuredContent")
    if error is not None:
        assert child(document, "error")["code"] == error
        assert "message_ids" not in str(result)
    return document


async def saved_result(session: StdioSession, run_id: str) -> JsonObject:
    target: JsonObject = {"namespace": "default", "run_id": run_id}
    history = await tool(session, "kora_runs", {**target, "mode": "events"})
    page = RunEventPage.model_validate(history)
    [finished] = [event for event in page.items if event.kind == "run.succeeded"]
    assert finished.run_id == run_id
    return await tool(session, "kora_result", target)


@asynccontextmanager
async def running_worker(service: PersonalService) -> AsyncGenerator[None]:
    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(service.run())
        try:
            yield
        finally:
            service.stop()
