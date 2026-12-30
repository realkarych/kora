import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import cast

import pytest
from pydantic import ValidationError

from kora.client import ApiError, ClientError, KoraClient
from kora.client.errors import Failure, Outcome
from kora.ir.json import JsonObject
from kora.models.experiments import ExperimentCommand
from kora.models.team_admin import AdminMembersCommand
from tests.cli.process import kora
from tests.client.support import CREDENTIAL, Reader, Writer, peer, read_request, reply
from tests.engine.graph_output_cases import child
from tests.mcp.session import StdioSession, start

RUN = "run_" + "1" * 26
PRIVATE = "private-marker"
LABEL: JsonObject = {
    "action": "label",
    "key": PRIVATE,
    "item": "1" * 26,
    "revision": 0,
    "label": {"topic": "billing"},
}


@asynccontextmanager
async def local_clients() -> AsyncGenerator[tuple[KoraClient, StdioSession]]:
    requests: list[bytes] = []

    async def handle(reader: Reader, writer: Writer) -> None:
        requests.append(await read_request(reader))
        reply(writer)

    async with peer(handle) as api, KoraClient(api.url, CREDENTIAL) as client:
        session = await start(
            {
                "KORA_URL": api.url,
                "KORA_MCP_TOKEN": CREDENTIAL,
                "KORA_LOG_LEVEL": "DEBUG",
            },
            "operating",
        )
        try:
            yield client, session
        finally:
            code, stderr = await session.close()

    assert code == 0
    assert not requests
    output = json.dumps(session.lines).encode() + stderr
    assert PRIVATE.encode() not in output
    assert CREDENTIAL.encode() not in output


async def call(session: StdioSession, tool: str, arguments: JsonObject) -> JsonObject:
    response = await session.request(
        "tools/call", {"name": tool, "arguments": {"namespace": "default", **arguments}}
    )
    result = child(response, "result")

    assert result["isError"] is True
    envelope = child(result, "structuredContent")
    [block] = cast("list[JsonObject]", result["content"])
    assert block["type"] == "text"
    assert json.loads(str(block["text"])) == envelope
    error = child(envelope, "error")
    assert error["code"] == "API003"
    assert error["origin"] == "client"
    assert error["request_id"] is None
    assert error["retryable"] is False
    return envelope


@pytest.mark.asyncio
async def test_unknown_tool_with_valid_trigger_arguments_never_sends() -> None:
    request: JsonObject = {
        "name": "kora_unknown",
        "arguments": {"namespace": "default", "graph": "report"},
    }

    async with local_clients() as (_, session):
        response = await session.request("tools/call", request)

    result = child(response, "result")
    assert result["isError"] is True


@pytest.mark.asyncio
async def test_malformed_artifact_ids_match_cli_before_transport() -> None:
    bad = f"{PRIVATE}/value"
    results: list[tuple[ApiError, JsonObject, JsonObject]] = []

    async with local_clients() as (client, session):
        for tool, options in (
            ("artifact", []),
            ("lineage", ["--direction", "upstream"]),
        ):
            request = (
                client.get_artifact("default", bad)
                if tool == "artifact"
                else client.get_artifact_lineage("default", bad, direction="upstream")
            )
            with pytest.raises(ApiError) as caught:
                await request
            arguments: JsonObject = {"artifact_id": bad}
            if tool == "lineage":
                arguments["direction"] = "upstream"
            mcp = await call(session, f"kora_{tool}", arguments)
            cli = await kora([tool, bad, *options, "--json"], {})
            assert (cli.code, cli.stderr) == (2, b"")
            results.append((caught.value, mcp, json.loads(cli.stdout)))

    for error, mcp, document in results:
        assert (error.status, error.code) == (422, "API003")
        assert error.correlation.request_id is None
        assert error.body == json.loads(error.content) == mcp == document
        assert child(document, "error", "details") == {
            "field_path": "artifact_id",
            "rule": "invalid_artifact_id",
            "expected": "1-255 ASCII letters, digits, underscores or hyphens",
        }
        assert PRIVATE not in str(error)
        assert "artifact_id" in str(error)
        assert "1-255 ASCII" in str(error)


@pytest.mark.asyncio
async def test_invalid_run_id_guidance_for_all_run_tools_and_follow() -> None:
    bad = "run_" + PRIVATE
    targets: list[tuple[str, JsonObject]] = [
        ("runs", {"mode": "events"}),
        ("cost", {}),
        ("inputs", {}),
        ("result", {}),
        ("actions", {}),
        ("artifacts", {}),
        ("cancel", {"preview": True}),
        ("cancel", {"preview": False, "revision": "a" * 64}),
    ]

    async with local_clients() as (client, session):
        with pytest.raises(ApiError) as caught:
            await client.list_run_events("default", bad)
        responses = [
            await call(session, f"kora_{name}", {"run_id": bad, **arguments})
            for name, arguments in targets
        ]
        follow = await call(
            session, "kora_runs", {"mode": "events", "run_id": RUN, "follow": True}
        )
        cli = await kora(["events", bad, "--json"], {})
        unsupported = await kora(["events", RUN, "--follow", "--json"], {})

    assert (caught.value.status, caught.value.code) == (422, "API003")
    assert (cli.code, unsupported.code) == (2, 1)
    assert cli.stderr == unsupported.stderr == b""
    for document in responses:
        assert document == json.loads(cli.stdout) == caught.value.body
        assert child(document, "error", "details") == {
            "field_path": "run_id",
            "rule": "invalid_run_id",
            "expected": "run_ followed by a 26-character ULID",
        }
    assert (
        child(follow, "error", "details")
        == json.loads(unsupported.stdout)["error"]["details"]
    )
    assert child(follow, "error", "details") == {
        "field_path": "follow",
        "rule": "unsupported_option",
        "expected": "omit follow",
    }


@pytest.mark.asyncio
async def test_path_bounds_and_destination_guards_do_not_send_requests() -> None:
    invalid = ["", "x" * 256, "é", "a\n", PRIVATE + "?key", "x%2F" + PRIVATE]

    async with local_clients() as (client, session):
        for value in invalid:
            with pytest.raises(ApiError) as caught:
                await client.get_artifact("default", value)
            result = await call(session, "kora_artifact", {"artifact_id": value})
            assert result == caught.value.body
        with pytest.raises(ClientError) as namespace:
            await client.get_artifact("bad/namespace", "valid")
        with pytest.raises(ClientError) as traversal:
            await client.get_artifact_lineage(
                "default", "../escape", direction="upstream"
            )

    for refusal in (namespace, traversal):
        assert refusal.value.reason is Failure.DESTINATION_POLICY
        assert refusal.value.outcome is Outcome.NOT_SENT


@pytest.mark.asyncio
async def test_membership_flags_distinguish_false_from_omission_before_transport() -> (
    None
):
    owner = "1" * 26
    commands = (
        AdminMembersCommand(action="list", namespace="default", viewer=False),
        AdminMembersCommand(
            action="remove", namespace="default", owner_id=owner, approve=False
        ),
        AdminMembersCommand(
            action="set",
            namespace="default",
            owner_id=owner,
            viewer=True,
            operator=False,
            editor=False,
            admin=False,
            transcripts=False,
        ),
    )
    refusals: list[ClientError] = []

    async with local_clients() as (client, _):
        for command in commands:
            with pytest.raises(ClientError) as caught:
                await client.admin_members(command)
            refusals.append(caught.value)

    for refusal in refusals:
        assert refusal.reason is Failure.DESTINATION_POLICY
        assert refusal.outcome is Outcome.NOT_SENT


@pytest.mark.asyncio
async def test_label_errors_identify_only_declared_fields() -> None:
    missing = {key: value for key, value in LABEL.items() if key != "label"}
    cases: list[tuple[JsonObject, str, str, str]] = [
        (missing, "label", "required", "topic"),
        (
            {**LABEL, "label": {"topic": PRIVATE + "!"}},
            "label.topic",
            "enum",
            "outcome",
        ),
        ({**LABEL, "item": PRIVATE}, "item", "invalid_id", "ULID"),
        ({**LABEL, "revision": 3}, "revision", "maximum", "0 to 2"),
        ({**LABEL, "label": {}}, "label.topic", "required", "outcome"),
        ({**LABEL, "label": {PRIVATE: 1}}, "label", "additionalProperties", "topic"),
        ({**LABEL, "revision": True}, "revision", "type", "integer"),
        ({**LABEL, "item": None}, "item", "required", "ULID"),
    ]
    results: list[JsonObject] = []

    async with local_clients() as (_, session):
        for command, _, _, _ in cases:
            result = await call(
                session,
                "kora_experiment_action",
                {"graph": "support_topic", "command": command},
            )
            cli = await kora(
                ["experiment", "action", "support_topic", "--json"],
                {},
                stdin=json.dumps(command).encode(),
            )
            assert (cli.code, cli.stderr) == (2, b"")
            assert result == json.loads(cli.stdout)
            results.append(child(result, "error"))
        with pytest.raises(ValidationError) as missing_label:
            ExperimentCommand.model_validate(missing)
        corrected = ExperimentCommand.model_validate(LABEL)

    assert "label with a topic" in str(missing_label.value)
    assert PRIVATE not in str(missing_label.value)
    assert corrected.revision == 0
    for error, (_, field, rule, expectation) in zip(results, cases, strict=True):
        details = child(error, "details")
        assert details["field_path"] == field
        assert details["rule"] == rule
        assert expectation in str(details["expected"])
        if field in ("label", "label.topic"):
            assert "outcomes" in str(details["expected"])
            assert "instructions" in str(details["expected"])
        assert field in str(error["message"])
        assert expectation in str(error["message"])


@pytest.mark.asyncio
async def test_discovery_describes_optional_routes_without_probing_service() -> None:
    async with local_clients() as (_, session):
        listed = await session.request("tools/list", {})

    tools = cast("list[JsonObject]", child(listed, "result")["tools"])
    descriptions = {str(tool["name"]): str(tool["description"]) for tool in tools}
    for name in ("kora_webhook", "kora_candidates", "kora_inbox"):
        assert "optional route" in descriptions[name].lower()
        assert "API001" in descriptions[name]
        assert "/api/v1/openapi.json" in descriptions[name]
    assert "HTTPS" in descriptions["kora_webhook"]
    assert "team installation" in descriptions["kora_candidates"]
    assert "kora serve-team" in descriptions["kora_inbox"]
    assert "label with topic" in descriptions["kora_experiment_action"]
    assert "outcomes" in descriptions["kora_experiment_action"]
    assert "instructions" in descriptions["kora_experiment_action"]
