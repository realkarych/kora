import json
from collections.abc import AsyncIterator
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import pytest
from httpx import Response

from kora.api.graph_deployment_limits import MAX_REQUEST_BYTES
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.api.routes import RouteName
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.tokens import revoke_token
from kora.graph import CompiledGraph, compile_graph
from kora.ir.json import JsonObject
from kora.models.errors import ApiErrorCode
from kora.models.graphs import DeployResponse
from kora.models.preflight import AccountStatus, ExecutorEvidence, PreflightResponse
from tests.api.deployment_cases import (
    ALLOW_AGENT_SECRETS,
    HARNESS,
    NAMESPACE,
    preparer,
    save_secret_policy,
    with_agent_secret,
)
from tests.api.openapi import openapi_document
from tests.api.support import (
    HttpCall,
    api_capture,
    application,
    client_for,
    deployment_services,
)
from tests.api.test_deploy_route import PATH as DEPLOY_PATH
from tests.api.test_deploy_route import body, error_of, rows
from tests.engine.graph_output_cases import child
from tests.engine.start_cases import start_rows
from tests.plugins.authentication.support import seed_case

__all__ = ["api_capture", "preparer"]
GRAPH = "ci_decision"
BASE = f"/api/v1/namespaces/default/graphs/{GRAPH}"
PATH = BASE + "/preflight"
PUBLISH = BASE + "/versions"


def submission() -> JsonObject:
    compiled = compile_graph(Path("examples/ci-decision/graph.py").resolve())
    assert isinstance(compiled, CompiledGraph)
    return body(compiled.document, GRAPH)


def report(response: Response) -> PreflightResponse:
    assert response.status_code == 200
    assert "no-store" in response.headers["cache-control"]
    return PreflightResponse.model_validate_json(response.content)


@pytest.mark.asyncio
async def test_preflight_schema_uses_deploy_body_and_requires_the_digest(
    database: Database, preparer: DeploymentPreparer, api_capture: Capture
) -> None:
    services = deployment_services(database, preparer, "codex")
    app = application(database, api_capture, services)

    schema = await openapi_document(database, app)

    operation = child(schema, "paths", RouteName.GRAPH_PREFLIGHT.value, "post")
    deploy = child(schema, "paths", RouteName.GRAPH_VERSIONS.value, "post")
    assert operation["operationId"] == "preflight_graph"
    assert operation["requestBody"] == deploy["requestBody"]
    assert set(child(operation, "responses")) == {
        "200",
        "401",
        "403",
        "409",
        "422",
        "500",
        "503",
    }
    result = child(
        operation, "responses", "200", "content", "application/json", "schema"
    )
    assert result == {"$ref": "#/components/schemas/PreflightResponse"}
    record = child(schema, "components", "schemas", "PreflightResponse")
    assert record["required"] == list(PreflightResponse.model_fields)
    assert child(record, "properties", "ir_digest")["type"] == "string"


@pytest.mark.asyncio
async def test_unpublished_ir_has_the_deploy_digest_even_when_incompatible(
    database: Database, preparer: DeploymentPreparer, api_capture: Capture
) -> None:
    owner = await seed_case(database, "default")
    headers = {"Authorization": str(owner.request.authorization)}
    services = deployment_services(database, preparer, "codex")
    personal = replace(services.selection, personal=True)
    app = application(database, api_capture, replace(services, selection=personal))
    other = application(
        database,
        api_capture,
        replace(services, selection=replace(personal, harness="pi")),
    )
    payload = submission()
    child(payload, "ir", "graph", "nodes", "triage", "config")["prompt"] = (
        "Inspect e2e-checkout / test_order_ready_banner. "
        "AssertionError: expected ready, got pending. "
        "Wait for the order update with a timeout instead of sleep(2)."
    )
    digest = sha256(
        json.dumps(payload["ir"], sort_keys=True, separators=(",", ":")).encode("ascii")
    ).hexdigest()
    before = await start_rows(database)

    async with client_for(other) as incompatible, client_for(app) as client:
        unsupported = report(
            await incompatible.post(PATH, json=payload, headers=headers)
        )
        refused = await incompatible.post(PUBLISH, json=payload, headers=headers)
        supported = report(await client.post(PATH, json=payload, headers=headers))
        unpublished = await rows(database)
        after = await start_rows(database)
        saved = await client.post(PUBLISH, json=payload, headers=headers)

    assert not unsupported.installation.valid
    assert {error.code for error in unsupported.installation.errors} == {"IR018"}
    assert "KORA_PERSONAL_CODEX" in unsupported.installation.errors[0].message
    assert refused.status_code == 422
    findings = unsupported.installation.model_dump(exclude={"valid"})
    assert error_of(refused).error.details.model_dump() == findings
    assert supported.installation.valid
    assert supported.operator
    assert unsupported.operator
    assert supported.account is unsupported.account is AccountStatus.NOT_REQUIRED
    assert (
        supported.executor
        is unsupported.executor
        is ExecutorEvidence.PERSONAL_UNVERIFIED
    )
    assert supported.ir_digest == unsupported.ir_digest == digest
    assert unpublished == (0, 0)
    assert after == before
    assert saved.status_code == 201
    assert DeployResponse.model_validate_json(saved.content).ir_digest == digest
    assert not preparer.busy
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_preflight_refuses_ambiguous_selectors_and_invalid_documents(
    database: Database, preparer: DeploymentPreparer, api_capture: Capture
) -> None:
    owner = await seed_case(database, "default")
    headers = {"Authorization": str(owner.request.authorization)}
    app = application(
        database, api_capture, deployment_services(database, preparer, "pi")
    )
    valid = submission()
    foreign = submission()
    child(foreign, "ir", "graph")["namespace"] = "other"
    renamed = submission()
    child(renamed, "ir", "graph")["id"] = "other"
    broken = submission()
    child(broken, "ir", "graph", "nodes", "triage")["depends_on"] = ["missing"]
    mismatches: tuple[tuple[str, JsonObject], ...] = (
        (PATH + "?graph_version=latest", valid),
        (PATH.replace(GRAPH, "other"), valid),
        (PATH, valid | {"graph": "other"}),
        (PATH, valid | {"graph_version": "latest"}),
        (PATH, {**valid, "resources": [{}]}),
        (PATH, {**valid, "ir": {}}),
        (PATH, foreign),
        (PATH, renamed),
        (PATH, broken),
    )
    encoded = json.dumps(valid).encode()
    duplicate = b'{"graph":"ci_decision",' + encoded[1:]
    oversized = encoded.ljust(MAX_REQUEST_BYTES + 1)
    malformed = (b"{", duplicate, oversized)

    async with client_for(app) as client:
        at_limit = await client.post(PATH, content=oversized[:-1], headers=headers)
        responses = [
            await client.post(path, json=payload, headers=headers)
            for path, payload in mismatches
        ]
        responses.extend(
            [await client.post(PATH, content=raw, headers=headers) for raw in malformed]
        )

    assert not report(at_limit).installation.valid
    assert {response.status_code for response in responses} == {422}
    assert {error_of(response).error.code for response in responses} == {
        ApiErrorCode.VALIDATION
    }
    assert await rows(database) == (0, 0)


@pytest.mark.asyncio
async def test_policy_changes_compatibility_without_exposing_secret_references(
    database: Database, preparer: DeploymentPreparer, api_capture: Capture
) -> None:
    owner = await seed_case(database, NAMESPACE)
    namespace_id = owner.principal.namespaces[0].namespace_id
    headers = {"Authorization": str(owner.request.authorization)}
    services = deployment_services(database, preparer, HARNESS)
    path = DEPLOY_PATH.removesuffix("/versions") + "/preflight"
    payload = body(with_agent_secret())

    async with client_for(application(database, api_capture, services)) as client:
        blocked = report(await client.post(path, json=payload, headers=headers))
        await save_secret_policy(database, namespace_id, ALLOW_AGENT_SECRETS)
        accepted = report(await client.post(path, json=payload, headers=headers))

    assert not blocked.installation.valid
    assert [error.code for error in blocked.installation.errors] == ["IR015"]
    assert accepted.installation.valid
    assert blocked.ir_digest == accepted.ir_digest
    assert "API_TOKEN" not in blocked.model_dump_json() + accepted.model_dump_json()
    assert "API_TOKEN" not in repr(api_capture.finish())
    assert await rows(database) == (0, 0)


@pytest.mark.asyncio
async def test_bearer_and_namespace_access_precede_body_and_busy_check(
    database: Database, preparer: DeploymentPreparer, api_capture: Capture
) -> None:
    owner = await seed_case(database, "default")
    worker = await seed_case(database, "worker", "service")
    app = application(
        database, api_capture, deployment_services(database, preparer, "codex")
    )
    user = [(b"authorization", str(owner.request.authorization).encode())]
    service = [(b"authorization", str(worker.request.authorization).encode())]
    calls = [
        HttpCall(PATH, "POST"),
        HttpCall(PATH, "POST", service),
        HttpCall(PATH.replace("default", "missing"), "POST", user),
        HttpCall(PATH, "POST", user + [(b"origin", b"https://api.test")]),
        HttpCall(PATH, "POST", user + [(b"cookie", b"session=browser")]),
        HttpCall(PATH, "GET", user),
        HttpCall(PATH, "POST", user),
    ]

    async with preparer.hold():
        for call in calls:
            await call.run(app)

    assert [call.status for call in calls] == [401, 403, 403, 403, 403, 405, 503]
    assert all(call.receives == 0 for call in calls)
    assert await rows(database) == (0, 0)


@pytest.mark.asyncio
async def test_personal_token_revoked_during_upload_cannot_read_diagnostics(
    database: Database, preparer: DeploymentPreparer, api_capture: Capture
) -> None:
    owner = await seed_case(database, "default")
    headers = {"Authorization": str(owner.request.authorization)}
    app = application(
        database, api_capture, deployment_services(database, preparer, "pi")
    )

    async def revoked() -> AsyncIterator[bytes]:
        async with database.transaction() as writer:
            await revoke_token(writer, owner.principal.token_id)
        yield json.dumps(submission()).encode()

    async with client_for(app) as client:
        during = await client.post(PATH, headers=headers, content=revoked())
        later = await client.post(PATH, headers=headers, json=submission())

    assert (during.status_code, later.status_code) == (403, 401)
    assert error_of(during).error.code is ApiErrorCode.FORBIDDEN
    assert await rows(database) == (0, 0)
    assert not preparer.busy
    assert database.units_in_flight() == 0
