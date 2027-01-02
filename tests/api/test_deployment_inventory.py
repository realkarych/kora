import json
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path

import pytest

from kora.api.exchange import ApiExchange
from kora.api.graph_deployment import DeploymentRefusal
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.graph_value_json import GraphValueFailure, GraphValueRejected
from kora.db.tokens import revoke_token
from kora.engine.graph_output_policy import OutputPublicationBinding
from kora.graph import CompiledGraph, compile_graph
from kora.ir.diagnostics import Diagnostic
from kora.ir.json import JsonObject
from kora.models.errors import ApiErrorEnvelope, ValidationDetails
from kora.models.graphs import DeployResponse
from kora.models.preflight import PreflightResponse
from kora.protocols.effective_artifact_type import BehaviorBinding, Role
from tests.api.deployment_cases import (
    DEFAULT_POLICY,
    HARNESS,
    SELECTION,
    SELECTORS,
    deployment_token,
    preparer,
    skeleton_ir,
)
from tests.api.personal_mcp import tool
from tests.api.support import api_capture, application, client_for, deployment_services
from tests.api.test_deploy_route import PATH, authorized, body, error_of, rows
from tests.cel_eval.isolated import isolated_owner
from tests.cli.process import kora
from tests.client.support import running_app
from tests.engine.graph_output_cases import child
from tests.engine.start_cases import start_rows
from tests.engine.test_saved_output_publication import ObservedInstallation
from tests.mcp.session import start
from tests.plugins.authentication.support import AuthorityClock, seed_case
from tests.support.output_bindings import publication_binding
from tests.support.parameter_bindings import parameter_binding

__all__ = ["api_capture", "preparer"]

BASE = "/api/v1/namespaces/default/graphs/audit"
SKELETON_PATHS = (PATH.removesuffix("/versions") + "/preflight", PATH)
MARKER = "private-inventory-marker"
SOURCE = """from pydantic import BaseModel
from kora.graph import (
    PARAMS, Export, Harness, Input, Runtime, graph, node, select, subgraph,
)

class Row(BaseModel):
    id: str

@subgraph
def examine() -> Export:
    item = node.agent(
        "inspect", harness=Harness.CODEX, prompt="{prompt}",
        inputs=[Input("row", PARAMS)], output_schema=Row,
    )
    return Export("result", item.summary)

@subgraph
def review() -> Export:
    item = node.agent(
        "verify", harness=Harness.CODEX, prompt="{prompt}",
        inputs=[Input("row", PARAMS)], output_schema=Row,
    )
    return Export("result", item.summary)

@graph(namespace="default", runtime=Runtime.LOCAL)
def audit() -> None:
    left = node.fan_out("left", items=select(PARAMS, "a"), body=examine, max_items={n})
    right = node.fan_out("right", items=select(PARAMS, "b"), body=review, max_items={n})
"""


def mapped_graph(directory: Path, max_items: int) -> JsonObject:
    source = directory / "graph.py"
    source.write_text(SOURCE.format(prompt=MARKER, n=max_items))
    compiled = compile_graph(source)
    assert isinstance(compiled, CompiledGraph)
    return compiled.document


def personal_app(
    database: Database, capture: Capture, preparer: DeploymentPreparer
) -> ApiExchange:
    services = deployment_services(database, preparer, "codex")
    personal = replace(services.selection, personal=True)
    return application(database, capture, replace(services, selection=personal))


def assert_inventory_refusal(envelope: ApiErrorEnvelope) -> None:
    error = envelope.error
    assert error.code == "API003"
    assert not error.retryable
    assert error.details == ValidationDetails(
        errors=(
            Diagnostic(
                code="API003",
                path=("graph", "nodes"),
                message=(
                    "The graph exceeds the output inventory budget. "
                    "Lower max_items on fan_out nodes, declare fewer outputs "
                    "or shorten large prompts."
                ),
            ),
        ),
        warnings=(),
        errors_omitted=0,
        warnings_omitted=0,
    )
    assert MARKER not in envelope.model_dump_json()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "max_items", [pytest.param(45, id="saved-inventory"), pytest.param(64, id="work")]
)
async def test_inventory_refusal_precedes_publication_and_allows_a_smaller_graph(
    tmp_path: Path,
    database: Database,
    api_capture: Capture,
    preparer: DeploymentPreparer,
    max_items: int,
) -> None:
    token = await deployment_token(database, "default")
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    app = personal_app(database, api_capture, preparer)
    excessive = body(mapped_graph(tmp_path, max_items), "audit")
    reduced = body(mapped_graph(tmp_path, 2), "audit")
    before = await start_rows(database)

    async with client_for(app) as client:
        refused = [
            await client.post(
                BASE + path,
                headers=headers,
                content=json.dumps(excessive, sort_keys=sort),
            )
            for path in ("/preflight", "/versions")
            for sort in (False, True)
        ]
        unpublished = await rows(database)
        after = await start_rows(database)
        checked = await client.post(BASE + "/preflight", headers=headers, json=reduced)
        published = await client.post(BASE + "/versions", headers=headers, json=reduced)

    for response in refused:
        assert response.status_code == 422
        assert_inventory_refusal(error_of(response))
    assert unpublished == (0, 0)
    assert after == before
    assert checked.status_code == 200
    assert PreflightResponse.model_validate_json(checked.content).installation.valid
    assert published.status_code == 201
    assert DeployResponse.model_validate_json(published.content).number == 1
    assert not preparer.busy
    assert database.units_in_flight() == 0
    assert MARKER not in repr(api_capture.finish())


@pytest.mark.asyncio
async def test_preflight_rechecks_access_before_returning_inventory_diagnostics(
    tmp_path: Path,
    database: Database,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    owner = await seed_case(database, "default")
    headers = {"Authorization": str(owner.request.authorization)}
    app = personal_app(database, api_capture, preparer)
    payload = json.dumps(body(mapped_graph(tmp_path, 64), "audit")).encode()

    async def revoked() -> AsyncIterator[bytes]:
        async with database.transaction() as writer:
            await revoke_token(writer, owner.principal.token_id)
        yield payload

    async with client_for(app) as client:
        refused = await client.post(
            BASE + "/preflight", headers=headers, content=revoked()
        )

    assert refused.status_code == 403
    assert error_of(refused).error.code == "API005"
    assert error_of(refused).error.details.model_dump() == {}
    assert await rows(database) == (0, 0)
    assert not preparer.busy


@pytest.mark.asyncio
async def test_cli_and_authoring_mcp_preserve_inventory_guidance(
    tmp_path: Path,
    database: Database,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    token = await deployment_token(database, "default")
    app = personal_app(database, api_capture, preparer)
    graph = tmp_path / "audit.json"
    graph.write_text(json.dumps(mapped_graph(tmp_path, 64), sort_keys=True))
    commands = ("preflight", "deploy")
    async with running_app(app) as origin:
        env = {"KORA_URL": origin, "KORA_TOKEN": token}
        session = await start({"KORA_URL": origin, "KORA_MCP_TOKEN": token})

        try:
            machine = [await kora([cmd, str(graph), "--json"], env) for cmd in commands]
            human = await kora(["preflight", str(graph)], env)
            results = [
                await tool(session, f"kora_{cmd}", {"path": str(graph)}, error="API003")
                for cmd in commands
            ]
        finally:
            status, stderr = await session.close()

    assert status == 0
    assert human.code == 1
    assert not human.stdout
    assert b"max_items" in human.stderr
    for output, result in zip(machine, results, strict=True):
        assert output.code == 1
        assert not output.stderr
        assert_inventory_refusal(ApiErrorEnvelope.model_validate_json(output.stdout))
        assert_inventory_refusal(ApiErrorEnvelope.model_validate(result))
    for private in (MARKER, token):
        assert private.encode() not in stderr + human.stderr
        assert private not in repr(session.lines)
    assert await rows(database) == (0, 0)


class ExhaustedInstallation(ObservedInstallation):
    def __getitem__(self, key: tuple[Role, str]) -> BehaviorBinding:
        super().__getitem__(key)
        raise GraphValueRejected(GraphValueFailure.BUDGET)


@pytest.mark.asyncio
async def test_installed_behavior_budget_failure_is_still_internal(
    database: Database, api_capture: Capture
) -> None:
    headers = await authorized(database)
    installed = publication_binding()
    exhausted = ExhaustedInstallation(dict(installed.behaviors))
    binding = OutputPublicationBinding(installed.policy(), exhausted)
    with isolated_owner() as owner:
        async with DeploymentPreparer(
            AuthorityClock(),
            owner,
            binding=binding,
            parameter_binding=parameter_binding(),
        ) as worker:
            app = application(
                database, api_capture, deployment_services(database, worker, HARNESS)
            )

            async with client_for(app) as client:
                responses = [
                    await client.post(path, headers=headers, json=body())
                    for path in SKELETON_PATHS
                ]

    assert len(exhausted.lookups) == 2
    for response in responses:
        assert response.status_code == 500
        error = error_of(response).error
        assert error.code == "API010"
        assert error.details.model_dump() == {}
    assert await rows(database) == (0, 0)
    assert not worker.busy
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_output_schema_evaluation_capacity_stays_separate_from_inventory_size(
    database: Database, api_capture: Capture, preparer: DeploymentPreparer
) -> None:
    headers = await authorized(database)
    app = application(
        database, api_capture, deployment_services(database, preparer, HARNESS)
    )
    ir = skeleton_ir()
    child(ir, "graph", "nodes", "agent", "config")["output_schema"] = {
        "type": "object",
        "description": "x" * 65_537,
    }

    outcome = await preparer.prepare(ir, SELECTORS, SELECTION, DEFAULT_POLICY)
    async with client_for(app) as client:
        responses = [
            await client.post(path, headers=headers, json=body(ir))
            for path in SKELETON_PATHS
        ]

    assert outcome is DeploymentRefusal.INCOMPLETE
    for response in responses:
        assert response.status_code == 500
        assert error_of(response).error.code == "API010"
    assert await rows(database) == (0, 0)
    assert not preparer.busy
