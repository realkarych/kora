import asyncio
import json
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from typing import Literal

import pytest
from sqlalchemy import select

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.client import KoraClient
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.tables import artifact_version
from kora.ir.agent_session import parse_agent_session_json
from kora.ir.json import JsonObject
from kora.models.errors import ValidationDetails
from kora.models.graphs import DeployResponse
from kora.models.launchable_graphs import LaunchableGraphDetails
from kora.models.run_result import RunResult
from kora.models.runs import AcceptedRun
from kora.models.worker_claims import WorkerClaim
from kora.plugins.harness.codex.launch_configuration import CODEX_VERSION
from kora.plugins.harness.pi.personal_stream import MODEL as PI_MODEL
from kora.plugins.harness.pi.staged import PI_SUITE_VERSION
from kora.plugins.storage.content_files import content_path
from kora.protocols.storage_models import ContentRef
from kora.protocols.time import SystemClock
from kora.standalone._startup import prepare_database, prepare_directory
from kora.standalone.personal_service import PersonalService
from tests.api.deployment_cases import preparer, write_graph
from tests.api.personal_mcp import running_worker, saved_result, tool, tools
from tests.api.support import api_capture, storage_dir
from tests.api.test_report_scenario import recorded_service
from tests.cli.process import kora
from tests.client.support import running_app
from tests.engine.graph_output_cases import child
from tests.plugins.authentication.support import AuthorityClock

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


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", ["codex", "pi"])
async def test_personal_mcp_publishes_new_source_and_reopens_its_result(
    tmp_path: Path,
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
    harness: Literal["codex", "pi"],
) -> None:
    source = tmp_path / "route_issue.py"
    source.write_text(SOURCE.replace('"codex"', f'"{harness}"'), encoding="utf-8")
    clock = SystemClock()
    settings, exists = prepare_directory(storage_dir)
    issued = await prepare_database(settings, exists, clock)
    cli, token = issued.cli_credential, issued.mcp_credential
    if cli is None or token is None:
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
        harness=harness,
    )

    try:
        async with (
            running_app(service.application(preparer)) as origin,
            tools(origin, issued, "authoring", ISSUE) as author,
            tools(origin, issued, "operating", ISSUE) as operator,
        ):
            await service.recover()
            compiled = await author.compile(source)
            assert compiled.get("isError") is not True
            document = child(compiled, "structuredContent")
            mismatched = deepcopy(document)
            config = child(mismatched, "graph", "nodes", "assign", "config")
            config["harness"] = "pi" if harness == "codex" else "codex"
            wrong = write_graph(tmp_path, "mismatched.json", mismatched)
            refused = await tool(
                author, "kora_deploy", {"path": str(wrong)}, error="API003"
            )
            findings = ValidationDetails.model_validate(
                child(refused, "error", "details")
            )
            deployed = await author.call(write_graph(tmp_path, "graph.json", document))
            assert deployed.get("isError") is not True
            version = DeployResponse.model_validate(
                child(deployed, "structuredContent")
            )
            card = LaunchableGraphDetails.model_validate(
                await tool(operator, "kora_launchable_graphs", TARGET)
            )
            request: JsonObject = {
                **TARGET,
                "graph_version": card.graph_version_id,
                "idempotency_key": "issue-42",
            }
            await tool(operator, "kora_trigger", request, error="API003")
            accepted = AcceptedRun.model_validate(
                await tool(
                    operator, "kora_trigger", {**request, "params": {"issue": ISSUE}}
                )
            )
            async with running_worker(service):
                claim = await asyncio.wait_for(delivered.get(), 40)
            saved = RunResult.model_validate(
                await saved_result(operator, accepted.run_id)
            )
    finally:
        await database.close_sqlite_serving()

    settings, exists = prepare_directory(storage_dir)
    snapshot = AuthorityClock(clock.now())
    reopened = await prepare_database(settings, exists, snapshot)
    database = Database(settings, observe_sqlite_serving=True)
    try:
        reader = PersonalService(
            database,
            storage_dir / "unused",
            snapshot,
            api_capture.diagnostics,
            harness=harness,
        )
        async with (
            running_app(reader.application(preparer)) as origin,
            KoraClient(origin, cli) as client,
            tools(origin, issued, "operating", ISSUE) as operator,
        ):
            await reader.recover()
            run_id = accepted.run_id
            restored = await saved_result(operator, run_id)
            cost = await tool(
                operator, "kora_cost", {"namespace": "default", "run_id": run_id}
            )
            result = await client.get_run_result("default", run_id)
            usage_tree = await client.get_run_cost("default", run_id)
            env = {"KORA_URL": origin, "KORA_TOKEN": cli, "KORA_NAMESPACE": "default"}
            cli_result = await kora(["result", run_id, "--json"], env)
            cli_cost = await kora(["cost", run_id, "--json"], env)
            async with database.read_transaction() as connection:
                stored = await connection.scalar(
                    select(artifact_version.c.storage_ref).where(
                        artifact_version.c.attempt_id == claim.attempt_id,
                        artifact_version.c.output_name == "session",
                    )
                )
            assert isinstance(stored, str)
            ref = ContentRef.model_validate_json(stored)
            path = (reader.root / "artifacts").joinpath(*content_path(ref.address))
            session = parse_agent_session_json(path.read_bytes()).value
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
    assert [error.code for error in findings.errors] == ["IR018"]
    assert not version.reused
    assert card.graph == TARGET["graph"]
    assert (
        card.graph_version_id == version.graph_version_id == accepted.graph_version_id
    )
    assert card.params_schema["required"] == ["issue"]
    assert turns == [
        "Route guide errors to docs and software defects to engineering.\n\n"
        'Input data (JSON)\n{"issue":"The setup guide links to a missing page."}'
    ]
    assert saved.run_id == accepted.run_id == "run_" + claim.run_id
    assert saved.graph_version_id == version.graph_version_id
    assert saved.node_path == "assign"
    assert saved.attempt_id == "att_" + claim.attempt_id
    assert saved.output == {"owner": "docs"}
    metadata = child(session, "metadata")
    assert metadata["harness"] == claim.resolved_config["harness"] == harness
    assert metadata["installed_version"] == (
        PI_SUITE_VERSION if harness == "pi" else CODEX_VERSION
    )
    (usage,) = saved.usage
    assert usage.model == (PI_MODEL if harness == "pi" else "fixture")
    assert usage.billing_class == "subscription"
    assert usage.reported_usd is None
    assert usage_tree.response.cost.usd_estimate is None
    totals = usage_tree.response.token_totals
    assert usage.input_tokens == totals.input_tokens == 50
    assert usage.output_tokens == totals.output_tokens == 10
    assert ("reasoning_tokens" in totals.unknown_token_fields) == (harness == "pi")
    assert result.response == saved
    assert cli_result.code == cli_cost.code == 0
    assert json.loads(cli_result.stdout) == result.document == restored
    assert json.loads(cli_cost.stdout) == usage_tree.document == cost
