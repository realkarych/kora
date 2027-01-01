import json
from pathlib import Path
from typing import cast

import pytest

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.ir.json import JsonObject
from kora.models.graphs import DeployResponse
from kora.models.runs import AcceptedRun
from tests.api.deployment_cases import (
    HARNESS,
    NAMESPACE,
    deployment_token,
    preparer,
    skeleton_ir,
    write_graph,
)
from tests.api.support import api_capture, application, deployment_services
from tests.cli.process import kora
from tests.client.support import (
    Reader,
    Writer,
    closed_origin,
    peer,
    read_request,
    reply,
    running_app,
)
from tests.engine.graph_output_cases import child
from tests.engine.start_cases import start_rows
from tests.mcp.session import start

__all__ = ["api_capture", "preparer"]


@pytest.mark.asyncio
async def test_operating_stdio_refuses_lossy_number_tokens_before_transport() -> None:
    session = await start(
        {
            "KORA_URL": closed_origin(),
            "KORA_MCP_TOKEN": "token",
            "KORA_LOG_LEVEL": "DEBUG",
        },
        "operating",
    )
    target: JsonObject = {
        "namespace": "default",
        "graph": "report",
        "params": {"nested": ["private-number", "number-token"]},
    }
    weekly: JsonObject = {
        **target,
        "action": "set",
        "graph_version": "gv_" + "0" * 26,
        "cron": "0 9 * * FRI",
        "timezone": "UTC",
    }
    tokens = (
        "9007199254740993.0",
        "9007199254740992.5",
        "-9.007199254740993e15",
        "1.0000000000000001",
        "1e25",
        "1e400",
        "1e-" + "9" * 10_000,
        "9" * 10_000 + ".0",
    )
    results: list[JsonObject] = []
    stdin = session.process.stdin
    assert stdin is not None

    try:
        for tool, arguments in (("kora_trigger", target), ("kora_schedule", weekly)):
            for token in tokens:
                session.sequence += 1
                message = {
                    "jsonrpc": "2.0",
                    "id": session.sequence,
                    "method": "tools/call",
                    "params": {"name": tool, "arguments": arguments},
                }
                line = json.dumps(message).replace('"number-token"', token)
                stdin.write(line.encode() + b"\n")
                await stdin.drain()
                reply = await session.response(session.sequence)
                results.append(child(reply, "result"))
        following = await session.request("tools/list", {})
    finally:
        code, stderr = await session.close()

    assert all(result["isError"] is True for result in results)
    assert all("structuredContent" not in result for result in results)
    assert all(
        "params.nested[1]" in str(result["content"])
        and "precision" in str(result["content"])
        for result in results
    )
    rules = ["number_precision"] * 5 + ["number_range"] * 3
    for result, rule in zip(results, rules * 2, strict=True):
        assert rule in str(result["content"])
    assert child(following, "result")["tools"]
    assert code == 0
    assert b"mcp.tool.finished" not in stderr
    assert b"private-number" not in stderr
    assert "private-number" not in str(results)
    assert all(token not in str(results) for token in tokens)


@pytest.mark.asyncio
async def test_numeric_refusal_stops_at_first_unsafe_key() -> None:
    session = await start(
        {"KORA_URL": closed_origin(), "KORA_MCP_TOKEN": "token"}, "operating"
    )
    message = {
        "jsonrpc": "2.0",
        "id": session.sequence + 1,
        "method": "tools/call",
        "params": {
            "name": "kora_trigger",
            "arguments": {
                "namespace": "default",
                "graph": "report",
                "params": {"items": [{"private-key": {"secret": "number-token"}}]},
            },
        },
    }
    line = json.dumps(message).replace('"number-token"', "1e400")
    stdin = session.process.stdin
    assert stdin is not None

    try:
        stdin.write(line.encode() + b"\n")
        await stdin.drain()
        response = await session.response(session.sequence + 1)
    finally:
        code, stderr = await session.close()

    assert code == 0
    result = child(response, "result")
    assert result["isError"] is True
    assert "params.items[0]: number_range" in str(result["content"])
    for text in ("private-key", "secret", "1e400"):
        assert text not in str(result)
        assert text.encode() not in stderr


@pytest.mark.asyncio
async def test_operating_tool_schemas_and_run_filter_errors() -> None:
    session = await start(
        {"KORA_URL": closed_origin(), "KORA_MCP_TOKEN": "token"}, "operating"
    )
    instant = "2026-11-05T00:00:00Z"
    cases: list[tuple[JsonObject, str]] = [
        (
            {"mode": "events", "graph": "private", "run_id": "private"},
            "does not accept list filters",
        ),
        ({"mode": "events", "graph": None}, "does not accept list filters"),
        ({"run_id": "private"}, "does not accept run_id"),
        ({"mode": "events", "run_id": "run_01ABC"}, "valid run_id"),
        ({"mode": "private"}, "mode='events' or mode='list'"),
        ({"namespace": "private-value"}, "Invalid namespace"),
        ({"limit": 101}, "1 to 100"),
        ({"limit": "privateé"}, "Invalid limit"),
        ({"cursor": "privateé"}, "Invalid cursor"),
        ({"since": "private"}, "UTC RFC 3339"),
        ({"until": "2026-02-30T00:00:00Z"}, "Invalid until"),
        ({"status": "private"}, "Invalid status"),
        ({"since": instant, "until": instant}, "since < until"),
        ({"private-key": "private"}, "Invalid namespace run list arguments"),
    ]
    results: list[JsonObject] = []

    try:
        listed = await session.request("tools/list", {})
        missing_id = await session.request(
            "tools/call",
            {
                "name": "kora_runs",
                "arguments": {"mode": "events", "namespace": "default"},
            },
        )
        for fields, _ in cases:
            response = await session.request(
                "tools/call",
                {
                    "name": "kora_runs",
                    "arguments": {"mode": "list", "namespace": "default", **fields},
                },
            )
            results.append(child(response, "result"))
    finally:
        code, stderr = await session.close()

    assert code == 0
    assert b"private" not in stderr
    for (_, expected), result in zip(cases, results, strict=True):
        assert result["isError"] is True
        assert expected in str(result["content"])
        assert "private" not in str(result)
    hint = cast("list[JsonObject]", results[0]["content"])[0]["text"]
    assert isinstance(hint, str)
    assert 'mode="events"' in hint
    assert "Remove these filters" in hint
    assert "graph, target, status, since, until" in hint
    assert "keep your existing" in hint
    assert "namespace and run_id" in hint
    assert "run_01" not in hint
    assert "run_01ABC" not in str(results)
    assert b"run_01ABC" not in stderr
    tools = cast("list[JsonObject]", child(listed, "result")["tools"])
    for tool in tools:
        schema = child(tool, "inputSchema")
        assert schema["type"] == "object"
        assert not {"oneOf", "anyOf", "allOf"}.intersection(schema), tool["name"]
    (runs,) = (tool for tool in tools if tool["name"] == "kora_runs")
    schema = child(runs, "inputSchema")
    assert schema["required"] == ["namespace", "mode"]
    assert schema["additionalProperties"] is False
    assert child(schema, "properties", "mode")["enum"] == ["events", "list"]
    assert "run_id" in child(schema, "properties")
    for phrase in ('mode="events"', "run_id", "kora_session", "kora_cost", "unsettled"):
        assert phrase in str(runs["description"])
    descriptions = {str(tool["name"]): str(tool["description"]) for tool in tools}
    assert "API003" in descriptions["kora_trigger"]
    for phrase in ("API006", "cancellable=false", "Preview again for a stale revision"):
        assert phrase in descriptions["kora_cancel"]
    assert "paused=true" in descriptions["kora_schedule"]
    for name in ("kora_inbox", "kora_respond"):
        assert "kora serve-team" in descriptions[name]
    for name in ("kora_bound_inbox", "kora_bound_respond"):
        assert "approve=true" in descriptions[name]
    assert "kora_runs" in descriptions["kora_result"]
    assert child(missing_id, "result")["isError"] is True


@pytest.mark.asyncio
async def test_cancel_preview_explains_terminal_status_and_keeps_the_page() -> None:
    run_id = "run_" + "1" * 26
    page: dict[str, object] = {
        "run_id": run_id,
        "run_status": "failed",
        "cancellable": False,
        "revision": "a" * 64,
        "affected_nodes": 0,
        "affected_attempts": 0,
        "outstanding_attempts": 0,
        "offset": 0,
        "node_ids": [],
        "attempt_ids": [],
        "next_cursor": None,
    }

    async def handle(reader: Reader, writer: Writer) -> None:
        await read_request(reader)
        reply(writer, json.dumps(page).encode())

    async with peer(handle) as api:
        session = await start(
            {"KORA_URL": api.url, "KORA_MCP_TOKEN": "token"}, "operating"
        )
        try:
            response = await session.request(
                "tools/call",
                {
                    "name": "kora_cancel",
                    "arguments": {"namespace": "default", "run_id": run_id},
                },
            )
        finally:
            code, _ = await session.close()

    result = child(response, "result")
    assert code == 0
    assert result["structuredContent"] == page
    assert "can no longer be cancelled" in str(result["content"])
    assert "preview" not in str(result["content"]).lower()


@pytest.mark.asyncio
async def test_mcp_trigger(
    database: Database,
    preparer: DeploymentPreparer,
    api_capture: Capture,
    tmp_path: Path,
) -> None:
    token = await deployment_token(database, NAMESPACE)
    app = application(
        database, api_capture, deployment_services(database, preparer, HARNESS)
    )
    ir = skeleton_ir()
    child(ir, "graph")["params"] = {}
    graph = write_graph(tmp_path, "skeleton.ir.json", ir)
    arguments: JsonObject = {
        "namespace": NAMESPACE,
        "graph": "skeleton",
        "idempotency_key": "mcp-start",
    }

    parameter_arguments: JsonObject = dict(arguments)
    parameter_arguments["idempotency_key"] = "mcp-params"
    parameter_arguments["params"] = {
        "number": -0.0,
        "text": "private-params\x00",
        "values": [9007199254740993, 9007199254740992.0, 0.1, 1.0, 1.5],
    }

    async with running_app(app) as origin:
        deployed = await kora(
            ["deploy", str(graph), "--json"], {"KORA_URL": origin, "KORA_TOKEN": token}
        )
        session = await start(
            {"KORA_URL": origin, "KORA_MCP_TOKEN": token, "KORA_LOG_LEVEL": "DEBUG"},
            "operating",
        )
        listed = await session.request("tools/list", {})
        first = await session.request(
            "tools/call", {"name": "kora_trigger", "arguments": arguments}
        )
        replay = await session.request(
            "tools/call", {"name": "kora_trigger", "arguments": arguments}
        )
        changed = await session.request(
            "tools/call",
            {
                "name": "kora_trigger",
                "arguments": arguments | {"allow_unenforced_secrets": True},
            },
        )
        unknown = await session.request(
            "tools/call",
            {"name": "kora_trigger", "arguments": arguments | {"unknown": {}}},
        )
        lossy = await session.request(
            "tools/call",
            {
                "name": "kora_trigger",
                "arguments": {**parameter_arguments, "params": {"number": 1e25}},
            },
        )
        parameterized = await session.request(
            "tools/call",
            {
                "name": "kora_trigger",
                "arguments": parameter_arguments,
            },
        )
        code, stderr = await session.close()

    tools = cast("list[JsonObject]", cast("JsonObject", listed["result"])["tools"])
    accepted = cast("JsonObject", first["result"])
    saved = cast("JsonObject", replay["result"])
    mismatch = cast("JsonObject", changed["result"])
    refused = cast("JsonObject", unknown["result"])
    parameter_result = cast("JsonObject", parameterized["result"])
    assert child(lossy, "result")["isError"] is True
    assert "structuredContent" not in child(lossy, "result")
    assert parameter_result.get("isError") is not True
    rows = await start_rows(database)
    assert any(
        row["params"]
        == (
            b'{"number":-0.0,"text":"private-params\\u0000",'
            b'"values":[9007199254740993,9007199254740992.0,0.1,1.0,1.5]}'
        )
        for row in rows["run_inputs"]
    )
    assert b"private-params" not in stderr
    assert deployed.code == 0
    assert [tool["name"] for tool in tools] == [
        "kora_trigger",
        "kora_session",
        "kora_runs",
        "kora_cancel",
        "kora_signal_run",
        "kora_resolve_run",
        "kora_cost",
        "kora_attempt_trace",
        "kora_prune_worktrees",
        "kora_patches",
        "kora_inputs",
        "kora_result",
        "kora_run_review",
        "kora_eval_compare",
        "kora_actions",
        "kora_artifacts",
        "kora_artifact",
        "kora_lineage",
        "kora_evaluations",
        "kora_evaluation_action",
        "kora_experiments",
        "kora_experiment_action",
        "kora_candidates",
        "kora_launchable_graphs",
        "kora_schedule",
        "kora_webhook",
        "kora_rotation_show",
        "kora_state_show",
        "kora_personal_inbox",
        "kora_inbox",
        "kora_respond",
        "kora_bound_inbox",
        "kora_bound_respond",
        "kora_admin_members",
        "kora_admin_account",
        "kora_admin_identities",
        "kora_admin_tokens",
    ]
    assert accepted.get("isError") is not True
    assert saved.get("isError") is not True
    assert saved["structuredContent"] == accepted["structuredContent"]
    receipt = AcceptedRun.model_validate(accepted["structuredContent"])
    version = DeployResponse.model_validate_json(deployed.stdout)
    assert receipt.graph_version_id == version.graph_version_id
    assert mismatch["isError"] is True
    error = cast(
        "JsonObject", cast("JsonObject", mismatch["structuredContent"])["error"]
    )
    assert error["code"] == "API004"
    assert refused["isError"] is True
    events = [
        cast("JsonObject", json.loads(line))
        for line in stderr.splitlines()
        if line.startswith(b"{")
    ]
    finished = [event for event in events if event["event"] == "mcp.tool.finished"]
    assert code == 0
    assert [(event["tool"], event["outcome"]) for event in finished] == [
        ("kora_trigger", "ok"),
        ("kora_trigger", "ok"),
        ("kora_trigger", "api_error"),
        ("kora_trigger", "ok"),
    ]
    assert token.encode() not in stderr
    assert b"mcp-start" not in stderr


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["run_failed", "run_in_progress", "run_cancelled"])
async def test_result_conflict_names_the_events_tool_and_retains_api_details(
    reason: str,
) -> None:
    details: JsonObject = {"reason": reason, "next_action": "check_runs_or_events"}
    if reason == "run_failed":
        details.update(failure_reason="cel_bound_exceeded", future_field=True)
    document: JsonObject = {
        "error": {
            "code": "API002",
            "message": "Operation conflicts with current state.",
            "details": details,
            "request_id": "req_saved",
            "location": None,
            "retryable": reason == "run_in_progress",
        }
    }
    body = json.dumps(document).encode()
    request: JsonObject = {
        "name": "kora_result",
        "arguments": {"namespace": "default", "run_id": "run_" + "1" * 26},
    }
    malformed = None

    async def handle(reader: Reader, writer: Writer) -> None:
        await read_request(reader)
        reply(writer, body, b"HTTP/1.1 409 Conflict")

    async with peer(handle) as api:
        session = await start(
            {"KORA_URL": api.url, "KORA_MCP_TOKEN": "token"}, "operating"
        )

        try:
            response = await session.request("tools/call", request)
            if reason == "run_failed":
                body = body.replace(b"cel_bound_exceeded", b"private-reason")
                malformed = await session.request("tools/call", request)
        finally:
            code, stderr = await session.close()

    result = child(response, "result")
    assert code == 0
    assert result["isError"] is True
    assert result["structuredContent"] == document
    assert 'kora_runs using mode="events"' in str(result["content"])
    assert "run_id" in str(result["content"])
    assert "kora_events" not in str(result["content"])
    if reason == "run_failed":
        assert malformed is not None
        rejected = child(malformed, "result")
        assert rejected["isError"] is True
        assert child(rejected, "structuredContent", "error")["code"] == "CLT003"
        assert b"private-reason" not in json.dumps(session.lines).encode() + stderr
