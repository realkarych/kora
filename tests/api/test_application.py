import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import timedelta

import pytest
from fastapi import FastAPI
from sqlalchemy import update

from kora.api.application import create_application
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.tables import api_token
from kora.db.tokens import REVOKED
from kora.ir.json import parse_json_object
from kora.models.errors import ApiErrorEnvelope
from kora.plugins.authentication.static_token import StaticTokenAuthenticator
from kora.protocols.authentication import AuthenticationContext, Principal, RequestInfo
from tests.api.deployment_cases import HARNESS, preparer
from tests.api.openapi import openapi_document
from tests.api.support import (
    POISON,
    HttpCall,
    RequestIds,
    api_capture,
    application,
    client_for,
    deployment_services,
    lifespan,
)
from tests.cli.process import kora
from tests.client.support import closed_origin
from tests.db.closing import ConnectionLedger
from tests.db.seed import START
from tests.mcp.session import start
from tests.plugins.authentication.support import AuthorityClock, seed_case

__all__ = ["api_capture", "preparer"]


@pytest.mark.asyncio
async def test_lifespan_runs_normal_shutdown_after_body_error() -> None:
    phases: list[str] = []

    @asynccontextmanager
    async def owned_lifespan(_: FastAPI) -> AsyncGenerator[None]:
        phases.append("startup")
        yield
        phases.append("shutdown")

    app = FastAPI(lifespan=owned_lifespan)
    failure = RuntimeError("body failed")

    with pytest.raises(RuntimeError, match="^body failed$") as caught:
        async with lifespan(app):
            raise failure

    assert phases == ["startup", "shutdown"]
    assert caught.value is failure


@pytest.mark.asyncio
async def test_health_probes_expose_only_fixed_status(
    database: Database, api_capture: Capture
) -> None:
    ledger = ConnectionLedger(database)
    app = application(database, api_capture)
    await database.close()
    headers = [
        [],
        [("Authorization", "Bearer " + POISON)],
        [("Authorization", "Basic " + POISON)],
        [("Cookie", POISON)],
        [("Authorization", POISON), ("Authorization", POISON)],
    ]

    async with lifespan(app), client_for(app) as client:
        responses = [await client.get("/healthz", headers=values) for values in headers]
    records = api_capture.finish()

    assert all(
        response.status_code == 200 and response.json() == {"status": "ok"}
        for response in responses
    )
    assert ledger.checkouts == ledger.outstanding == 0
    assert not any(
        record["event"] == "authentication.static_token.outcome" for record in records
    )
    assert len({response.headers["x-request-id"] for response in responses}) == len(
        responses
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "category",
    ["missing", "malformed", "unknown", "expired", "revoked", "cookie", "duplicate"],
)
async def test_unauthenticated_requests_return_api009(
    database: Database, api_capture: Capture, category: str
) -> None:
    case = await seed_case(
        database,
        category,
        expires_at=START - timedelta(seconds=1)
        if category == "expired"
        else REVOKED
        if category == "revoked"
        else None,
    )
    credential = case.request.authorization
    assert credential is not None
    values: dict[str, list[tuple[str, str]]] = {
        "missing": [],
        "malformed": [("Authorization", "Basic " + POISON)],
        "unknown": [("Authorization", "Bearer " + POISON)],
        "expired": [("Authorization", credential)],
        "revoked": [("Authorization", credential)],
        "cookie": [("Cookie", "authorization=" + credential)],
        "duplicate": [("Authorization", credential), ("Authorization", credential)],
    }
    app = application(database, api_capture)

    async with client_for(app) as client:
        response = await client.get("/api/v1/openapi.json", headers=values[category])
    body = ApiErrorEnvelope.model_validate_json(response.content)

    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert "allow" not in response.headers
    assert body.error.code.value == "API009"
    assert body.error.request_id == response.headers["x-request-id"]
    assert POISON not in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("name", [b"authorization", b"Authorization", b"AUTHORIZATION"])
@pytest.mark.parametrize("duplicate", [False, True])
@pytest.mark.parametrize("method", ["GET", "POST"])
async def test_authorization_header_names_are_case_insensitive(
    database: Database,
    api_capture: Capture,
    name: bytes,
    duplicate: bool,
    method: str,
) -> None:
    case = await seed_case(database, "header-case")
    headers = [(name, str(case.request.authorization).encode())]
    if duplicate:
        headers.append((b"Authorization", POISON.encode()))
    call = HttpCall("/api/v1/openapi.json", method, headers)
    app = application(database, api_capture)

    await call.run(app)
    response_headers = dict(call.messages[0]["headers"])

    assert call.status == (401 if duplicate else 200 if method == "GET" else 405)
    if duplicate:
        body = ApiErrorEnvelope.model_validate_json(call.body)
        assert body.error.code.value == "API009"
        assert response_headers[b"www-authenticate"] == b"Bearer"
        assert b"allow" not in response_headers
    assert POISON.encode() not in call.body
    assert call.receives == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["user", "service"])
async def test_schema_requires_personal_principal_and_accepts_empty_grants(
    database: Database, api_capture: Capture, kind: str
) -> None:
    case = await seed_case(database, kind, kind)
    async with database.transaction() as connection:
        await connection.execute(
            update(api_token)
            .where(api_token.c.id == case.principal.token_id)
            .values(namespaces=[])
        )
    authorization = case.request.authorization
    assert authorization is not None
    app = application(database, api_capture)

    async with client_for(app) as client:
        response = await client.get(
            "/api/v1/openapi.json", headers={"Authorization": authorization}
        )

    assert response.status_code == (200 if kind == "user" else 403)
    if kind == "user":
        schema = parse_json_object(response.json())
        assert schema["openapi"] == "3.1.0"
        assert isinstance(schema["paths"], dict)
        assert set(schema["paths"]) == {"/healthz"}
    else:
        assert (
            ApiErrorEnvelope.model_validate_json(response.content).error.code.value
            == "API005"
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "expected"),
    [
        ("POST", 405),
        ("PUT", 405),
        ("PATCH", 405),
        ("DELETE", 405),
        ("HEAD", 405),
        ("OPTIONS", 405),
        ("TRACE", 405),
        ("CONNECT", 405),
    ],
)
async def test_method_refusal_uses_trusted_allow(
    database: Database, api_capture: Capture, method: str, expected: int
) -> None:
    app = application(database, api_capture)
    call = HttpCall(method=method, headers=[(b"allow", POISON.encode())])

    await call.run(app)
    headers = dict(call.messages[0]["headers"])

    assert call.status == expected
    assert headers.get(b"allow") == (b"GET" if expected == 405 else None)
    assert call.receives == 0
    assert POISON.encode() not in call.body


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["FROB", "get", "QUERY"])
@pytest.mark.parametrize("path", ["/healthz", "/missing"])
async def test_unimplemented_methods_use_the_selected_origin_policy(
    database: Database, api_capture: Capture, method: str, path: str
) -> None:
    app = application(database, api_capture)
    call = HttpCall(path, method)

    await call.run(app)
    body = ApiErrorEnvelope.model_validate_json(call.body)

    assert call.status == 501
    assert body.error.code.value == "API013"
    assert b"allow" not in dict(call.messages[0]["headers"])


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["POST", "HEAD", "FROB", "get"])
@pytest.mark.parametrize("kind", ["missing", "user", "service"])
async def test_protected_schema_wrong_method_authenticates_first(
    database: Database, api_capture: Capture, method: str, kind: str
) -> None:
    case = None if kind == "missing" else await seed_case(database, kind, kind)
    headers = (
        []
        if case is None
        else [(b"authorization", str(case.request.authorization).encode())]
    )
    call = HttpCall("/api/v1/openapi.json", method, headers)
    app = application(database, api_capture)

    await call.run(app)

    expected = (
        401
        if kind == "missing"
        else 403
        if kind == "service"
        else 405
        if method in {"POST", "HEAD"}
        else 501
    )
    assert call.status == expected
    if kind != "user":
        assert b"allow" not in dict(call.messages[0]["headers"])


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["GET", "POST", "HEAD", "FROB", "get"])
@pytest.mark.parametrize(
    "path",
    [
        "/missing",
        "/docs",
        "/redoc",
        "/openapi.json",
        "/healthz/",
        "/api/v1/openapi.json/",
        "/",
    ],
)
async def test_unknown_path_is_content_free_without_scoped_lookup(
    database: Database, api_capture: Capture, method: str, path: str
) -> None:
    ledger = ConnectionLedger(database)
    app = application(database, api_capture)
    await database.close()
    call = HttpCall(
        path,
        method,
        [(b"authorization", b"Bearer " + POISON.encode())],
        query=POISON.encode(),
    )

    await call.run(app)
    headers = dict(call.messages[0]["headers"])

    assert call.status == (501 if method in {"FROB", "get"} else 404)
    assert b"allow" not in headers
    assert b"www-authenticate" not in headers
    assert POISON.encode() not in call.body
    assert call.receives == ledger.checkouts == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["unavailable", "failed"])
@pytest.mark.parametrize("method", ["GET", "POST", "HEAD", "FROB"])
async def test_authentication_dependency_failures_preserve_safe_errors(
    database: Database, api_capture: Capture, failure: str, method: str
) -> None:
    case = await seed_case(database, failure)
    if failure == "failed":
        async with database.transaction() as connection:
            await connection.execute(
                update(api_token)
                .where(api_token.c.id == case.principal.token_id)
                .values(kind=POISON)
            )
    app = application(database, api_capture)
    if failure == "unavailable":
        await database.close()
    call = HttpCall(
        "/api/v1/openapi.json",
        method,
        [(b"authorization", str(case.request.authorization).encode())],
    )

    await call.run(app)
    records = api_capture.finish()

    assert call.status == (503 if failure == "unavailable" else 500)
    assert b"allow" not in dict(call.messages[0]["headers"])
    assert POISON not in json.dumps(records)
    assert POISON.encode() not in call.body
    if method != "HEAD":
        body = ApiErrorEnvelope.model_validate_json(call.body)
        assert body.error.code.value == (
            "API011" if failure == "unavailable" else "API010"
        )
        assert body.error.retryable is (failure == "unavailable")


@pytest.mark.asyncio
async def test_unexpected_authentication_error_returns_a_safe_response(
    database: Database, api_capture: Capture
) -> None:
    class UnavailableAuthenticator(StaticTokenAuthenticator):
        async def authenticate(
            self, request: RequestInfo, ctx: AuthenticationContext
        ) -> Principal:
            raise RuntimeError(POISON)

    app = create_application(
        UnavailableAuthenticator({}, database),
        api_capture.diagnostics,
        AuthorityClock(),
        RequestIds(),
    )

    async with client_for(app) as client:
        response = await client.get("/api/v1/openapi.json")

    assert response.status_code == 500
    assert (
        ApiErrorEnvelope.model_validate_json(response.content).error.code.value
        == "API010"
    )
    assert POISON not in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["401", "403", "404", "405", "500", "503"])
async def test_head_refusals_have_no_body_or_json_framing(
    database: Database, api_capture: Capture, scenario: str
) -> None:
    case = await seed_case(
        database, scenario, "service" if scenario == "403" else "user"
    )
    if scenario == "500":
        async with database.transaction() as connection:
            await connection.execute(
                update(api_token)
                .where(api_token.c.id == case.principal.token_id)
                .values(kind=POISON)
            )
    app = application(database, api_capture)
    if scenario == "503":
        await database.close()
    path = (
        "/missing"
        if scenario == "404"
        else "/healthz"
        if scenario == "405"
        else "/api/v1/openapi.json"
    )
    headers = (
        []
        if scenario == "401"
        else [(b"authorization", str(case.request.authorization).encode())]
    )
    call = HttpCall(path, "HEAD", headers)

    await call.run(app)
    values = dict(call.messages[0]["headers"])

    assert call.status == int(scenario)
    assert call.body == b""
    assert b"content-length" not in values
    assert b"transfer-encoding" not in values
    assert values[b"x-request-id"] == b"req_api_1"


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/healthz", "/mounted/healthz"])
async def test_catalog_and_dispatch_preserve_root_path(
    database: Database, api_capture: Capture, path: str
) -> None:
    call = HttpCall(path, root_path="/mounted")
    app = application(database, api_capture)

    await call.run(app)

    assert call.status == 200
    assert json.loads(call.body) == {"status": "ok"}


DEPLOYMENT_METHODS = {
    "/api/v1/namespaces/{ns}/graphs/{graph}/preflight": "POST",
    "/api/v1/namespaces/{ns}/graphs/{graph}/versions": "POST",
    "/api/v1/namespaces/{ns}/graphs/{graph}/runs": "POST",
    "/api/v1/namespaces/{ns}/graphs/{graph}/default-version": "PUT",
    "/api/v1/namespaces/{ns}/graphs/{graph}/triggers": "GET",
    "/api/v1/namespaces/{ns}/graphs/{graph}/triggers/cron": "PUT",
    "/api/v1/namespaces/{ns}/graphs/{graph}/triggers/cron/pause": "POST",
    "/api/v1/namespaces/{ns}/graphs/{graph}/triggers/cron/resume": "POST",
    "/api/v1/namespaces/{ns}/launchable-graphs": "GET",
    "/api/v1/namespaces/{ns}/launchable-graphs/{graph}": "GET",
    "/api/v1/namespaces/{ns}/launchable-graphs/{graph}/topology": "GET",
    "/api/v1/namespaces/{ns}/graphs/{graph}/rotation": "GET",
    "/api/v1/namespaces/{ns}/graphs/{graph}/state": "GET",
}


@pytest.mark.asyncio
async def test_route_authorization_table_covers_every_operation(
    api_capture: Capture, database: Database, preparer: DeploymentPreparer
) -> None:
    probes = application(database, api_capture)
    app = application(
        database, api_capture, deployment_services(database, preparer, HARNESS)
    )

    for template, method in DEPLOYMENT_METHODS.items():
        path = template.format(ns="test", graph="graph")
        protected = HttpCall(path, method)
        absent = HttpCall(path, method)

        await protected.run(app)
        await absent.run(probes)

        assert protected.status == 401, template
        assert absent.status == 404, template


@pytest.mark.asyncio
async def test_parity_client_side_operations(
    api_capture: Capture, database: Database, preparer: DeploymentPreparer
) -> None:
    app = application(
        database, api_capture, deployment_services(database, preparer, HARNESS)
    )
    schema = await openapi_document(database, app)
    session = await start({"KORA_URL": closed_origin(), "KORA_MCP_TOKEN": "token"})

    compiled = await kora(["compile", "--help"], {})
    listed = await session.request("tools/list", {})
    exit_status, _ = await session.close()

    assert compiled.code == exit_status == 0
    assert b"--format" in compiled.stdout
    result = parse_json_object(listed["result"])
    tools = result["tools"]
    assert isinstance(tools, list)
    assert [parse_json_object(tool)["name"] for tool in tools] == [
        "kora_deploy",
        "kora_compile",
        "kora_set_default",
        "kora_stage_candidate",
        "kora_preflight",
    ]
    paths = parse_json_object(schema["paths"])
    assert {
        path: set(parse_json_object(operations)) for path, operations in paths.items()
    } == {
        "/healthz": {"get"},
        **{path: {method.lower()} for path, method in DEPLOYMENT_METHODS.items()},
    }
    assert "servers" not in schema
