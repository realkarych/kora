import json
from pathlib import Path

import pytest

from kora.ir.json import JsonObject
from tests.cli.process import kora
from tests.client.support import CREDENTIAL, Reader, Writer, peer, read_request, reply
from tests.engine.graph_output_cases import child
from tests.mcp.session import start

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


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [b"HTTP/1.1 200 OK", b"HTTP/1.1 201 Created"])
async def test_cli_and_mcp_only_accept_an_overlap_skip_on_ok(status: bytes) -> None:
    receipt = {"outcome": "skipped", "reason": "overlap", "run_id": None}

    async def handle(reader: Reader, writer: Writer) -> None:
        await read_request(reader)
        reply(writer, json.dumps(receipt).encode(), status)

    async with peer(handle) as api:
        env = {"KORA_URL": api.url, "KORA_NAMESPACE": "default"}
        cli = await kora(
            ["trigger", "feedback", "--json"], {**env, "KORA_TOKEN": CREDENTIAL}
        )
        session = await start({**env, "KORA_MCP_TOKEN": CREDENTIAL}, "operating")
        try:
            response = await session.request(
                "tools/call",
                {
                    "name": "kora_trigger",
                    "arguments": {"namespace": "default", "graph": "feedback"},
                },
            )
        finally:
            code, _ = await session.close()

    result = child(response, "result")
    assert code == 0
    assert result["structuredContent"] == json.loads(cli.stdout)
    if status == b"HTTP/1.1 200 OK":
        assert cli.code == 0
        assert not result["isError"]
        assert result["structuredContent"] == receipt
    else:
        assert cli.code == 1
        assert result["isError"] is True
        error = child(result, "structuredContent", "error")
        assert error["code"] == "CLT003"
        assert child(error, "details")["outcome"] == "unknown"


@pytest.mark.asyncio
async def test_mcp_rejects_null_start_arguments_before_sending() -> None:
    target: JsonObject = {
        "namespace": "default",
        "graph": "feedback",
        "params": {"note": None},
    }
    invalid: list[JsonObject] = [
        {"graph_version": None, "idempotency_key": "ticket-123"},
        {"graph_version": SELECTED, "idempotency_key": None},
        {"graph_version": None, "idempotency_key": None},
    ]
    receipt = {
        "outcome": "accepted",
        "run_id": "run_" + "3" * 26,
        "graph_version_id": SELECTED,
        "status": "pending",
    }
    requests: list[tuple[bool, bytes]] = []

    async def handle(reader: Reader, writer: Writer) -> None:
        headers, body = (await read_request(reader)).split(b"\r\n\r\n", 1)
        requests.append((b"idempotency-key:" in headers.lower(), body))
        reply(writer, json.dumps(receipt).encode())

    async with peer(handle) as api:
        session = await start(
            {"KORA_URL": api.url, "KORA_MCP_TOKEN": CREDENTIAL}, "operating"
        )
        try:
            refused = [
                await session.request(
                    "tools/call",
                    {"name": "kora_trigger", "arguments": target | selectors},
                )
                for selectors in invalid
            ]
            accepted = await session.request(
                "tools/call", {"name": "kora_trigger", "arguments": target}
            )
        finally:
            code, stderr = await session.close()

    assert code == 0
    assert len(requests) == 1
    key_sent, body = requests[0]
    assert not key_sent
    sent = json.loads(body)
    assert "graph_version" not in sent
    assert sent["params"] == target["params"]
    assert child(accepted, "result", "structuredContent") == receipt
    for response in refused:
        result = child(response, "result")
        assert result["isError"] is True
        assert "structuredContent" not in result
    for private in (CREDENTIAL, SELECTED, "ticket-123"):
        assert private.encode() not in stderr + json.dumps(refused).encode()


@pytest.mark.asyncio
async def test_cli_warns_about_duplicate_starts_only_after_uncertain_delivery() -> None:
    seen: list[bool] = []

    async def interrupt(reader: Reader, writer: Writer) -> None:
        request = await read_request(reader)
        seen.append(b"idempotency-key:" in request.lower())
        writer.write(
            b"HTTP/1.1 201 Created\r\nConnection: close\r\nContent-Length: 10\r\n\r\n{"
        )

    command = ["trigger", "feedback", "--graph-version", SELECTED]

    async with peer(interrupt) as api:
        env = {
            "KORA_URL": api.url,
            "KORA_NAMESPACE": "default",
            "KORA_TOKEN": CREDENTIAL,
        }
        keyed = await kora([*command, "--idempotency-key", "ticket-123"], env)
        unkeyed = await kora(command, env)
        unsent = await kora(["trigger", ".."], env)
        structured = await kora([*command, "--json"], env)

    assert seen == [True, False, False]
    assert (keyed.code, unkeyed.code, unsent.code, structured.code) == (1, 1, 1, 1)
    assert keyed.stdout == unkeyed.stdout == unsent.stdout == b""
    for warning in (keyed.stderr, unkeyed.stderr):
        assert b"CLT004" in warning
        assert b"may already" in warning
    assert b"same key and arguments" in keyed.stderr
    assert b"another run" in unkeyed.stderr
    assert b"CLT001" in unsent.stderr
    assert b"may already" not in unsent.stderr + structured.stderr
    assert json.loads(structured.stdout)["error"]["details"]["outcome"] == "unknown"
    for private in (CREDENTIAL, SELECTED, "ticket-123"):
        assert private.encode() not in keyed.stderr + unkeyed.stderr
