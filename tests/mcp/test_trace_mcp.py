import json
from typing import cast

import pytest

from kora.client import ApiError, KoraClient
from kora.ir.json import JsonObject
from tests.cli.process import kora
from tests.client.support import CREDENTIAL, Reader, Writer, peer, read_request, reply
from tests.client.test_trace_sdk import (
    ATTEMPT,
    OUTLINE,
    PATH,
    RUN,
    TARGET,
    TURNS,
    UNAVAILABLE,
    trace_peer,
)
from tests.mcp.session import StdioSession, start

TOOL = "kora_attempt_trace"


async def call(session: StdioSession, arguments: JsonObject) -> JsonObject:
    response = await session.request(
        "tools/call", {"name": TOOL, "arguments": arguments}
    )
    return cast("JsonObject", response["result"])


@pytest.mark.asyncio
async def test_operating_trace_schema_pages_and_refusals() -> None:
    arguments: JsonObject = {
        **TARGET,
        "view": "turns",
        "cursor": "older",
        "limit": 1,
        "max_bytes": 2048,
    }
    async with trace_peer(OUTLINE, TURNS, UNAVAILABLE) as (url, paths):
        session = await start(
            {"KORA_URL": url, "KORA_MCP_TOKEN": CREDENTIAL, "KORA_LOG_LEVEL": "DEBUG"},
            "operating",
        )

        try:
            listed = await session.request("tools/list", {})
            outline = await call(session, TARGET)
            turns = await call(session, arguments)
            unavailable = await call(session, {**TARGET, "view": "raw_output"})
        finally:
            code, stderr = await session.close()

    assert code == 0
    assert b"private turn" not in stderr
    assert CREDENTIAL.encode() not in stderr
    tools = cast("list[JsonObject]", cast("JsonObject", listed["result"])["tools"])
    (trace,) = (tool for tool in tools if tool["name"] == TOOL)
    description = str(trace["description"])
    assert "nonzero_exit" in description
    assert "node_kind" in description
    assert "command steps do not record output in attempt trace" in description
    assert "review the command profile and code" in description
    assert "manual reproduction in isolation" in description
    schema = cast("JsonObject", trace["inputSchema"])
    assert schema["required"] == ["namespace", "run_id", "attempt_id"]
    assert schema["additionalProperties"] is False
    assert paths == [
        f"GET {PATH}?view=outline HTTP/1.1",
        f"GET {PATH}?view=turns&cursor=older&limit=1&max_bytes=2048 HTTP/1.1",
        f"GET {PATH}?view=raw_output HTTP/1.1",
    ]
    assert outline["structuredContent"] == OUTLINE
    assert turns["structuredContent"] == TURNS
    content = cast("list[JsonObject]", turns["content"])
    assert json.loads(str(content[0]["text"])) == TURNS
    assert unavailable["isError"] is True
    assert unavailable["structuredContent"] == UNAVAILABLE


@pytest.mark.asyncio
async def test_trace_tool_refuses_invalid_arguments_locally_and_safely() -> None:
    changes: list[JsonObject] = [
        {"namespace": "../private"},
        {"run_id": "run_private"},
        {"attempt_id": "../private"},
        {"view": "private"},
        {"view": "validation", "cursor": "private"},
        {"limit": True},
        {"view": "prompt", "limit": 1},
        {"limit": 51},
        {"max_bytes": "1024"},
        {"max_bytes": 262145},
        {"private": True},
    ]
    async with trace_peer() as (url, paths):
        session = await start(
            {"KORA_URL": url, "KORA_MCP_TOKEN": CREDENTIAL}, "operating"
        )

        try:
            errors = [await call(session, {**TARGET, **change}) for change in changes]
            errors.append(await call(session, {"namespace": "team"}))
        finally:
            code, stderr = await session.close()

    assert code == 0
    assert paths == []
    assert b"private" not in stderr
    assert "private" not in str(errors)
    for result in errors:
        assert result["isError"] is True
        document = cast("JsonObject", result["structuredContent"])
        error = cast("JsonObject", document["error"])
        assert error["code"] == "API003"
        assert error["origin"] == "client"
        assert error["request_id"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "code", "message"),
    [
        (b"HTTP/1.1 403 Forbidden", "API005", "Access denied."),
        (
            b"HTTP/1.1 503 Service Unavailable",
            "API011",
            "Required service is unavailable.",
        ),
    ],
)
async def test_trace_clients_preserve_access_and_storage_errors(
    status: bytes, code: str, message: str
) -> None:
    refusal: JsonObject = {
        "error": {
            "code": code,
            "message": message,
            "retryable": code == "API011",
            "request_id": "req_refusal",
            "location": None,
            "details": {},
        }
    }
    paths: list[bytes] = []

    async def handle(reader: Reader, writer: Writer) -> None:
        paths.append((await read_request(reader)).split()[1])
        reply(writer, json.dumps(refusal).encode(), status)

    async with peer(handle) as api, KoraClient(api.url, CREDENTIAL) as client:
        session = await start(
            {"KORA_URL": api.url, "KORA_MCP_TOKEN": CREDENTIAL}, "operating"
        )

        try:
            with pytest.raises(ApiError) as caught:
                await client.attempt_trace("team", RUN, ATTEMPT)
            cli = await kora(
                ["trace", RUN, "--attempt", ATTEMPT, "--namespace", "team", "--json"],
                {"KORA_URL": api.url, "KORA_TOKEN": CREDENTIAL},
            )
            tool = await call(session, TARGET)
        finally:
            exit_code, _ = await session.close()

    assert paths == [f"{PATH}?view=outline".encode()] * 3
    assert exit_code == 0
    assert cli.code == 1
    assert cli.stderr == b""
    assert tool["isError"] is True
    assert (
        caught.value.body
        == json.loads(cli.stdout)
        == tool["structuredContent"]
        == refusal
    )
