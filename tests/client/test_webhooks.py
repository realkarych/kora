import json

import pytest

from kora.client import ClientError, KoraClient
from kora.ir.json import JsonObject
from kora.models.webhooks import WebhookCommand
from tests.cli.test_deploy_command import kora
from tests.client.support import CREDENTIAL, Reader, Writer, peer, read_request, reply
from tests.engine.graph_output_cases import child
from tests.mcp.test_stdio_deploy import start
from tests.support.observability import ProcessResult

PATH = "/api/v1/namespaces/default/graphs/report/triggers/webhooks/alerts"
TARGET: JsonObject = {
    "namespace": "default",
    "graph": "report",
    "trigger_name": "alerts",
}
VIEW: JsonObject = {"name": "alerts", "binding_id": "1" * 26, "paused": False}
MCP_CREDENTIAL = "local-mcp-user"


async def invoke(
    action: str, document: JsonObject
) -> tuple[list[bytes], ProcessResult, JsonObject]:
    requests: list[bytes] = []

    async def handle(reader: Reader, writer: Writer) -> None:
        requests.append(await read_request(reader))
        reply(writer, json.dumps(document).encode())

    async with peer(handle) as api:
        cli = await kora(
            ["webhook", action, "report", "alerts", "--namespace", "default", "--json"],
            {"KORA_URL": api.url, "KORA_TOKEN": CREDENTIAL},
        )
        session = await start(
            {"KORA_URL": api.url, "KORA_MCP_TOKEN": MCP_CREDENTIAL}, "operating"
        )
        try:
            response = await session.request(
                "tools/call",
                {"name": "kora_webhook", "arguments": {**TARGET, "action": action}},
            )
        finally:
            code, stderr = await session.close()

    assert code == 0
    streams = cli.stdout + cli.stderr + json.dumps(session.lines).encode() + stderr
    if any(
        marker.encode() in streams
        for marker in (CREDENTIAL, MCP_CREDENTIAL, "other_hook")
    ):
        raise AssertionError("A client disclosed a credential or an unrelated webhook")
    return requests, cli, child(response, "result")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("action", "method", "suffix", "paused"),
    [
        ("set", "PUT", "", False),
        ("set", "PUT", "", True),
        ("show", "GET", "/status", True),
        ("pause", "POST", "/pause", True),
        ("resume", "POST", "/resume", False),
        ("show", "GET", "/status", None),
        ("set", "PUT", "", None),
        ("pause", "POST", "/pause", None),
        ("resume", "POST", "/resume", None),
    ],
)
async def test_webhook_clients_manage_a_binding_without_a_body(
    action: str, method: str, suffix: str, paused: bool | None
) -> None:
    document: JsonObject = {
        "items": [] if paused is None else [{**VIEW, "paused": paused}]
    }

    requests, cli, result = await invoke(action, document)

    assert cli.code == 0
    assert result.get("isError") is not True
    assert result["structuredContent"] == json.loads(cli.stdout) == document
    assert len(requests) == 2
    for request, token in zip(requests, (CREDENTIAL, MCP_CREDENTIAL), strict=True):
        headers, body = request.split(b"\r\n\r\n")
        first, *fields = headers.split(b"\r\n")
        assert first == f"{method} {PATH}{suffix} HTTP/1.1".encode()
        assert f"Authorization: Bearer {token}".encode() in fields
        assert b"Accept: application/json" in fields
        assert b"Accept-Encoding: identity" in fields
        assert b"content-type:" not in headers.lower()
        assert not body


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("action", "item"),
    [
        ("show", {**VIEW, "name": "other_hook"}),
        ("pause", VIEW),
        ("resume", {**VIEW, "paused": True}),
    ],
)
async def test_webhook_clients_refuse_a_contradictory_receipt(
    action: str, item: JsonObject
) -> None:
    document: JsonObject = {"items": [item]}

    requests, cli, result = await invoke(action, document)

    assert len(requests) == 2
    assert cli.code == 1
    assert result["isError"] is True
    assert result["structuredContent"] == json.loads(cli.stdout)
    error = child(result, "structuredContent", "error")
    assert error["code"] == "CLT003"
    assert child(error, "details")["outcome"] == "unknown"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "items",
    [
        [VIEW, VIEW],
        [{**VIEW, "binding_id": "8" * 26}],
        [{**VIEW, "paused": 1}],
        [{**VIEW, "secret": "unexpected"}],
    ],
)
async def test_webhook_client_rejects_invalid_bindings(items: list[JsonObject]) -> None:
    command = WebhookCommand.model_validate({**TARGET, "action": "show"})

    async def handle(reader: Reader, writer: Writer) -> None:
        await read_request(reader)
        reply(writer, json.dumps({"items": items}).encode())

    async with peer(handle) as api, KoraClient(api.url, CREDENTIAL) as client:
        with pytest.raises(ClientError) as failure:
            await client.webhook(command)

    assert failure.value.code == "CLT003"


@pytest.mark.asyncio
async def test_invalid_webhook_selectors_never_reach_the_service() -> None:
    requests = 0
    invalid = WebhookCommand.model_validate({**TARGET, "action": "show"}).model_copy(
        update={"action": "deliver"}
    )

    async def handle(reader: Reader, writer: Writer) -> None:
        nonlocal requests
        requests += 1
        await read_request(reader)
        reply(writer, b'{"items":[]}')

    async with peer(handle) as api:
        async with KoraClient(api.url, CREDENTIAL) as client:
            with pytest.raises(ClientError) as rejected:
                await client.webhook(invalid)
        env = {"KORA_URL": api.url, "KORA_NAMESPACE": "default"}
        cli = await kora(
            ["webhook", "set", "report", "../private_path", "--json"],
            {**env, "KORA_TOKEN": CREDENTIAL},
        )
        session = await start({**env, "KORA_MCP_TOKEN": MCP_CREDENTIAL}, "operating")
        try:
            results = [
                await session.request(
                    "tools/call",
                    {
                        "name": "kora_webhook",
                        "arguments": {**TARGET, "action": "set", **extra},
                    },
                )
                for extra in (
                    {"trigger_name": "../private_path"},
                    {"action": "deliver"},
                    {"secret": "private_value"},
                )
            ]
        finally:
            code, stderr = await session.close()

    assert requests == 0
    assert rejected.value.code == "CLT001"
    assert cli.code == 2
    assert code == 0
    assert all(child(item, "result")["isError"] is True for item in results)
    assert b"private_path" not in cli.stdout + cli.stderr + stderr
    assert "private_value" not in json.dumps(session.lines)
