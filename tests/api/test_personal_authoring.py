import asyncio
import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from hashlib import sha256
from pathlib import Path

import pytest

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.ir.json import JsonObject
from kora.models.graphs import DeployResponse
from kora.models.launchable_graphs import LaunchableGraphDetails
from kora.models.run_events import RunEventPage
from kora.models.run_result import RunResult
from kora.models.runs import AcceptedRun
from kora.models.worker_claims import WorkerClaim
from kora.protocols.time import SystemClock
from kora.standalone._startup import prepare_database, prepare_directory
from kora.standalone.personal_service import PersonalService
from tests.api.deployment_cases import preparer
from tests.api.support import api_capture, storage_dir
from tests.api.test_report_scenario import recorded_service
from tests.client.support import running_app
from tests.engine.graph_output_cases import child
from tests.mcp.test_stdio_deploy import StdioSession, start, written

__all__ = ["api_capture", "preparer", "storage_dir"]

SOURCE = """from kora.artifacts import StructuredOutput

from kora import graph, node


@graph(
    namespace="default",
    runtime="local",
    params={
        "type": "object",
        "properties": {"issue": {"type": "string", "minLength": 1}},
        "required": ["issue"],
        "additionalProperties": False,
    },
)
def route_issue() -> None:
    _route = node.agent(
        "assign",
        harness="codex",
        prompt="Route guide errors to docs and software defects to engineering.",
        inputs={"data": "$params"},
        output={"summary": StructuredOutput},
        output_schema={
            "type": "object",
            "properties": {
                "owner": {"type": "string", "enum": ["docs", "engineering"]}
            },
            "required": ["owner"],
            "additionalProperties": False,
        },
    )
"""
TARGET: JsonObject = {"namespace": "default", "graph": "route_issue"}
ISSUE = "The setup guide links to a missing page."


@asynccontextmanager
async def tools(origin: str, token: str, role: str) -> AsyncGenerator[StdioSession]:
    session = await start({"KORA_URL": origin, "KORA_MCP_TOKEN": token}, role)
    try:
        yield session
    finally:
        code, stderr = await session.close()
        assert code == 0
        if (
            token.encode() in stderr
            or token in json.dumps(session.lines)
            or ISSUE.encode() in stderr
        ):
            raise AssertionError("MCP exposed a credential or logged a private input")


async def operate(
    session: StdioSession, name: str, arguments: JsonObject, *, refused: bool = False
) -> JsonObject:
    reply = await session.request("tools/call", {"name": name, "arguments": arguments})
    result = child(reply, "result")
    assert result.get("isError", False) is refused
    return child(result, "structuredContent")


@pytest.mark.asyncio
async def test_personal_mcp_publishes_new_source_and_reopens_its_result(
    tmp_path: Path,
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    source = tmp_path / "route_issue.py"
    source.write_text(SOURCE, encoding="utf-8")
    clock = SystemClock()
    settings, exists = prepare_directory(storage_dir)
    issued = await prepare_database(settings, exists, clock)
    cli, token = issued.cli_credential, issued.mcp_credential
    if cli is None or token is None or cli == token:
        raise AssertionError("Expected distinct initial credentials")
    turns: list[str] = []
    delivered: asyncio.Queue[WorkerClaim] = asyncio.Queue()
    database = Database(settings, observe_sqlite_serving=True)
    service = recorded_service(
        storage_dir,
        database,
        clock,
        api_capture,
        ['{"owner":"docs"}'],
        turns,
        delivered,
    )

    try:
        async with (
            running_app(service.application(preparer)) as origin,
            tools(origin, token, "authoring") as author,
            tools(origin, token, "operating") as operator,
        ):
            await service.recover()
            compiled = await author.compile(source)
            assert compiled.get("isError") is not True
            document = child(compiled, "structuredContent")
            deployed = await author.call(written(tmp_path, "graph.json", document))
            assert deployed.get("isError") is not True
            version = DeployResponse.model_validate(
                child(deployed, "structuredContent")
            )
            card = LaunchableGraphDetails.model_validate(
                await operate(operator, "kora_launchable_graphs", TARGET)
            )
            request: JsonObject = {
                **TARGET,
                "graph_version": card.graph_version_id,
                "idempotency_key": "issue-42",
            }
            invalid = await operate(operator, "kora_trigger", request, refused=True)
            accepted = AcceptedRun.model_validate(
                await operate(
                    operator, "kora_trigger", {**request, "params": {"issue": ISSUE}}
                )
            )
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(service.run())
                try:
                    claim = await asyncio.wait_for(delivered.get(), 40)
                finally:
                    service.stop()
            lookup: JsonObject = {"namespace": "default", "run_id": accepted.run_id}
            history = RunEventPage.model_validate(
                await operate(operator, "kora_runs", {**lookup, "mode": "events"})
            )
            saved = RunResult.model_validate(
                await operate(operator, "kora_result", lookup)
            )
    finally:
        await database.close_sqlite_serving()

    settings, exists = prepare_directory(storage_dir)
    reopened = await prepare_database(settings, exists, clock)
    database = Database(settings, observe_sqlite_serving=True)
    try:
        reader = PersonalService(
            database, storage_dir / "unused", clock, api_capture.diagnostics
        )
        async with (
            running_app(reader.application(preparer)) as origin,
            tools(origin, token, "operating") as operator,
        ):
            await reader.recover()
            restored = RunResult.model_validate(
                await operate(operator, "kora_result", lookup)
            )
    finally:
        await database.close_sqlite_serving()
    api_capture.finish()

    if reopened.cli_credential is not None or reopened.mcp_credential is not None:
        raise AssertionError("Reopening the database issued new credentials")
    if any(value.encode() in api_capture.reader.data for value in (cli, token, ISSUE)):
        raise AssertionError("Private data in API diagnostics")
    if any(secret in prompt for secret in (cli, token) for prompt in turns):
        raise AssertionError("The worker received a personal credential")
    assert (
        child(document, "meta")["source_digest"]
        == "sha256:" + sha256(source.read_bytes()).hexdigest()
    )
    assert not version.reused
    assert card.graph == TARGET["graph"]
    assert (
        card.graph_version_id == version.graph_version_id == accepted.graph_version_id
    )
    assert card.params_schema["required"] == ["issue"]
    assert child(invalid, "error")["code"] == "API003"
    assert turns == [
        "Route guide errors to docs and software defects to engineering.\n\n"
        'Input data (JSON)\n{"issue":"The setup guide links to a missing page."}'
    ]
    assert saved.run_id == accepted.run_id == "run_" + claim.run_id
    assert [
        event.run_id for event in history.items if event.kind == "run.succeeded"
    ] == [accepted.run_id]
    assert saved.graph_version_id == version.graph_version_id
    assert saved.node_path == "assign"
    assert saved.attempt_id == claim.attempt_id
    assert saved.output == {"owner": "docs"}
    (usage,) = saved.usage
    assert (usage.model, usage.input_tokens, usage.output_tokens) == ("fixture", 50, 10)
    assert restored == saved
