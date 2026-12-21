import json
from typing import cast

import pytest

from kora.ir.json import JsonObject
from tests.client.support import CREDENTIAL, Reader, Writer, peer, read_request, reply
from tests.engine.graph_output_cases import child
from tests.mcp.session import start

VERSION = "gv_" + "1" * 26
TARGET: JsonObject = {
    "namespace": "default",
    "graph": "feedback",
    "graph_version": VERSION,
}


@pytest.mark.asyncio
@pytest.mark.parametrize("server", ["operating", "authoring"])
async def test_stdio_refuses_ambiguous_calls_without_losing_the_next_request(
    server: str,
) -> None:
    requests: list[bytes] = []
    refused: list[JsonObject] = []
    receipt: JsonObject
    call: JsonObject
    if server == "operating":
        receipt = {
            "outcome": "accepted",
            "run_id": "run_" + "3" * 26,
            "graph_version_id": VERSION,
            "status": "pending",
        }
        call = {
            "name": "kora_trigger",
            "arguments": {**TARGET, "params": {"items": [{"key": "a\ufffdb"}]}},
        }
    else:
        receipt = {"graph": "feedback", "number": 2, "graph_version_id": VERSION}
        call = {
            "name": "kora_set_default",
            "arguments": {**TARGET, "expected_graph_version": "gv_" + "2" * 26},
        }

    async def handle(reader: Reader, writer: Writer) -> None:
        requests.append(await read_request(reader))
        reply(writer, json.dumps(receipt).encode())

    encoded = json.dumps(call).encode()
    invalid: list[tuple[str | int, bytes]] = [
        ("request-λ", encoded.replace(b'"graph":', b'"graph":"private","graph":')),
        (23, encoded.replace(b'"feedback"', b'"private\xff"')),
    ]
    if server == "operating":
        invalid.extend(
            [
                (24, encoded.replace(b'"key":', b'"\\u006bey":"private","key":')),
                ("request-25", encoded.replace(b"\\ufffd", b"\xff")),
            ]
        )
    async with peer(handle) as api:
        session = await start(
            {"KORA_URL": api.url, "KORA_MCP_TOKEN": CREDENTIAL}, server
        )
        stdin = session.process.stdin
        assert stdin is not None

        try:
            for request_id, params in invalid:
                envelope = json.dumps(
                    {"jsonrpc": "2.0", "id": request_id, "method": "tools/call"}
                ).encode()
                stdin.write(envelope[:-1] + b',"params":' + params + b"}\n")
                await stdin.drain()
                response = await session.response(request_id)
                refused.append(child(response, "result"))
            following = await session.request("tools/call", call)
        finally:
            code, stderr = await session.close()

    assert code == 0
    assert b"private" not in stderr
    assert "private" not in str(refused)
    assert all(result["isError"] is True for result in refused)
    assert all("structuredContent" not in result for result in refused)
    assert all("UTF-8" in str(result["content"]) for result in refused)
    assert child(following, "result", "structuredContent") == receipt
    assert len(requests) == 1
    if server == "operating":
        body = cast("JsonObject", json.loads(requests[0].split(b"\r\n\r\n", 1)[1]))
        assert body["params"] == {"items": [{"key": "a\ufffdb"}]}
