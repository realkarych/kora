import json
from dataclasses import replace
from pathlib import Path

import pytest

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.client import ClientError, Failure, KoraClient
from kora.client.documents import graph_deployment
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.ir.agent_workspace import RepositoryGrant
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
from tests.cli.test_compile_coding import REVISION, graph_source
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
    executable = storage_dir / "unused"
    executable.write_bytes(b"recorded")
    executable.chmod(0o700)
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
    assert b"sessionFlags" not in summary
    assert not listing.response.items
    assert not receipt.reused
    assert not app.turns
    assert app.delivered.empty()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("harness", "mcp", "personal_worker"),
    [
        ("codex", True, True),
        ("codex", False, True),
        ("pi", True, True),
        ("codex", True, False),
    ],
)
async def test_preflight_explains_codex_mcp_origins_only_in_personal_text(
    tmp_path: Path,
    database: Database,
    api_capture: Capture,
    preparer: DeploymentPreparer,
    harness: str,
    mcp: bool,
    personal_worker: bool,
) -> None:
    token = await deployment_token(database, "default")
    services = deployment_services(database, preparer, harness)
    selection = replace(
        services.selection,
        personal=personal_worker,
        team_agent=not personal_worker,
        local_team=not personal_worker,
        repository_grants=(RepositoryGrant("library", REVISION, True),),
    )
    app = application(database, api_capture, replace(services, selection=selection))
    source = tmp_path / "check.py"
    source.write_text(
        graph_source(harness, {"repo": "library", "rev": REVISION, "mcp": mcp})
    )
    command = ["preflight", str(source)]

    async with running_app(app) as origin:
        env = {"KORA_URL": origin, "KORA_TOKEN": token}
        text = await kora(command, env)
        machine = await kora([*command, "--json"], env)

    assert text.code == machine.code == 0
    checked = PreflightResponse.model_validate_json(machine.stdout)
    assert checked.installation.valid
    assert (checked.executor is ExecutorEvidence.PERSONAL_UNVERIFIED) is personal_worker
    assert b"sessionFlags" not in machine.stdout
    if personal_worker and harness == "codex" and mcp:
        assert b"config.toml" in text.stdout
        assert b"sessionFlags" in text.stdout
        assert b"tool availability" in text.stdout
    else:
        assert b"sessionFlags" not in text.stdout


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

    assert machine.code == human.code == (0 if supported else 1)
    assert status == 0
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


@pytest.mark.asyncio
async def test_invalid_ir_and_unsupported_secrets_identify_the_field(
    tmp_path: Path,
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    async with personal(storage_dir, api_capture, preparer, []) as app:
        ir = json.loads(await app.cli("compile", str(EXAMPLE), "--format", "json"))
        secrets = tmp_path / "secrets.json"
        secrets.write_text(json.dumps({**ir, "secrets": {}}))
        ir["graph"]["nodes"]["triage"]["kind"] = "private-value"
        malformed = tmp_path / "invalid.json"
        malformed.write_text(json.dumps(ir))

        checked = await kora(["preflight", str(secrets), "--json"], app.env)
        denied = await kora(["deploy", str(secrets), "--json"], app.env)
        failures = [
            await kora([command, str(malformed), "--json", *params], app.env)
            for command, params in (
                ("preflight", ()),
                ("deploy", ()),
                ("run", ("--param", 'job="test"', "--param", 'log="hello"')),
            )
        ]

    assert checked.code == denied.code == 1
    finding = json.loads(checked.stdout)["installation"]["errors"][0]
    assert finding == json.loads(denied.stdout)["error"]["details"]["errors"][0]
    assert finding["path"] == ["secrets"]
    assert finding["code"] == "IR028"
    assert "secrets" in finding["hint"]
    for failure in failures:
        assert failure.code == 1
        error = json.loads(failure.stdout)["error"]
        assert error["code"] == "API003"
        issue = error["details"]["errors"][0]
        assert issue["path"] == ["graph", "nodes", "triage", "kind"]
        assert "node kind" in issue["message"]
        assert b"private-value" not in failure.stdout
