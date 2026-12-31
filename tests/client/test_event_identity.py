import json

import pytest

from kora.ir.json import JsonObject
from kora.models.run_events import RunEventPage
from tests.cli.process import kora
from tests.client.support import CREDENTIAL, Reader, Writer, peer, read_request, reply
from tests.engine.graph_output_cases import child
from tests.mcp.session import start
from tests.support.observability import ProcessResult


async def read_through_clients(
    document: JsonObject,
    command: list[str],
    tool: str,
    arguments: JsonObject,
    *,
    private: str | None = None,
) -> tuple[ProcessResult, JsonObject]:
    body = json.dumps(document).encode()
    requests: list[bytes] = []

    async def handle(reader: Reader, writer: Writer) -> None:
        requests.append((await read_request(reader)).partition(b"\r\n")[0])
        reply(writer, body)

    async with peer(handle) as api:
        env = {"KORA_URL": api.url, "KORA_NAMESPACE": "default"}
        cli = await kora(command, {**env, "KORA_TOKEN": CREDENTIAL})
        session = await start({**env, "KORA_MCP_TOKEN": CREDENTIAL}, "operating")
        try:
            response = await session.request(
                "tools/call", {"name": tool, "arguments": arguments}
            )
        finally:
            code, stderr = await session.close()

    assert len(requests) == 2
    assert requests[0] == requests[1]
    assert requests[0].startswith(b"GET ")
    assert code == 0
    result = child(response, "result")
    leaks: list[str] = []
    for client, output in (
        ("CLI", cli.stdout + cli.stderr),
        ("MCP", json.dumps(session.lines).encode() + stderr),
    ):
        if CREDENTIAL.encode() in output or (
            private is not None and private.encode() in output
        ):
            leaks.append(client)
    assert not leaks, "Clients disclosed private data from a read"
    return cli, result


async def assert_invalid_read(
    document: JsonObject,
    command: list[str],
    tool: str,
    arguments: JsonObject,
    *,
    private: str,
) -> None:
    cli, result = await read_through_clients(
        document, command, tool, arguments, private=private
    )

    assert cli.code == 1
    assert result["isError"] is True
    assert result["structuredContent"] == json.loads(cli.stdout)
    error = child(result, "structuredContent", "error")
    assert error["code"] == "CLT003"
    assert child(error, "details")["reason"] == "schema"


@pytest.mark.asyncio
async def test_cli_and_mcp_refuse_a_foreign_run_in_an_event_page() -> None:
    run = "run_" + "1" * 26
    other = "run_" + "2" * 26
    event: JsonObject = {
        "at": "2026-12-18T09:00:00.000000Z",
        "actor": {"kind": "system", "component": "scheduler"},
        "run_id": run,
        "node_instance_id": None,
        "attempt_id": None,
    }
    page: JsonObject = {
        "graph": "pipeline",
        "graph_version_id": "gv_" + "2" * 26,
        "graph_version_number": 1,
        "items": [
            {**event, "id": "event_" + "3" * 26, "kind": "run.started"},
            {
                **event,
                "id": "event_" + "4" * 26,
                "kind": "run.succeeded",
                "run_id": other,
            },
            {**event, "id": "event_" + "5" * 26, "kind": "run.failed"},
        ],
        "next_cursor": None,
        "observed_at": event["at"],
    }
    RunEventPage.model_validate(page)

    await assert_invalid_read(
        page,
        ["events", run, "--json"],
        "kora_runs",
        {"mode": "events", "namespace": "default", "run_id": run},
        private=other,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "reason"),
    [
        ("node.failed", "concurrency_limit"),
        ("run.failed", "execution_recovery"),
        ("node.waiting", "timeout"),
        ("node.waiting", "future_wait_reason"),
        ("node.waiting", "private-wait-details"),
    ],
)
async def test_cli_and_mcp_reject_reasons_outside_the_event_contract(
    kind: str, reason: str
) -> None:
    run = "run_" + "1" * 26
    at = "2026-12-18T09:00:00.000000Z"
    page: JsonObject = {
        "graph": "pipeline",
        "graph_version_id": "gv_" + "2" * 26,
        "graph_version_number": 1,
        "items": [
            {
                "id": "event_" + "3" * 26,
                "kind": kind,
                "at": at,
                "actor": {"kind": "system", "component": "scheduler"},
                "run_id": run,
                "node_instance_id": "node_" + "4" * 26,
                "attempt_id": None,
                "reason": reason,
            }
        ],
        "next_cursor": None,
        "observed_at": at,
    }

    await assert_invalid_read(
        page,
        ["events", run, "--json"],
        "kora_runs",
        {"mode": "events", "namespace": "default", "run_id": run},
        private=reason,
    )


@pytest.mark.asyncio
async def test_clients_refuse_another_versions_schema() -> None:
    version = "gv_" + "1" * 26
    other = "gv_" + "2" * 26
    details: JsonObject = {
        "graph": "pipeline",
        "graph_version_id": other,
        "number": 2,
        "params_schema": {},
    }

    await assert_invalid_read(
        details,
        ["launchable-graphs", "pipeline", "--graph-version", version, "--json"],
        "kora_launchable_graphs",
        {"namespace": "default", "graph": "pipeline", "graph_version": version},
        private=other,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["foreign", "truncated", "oversized"])
async def test_clients_refuse_inconsistent_or_unbounded_inputs(fault: str) -> None:
    run = "run_" + "1" * 26
    marker = "private-input-canary"
    document: JsonObject = {
        "graph": "pipeline",
        "graph_version_id": "gv_" + "1" * 26,
        "graph_version_number": 1,
        "run_id": "run_" + "2" * 26 if fault == "foreign" else run,
        "params": {"name": marker + ("x" * 16384 if fault == "oversized" else "")},
        "truncated": fault == "truncated",
    }

    await assert_invalid_read(
        document,
        ["inputs", run, "--json"],
        "kora_inputs",
        {"namespace": "default", "run_id": run},
        private=marker,
    )
