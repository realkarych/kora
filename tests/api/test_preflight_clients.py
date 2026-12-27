import json
from pathlib import Path

import pytest

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.client import ClientError, Failure, KoraClient
from kora.client.documents import graph_deployment
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.models.graphs import DeployResponse
from kora.models.preflight import AccountStatus, ExecutorEvidence, PreflightResponse
from tests.api.deployment_cases import (
    HARNESS,
    NAMESPACE,
    deployment_token,
    preparer,
    skeleton_ir,
    write_graph,
)
from tests.api.personal_mcp import tool
from tests.api.support import api_capture, application, deployment_services, storage_dir
from tests.api.test_readme_examples import personal
from tests.cli.process import kora
from tests.client.support import (
    CREDENTIAL,
    Reader,
    Writer,
    peer,
    read_request,
    reply,
    running_app,
)
from tests.mcp.session import start

__all__ = ["api_capture", "preparer", "storage_dir"]

EXAMPLE = Path(__file__).resolve().parents[2] / "examples/ci-decision/graph.py"


@pytest.mark.asyncio
async def test_preflight_source_checks_the_intended_graph_without_a_run(
    storage_dir: Path, api_capture: Capture, preparer: DeploymentPreparer
) -> None:
    async with personal(storage_dir, api_capture, preparer, []) as app:
        command = ("preflight", str(EXAMPLE))

        document = await app.cli(*command, "--json")
        summary = await app.cli(*command)
        listing = await app.client.list_launchable_graphs("default")
        deployed = await app.cli("deploy", str(EXAMPLE), "--json")

    checked = PreflightResponse.model_validate_json(document)
    receipt = DeployResponse.model_validate_json(deployed)
    assert checked.installation.valid
    assert checked.operator
    assert checked.account is AccountStatus.NOT_REQUIRED
    assert checked.executor is ExecutorEvidence.PERSONAL_UNVERIFIED
    assert checked.ir_digest == receipt.ir_digest
    assert b"personal worker not checked" in summary
    assert not listing.response.items
    assert not receipt.reused
    assert not app.turns
    assert app.delivered.empty()


@pytest.mark.asyncio
@pytest.mark.parametrize("supported", [True, False])
async def test_preflight_http_cli_and_authoring_mcp_return_one_assessment(
    tmp_path: Path,
    database: Database,
    api_capture: Capture,
    preparer: DeploymentPreparer,
    supported: bool,
) -> None:
    token = await deployment_token(database)
    app = application(
        database, api_capture, deployment_services(database, preparer, HARNESS)
    )
    ir = skeleton_ir(harness=HARNESS if supported else "claude")
    graph = write_graph(tmp_path, "candidate.yaml", ir)
    request = graph_deployment(ir).request

    async with running_app(app) as origin, KoraClient(origin, token) as client:
        expected = await client.preflight(NAMESPACE, request)
        env = {"KORA_URL": origin, "KORA_TOKEN": token}
        machine = await kora(["preflight", str(graph), "--json"], env)
        human = await kora(["preflight", str(graph)], env)
        session = await start({"KORA_URL": origin, "KORA_MCP_TOKEN": token})
        try:
            result = await tool(session, "kora_preflight", {"path": str(graph)})
        finally:
            status, stderr = await session.close()
        listing = await client.list_launchable_graphs(NAMESPACE)

    assert machine.code == human.code == status == 0
    assert not machine.stderr
    assert not human.stderr
    assert token.encode() not in stderr + human.stdout + machine.stdout
    assert json.loads(machine.stdout) == expected.document == result
    assert expected.response.installation.valid is supported
    assert not listing.response.items
    if not supported:
        first = expected.response.installation.errors[0]
        assert b"unsupported" in human.stdout
        assert first.code.encode() in human.stdout


@pytest.mark.asyncio
async def test_client_refuses_a_preflight_report_for_different_ir() -> None:
    request = graph_deployment(skeleton_ir()).request
    body = json.dumps(
        {
            "installation": {
                "valid": True,
                "errors": [],
                "warnings": [],
                "errors_omitted": 0,
                "warnings_omitted": 0,
            },
            "ir_digest": "0" * 64,
            "operator": True,
            "account": "not_required",
            "executor": "personal_unverified",
        }
    ).encode()
    PreflightResponse.model_validate_json(body)

    async def mismatched(reader: Reader, writer: Writer) -> None:
        await read_request(reader)
        reply(writer, body, headers=(b"X-Request-ID: req_check",))

    async with peer(mismatched) as api, KoraClient(api.url, CREDENTIAL) as client:
        with pytest.raises(ClientError) as refused:
            await client.preflight(NAMESPACE, request)

    assert refused.value.reason is Failure.SCHEMA
