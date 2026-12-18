import json
from pathlib import Path

import pytest

from kora.ir.json import JsonObject
from tests.cli.test_deploy_command import kora
from tests.client.support import CREDENTIAL, Reader, Writer, peer, read_request, reply
from tests.engine.graph_output_cases import child
from tests.mcp.test_stdio_deploy import start

SELECTED = "gv_" + "1" * 26
OTHER = "gv_" + "2" * 26


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["deploy", "set_default", "trigger"])
async def test_cli_and_mcp_refuse_unrelated_receipts(
    tmp_path: Path, operation: str
) -> None:
    receipt: JsonObject
    arguments: JsonObject
    if operation == "deploy":
        path = tmp_path / "graph.json"
        path.write_text('{"graph":{"namespace":"default","id":"feedback"}}')
        command = ["deploy", str(path), "--json"]
        server = "authoring"
        arguments = {"path": str(path)}
        receipt = {
            "graph_version_id": OTHER,
            "number": 1,
            "ir_digest": "0" * 64,
            "execution_contract_digest": "1" * 64,
            "deployment_digest": "2" * 64,
            "reused": True,
            "warnings": [],
        }
    elif operation == "set_default":
        command = [
            "set-default",
            "feedback",
            "--graph-version",
            SELECTED,
            "--expected-graph-version",
            OTHER,
            "--json",
        ]
        server = "authoring"
        arguments = {
            "namespace": "default",
            "graph": "feedback",
            "graph_version": SELECTED,
            "expected_graph_version": OTHER,
        }
        receipt = {"graph": "feedback", "number": 2, "graph_version_id": OTHER}
    else:
        command = ["trigger", "feedback", "--graph-version", SELECTED, "--json"]
        server = "operating"
        arguments = {
            "namespace": "default",
            "graph": "feedback",
            "graph_version": SELECTED,
        }
        receipt = {
            "outcome": "accepted",
            "run_id": "run_" + "3" * 26,
            "graph_version_id": OTHER,
            "status": "pending",
        }
    requests: list[bytes] = []

    async def handle(reader: Reader, writer: Writer) -> None:
        requests.append(await read_request(reader))
        reply(writer, json.dumps(receipt).encode())

    async with peer(handle) as api:
        env = {"KORA_URL": api.url, "KORA_NAMESPACE": "default"}
        cli = await kora(command, {**env, "KORA_TOKEN": CREDENTIAL})
        session = await start({**env, "KORA_MCP_TOKEN": CREDENTIAL}, server)
        try:
            response = await session.request(
                "tools/call", {"name": f"kora_{operation}", "arguments": arguments}
            )
        finally:
            code, stderr = await session.close()

    assert len(requests) == 2
    assert cli.code == 1
    assert code == 0
    result = child(response, "result")
    assert result["isError"] is True
    assert result["structuredContent"] == json.loads(cli.stdout)
    error = child(result, "structuredContent", "error")
    assert error["code"] == "CLT003"
    assert child(error, "details")["outcome"] == "unknown"
    assert OTHER.encode() not in cli.stdout + cli.stderr + stderr
