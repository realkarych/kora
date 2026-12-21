import httpx
import pytest
from sqlalchemy import update

from kora.api.application import create_application
from kora.api.console_assets import ConsoleAssets
from kora.api.console_routes import REDEMPTION
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.api.run_event_route import RunEventRoute
from kora.api.run_result_route import RunResultRoute
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.tables import api_token
from kora.db.tokens import revoke_token
from kora.models.console import LOGIN_LINK_PATH
from kora.models.run_result import RunResult
from kora.models.runs import AcceptedRun
from kora.standalone.console import InstalledConsole
from tests.api.deployment_cases import HARNESS, NAMESPACE, preparer, skeleton_ir
from tests.api.run_read_support import authorization, token
from tests.api.support import (
    RequestIds,
    api_capture,
    client_for,
    deployment_services,
    lifespan,
)
from tests.api.test_console_sessions import ORIGIN, SAME_ORIGIN
from tests.api.test_deploy_route import body
from tests.api.test_run_events import ObservedCurrentAuthenticator
from tests.api.test_run_result import CANARY, saved_result
from tests.api.test_trigger_route import RUNS, VERSIONS, keyed
from tests.db.closing import ConnectionLedger
from tests.db.seed import Seeder
from tests.engine.graph_output_cases import child
from tests.engine.start_cases import start_rows
from tests.plugins.authentication.support import AuthorityClock, seed_case
from tests.plugins.authentication.team import LocalTeamAuthenticator, membership

__all__ = ["api_capture", "preparer"]


@pytest.mark.asyncio
async def test_start_does_not_grant_content_or_preserve_access_to_receipts(
    database: Database, preparer: DeploymentPreparer, api_capture: Capture
) -> None:
    ledger = ConnectionLedger(database)
    async with database.transaction() as writer:
        namespace = await Seeder(writer).namespace(NAMESPACE)
    initiator = await token(database, namespace)
    clock = AuthorityClock()
    authentication = ObservedCurrentAuthenticator(database)

    async def unexpected_read(namespace_id: str, run_id: str) -> None:
        pytest.fail("Starting a run must not grant access to its content.")

    app = create_application(
        authentication,
        api_capture.diagnostics,
        clock,
        RequestIds(),
        deployment_services(database, preparer, HARNESS),
        run_events=RunEventRoute(database, clock),
        run_result=RunResultRoute(database, unexpected_read),
    )
    headers = authorization()
    request = keyed(headers, "receipt")
    async with client_for(app) as client:
        published = await client.post(VERSIONS, json=body(), headers=headers)
        started = await client.post(RUNS, json={"params": {}}, headers=request)
        run = AcceptedRun.model_validate(started.json())
        path = f"/api/v1/namespaces/{NAMESPACE}/runs/{run.run_id}"
        before = await start_rows(database)

        events = await client.get(f"{path}/events", headers=headers)
        content = await client.get(f"{path}/result", headers=headers)
        replay = await client.post(RUNS, json={"params": {}}, headers=request)
        async with database.transaction() as writer:
            await writer.execute(
                update(api_token)
                .where(api_token.c.id == initiator)
                .values(namespaces=[])
            )
        denied = await client.post(RUNS, json={"params": {}}, headers=request)
        reuse = await client.post(VERSIONS, json=body(), headers=headers)
        async with database.transaction() as writer:
            await revoke_token(writer, initiator)
        revoked = await client.post(RUNS, json={"params": {}}, headers=request)

    assert (published.status_code, started.status_code) == (201, 201)
    assert events.status_code == 200
    assert events.json()["items"][0]["actor"] == {
        "kind": "user",
        "owner": "saved-actor",
        "token_id": initiator,
    }
    assert content.status_code == 409
    assert content.json()["error"]["details"]["reason"] == "run_in_progress"
    assert replay.status_code == 200
    assert replay.json() == started.json()
    assert denied.status_code == reuse.status_code == 403
    assert revoked.status_code == 401
    assert all(run.run_id not in response.text for response in (denied, revoked))
    assert authentication.current == [True] * 8
    assert await start_rows(database) == before
    assert ledger.outstanding == database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_team_publication_start_and_history_use_independent_roles(
    database: Database, preparer: DeploymentPreparer, api_capture: Capture
) -> None:
    ledger = ConnectionLedger(database)
    editor = await seed_case(database, NAMESPACE)
    operator = await seed_case(database, "another")
    namespace = editor.principal.namespaces[0].namespace_id
    other = operator.principal.namespaces[0].namespace_id
    authentication = LocalTeamAuthenticator(database)
    authentication.memberships[editor.principal.owner] = (
        membership(namespace, editor=True, viewer=True),
    )
    authentication.memberships[operator.principal.owner] = (
        membership(namespace, operator=True),
        membership(other, viewer=True, editor=True),
    )
    clock = AuthorityClock()
    app = create_application(
        authentication,
        api_capture.diagnostics,
        clock,
        RequestIds(),
        deployment_services(database, preparer, HARNESS),
        run_events=RunEventRoute(database, clock),
    )
    publishing = {"Authorization": str(editor.request.authorization)}
    starting = {"Authorization": str(operator.request.authorization)}
    request = keyed(starting, "team")
    graph = skeleton_ir()
    child(graph, "graph")["params"] = {
        "type": "object",
        "properties": {"private_field": {"type": "string"}},
    }
    async with client_for(app) as client:
        published = await client.post(VERSIONS, json=body(graph), headers=publishing)
        started = await client.post(RUNS, json={"params": {}}, headers=request)
        run = AcceptedRun.model_validate(started.json())
        path = f"/api/v1/namespaces/{NAMESPACE}/runs/{run.run_id}/events"
        before = await start_rows(database)

        invalid = await client.post(
            RUNS, json={"params": {"private_field": 4}}, headers=starting
        )
        history = await client.get(path, headers=publishing)
        no_history = await client.get(path, headers=starting)
        no_publish = await client.post(VERSIONS, json=body(), headers=starting)
        no_start = await client.post(RUNS, json={"params": {}}, headers=publishing)
        replay = await client.post(RUNS, json={"params": {}}, headers=request)
        authentication.memberships[operator.principal.owner] = (
            membership(namespace, admin=True, approve=True, transcripts=True),
            membership(other, operator=True),
        )
        no_replay = await client.post(RUNS, json={"params": {}}, headers=request)
        no_conflict = await client.post(
            RUNS, json={"params": {"x": 1}}, headers=request
        )

    assert (published.status_code, started.status_code, history.status_code) == (
        201,
        201,
        200,
    )
    assert invalid.status_code == 422
    assert invalid.json()["error"]["code"] == "API003"
    assert invalid.json()["error"]["details"] == {}
    assert "private_field" not in invalid.text
    assert history.json()["items"][0]["actor"] == {
        "kind": "user",
        "owner": operator.principal.owner,
        "token_id": operator.principal.token_id,
    }
    assert replay.status_code == 200
    assert replay.json() == started.json()
    for response in (no_history, no_publish, no_start, no_replay, no_conflict):
        assert response.status_code == 403
        assert response.json()["error"]["code"] == "API005"
        assert run.run_id not in response.text
    assert await start_rows(database) == before
    assert ledger.outstanding == database.units_in_flight() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("browser", [False, True])
async def test_team_result_requires_viewer_and_transcripts_in_the_same_namespace(
    database: Database, api_capture: Capture, browser: bool
) -> None:
    scope, saved = await saved_result(database)
    case = await seed_case(database, "elsewhere")
    other = case.principal.namespaces[0].namespace_id
    authentication = LocalTeamAuthenticator(database)
    path = f"/api/v1/namespaces/default/runs/{saved.run_id}/result"
    headers = {"Authorization": str(case.request.authorization)}
    calls: list[tuple[str, str]] = []

    async def read(namespace_id: str, run_id: str) -> RunResult:
        calls.append((namespace_id, run_id))
        return saved

    clock = AuthorityClock()
    console = InstalledConsole(ORIGIN, ConsoleAssets(b"document", {}))
    app = create_application(
        authentication,
        api_capture.diagnostics,
        clock,
        RequestIds(),
        run_events=RunEventRoute(database, clock),
        run_result=RunResultRoute(database, read),
        console=console.routes(database, clock, authentication),
    )
    responses: list[httpx.Response] = []
    async with (
        lifespan(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=ORIGIN, trust_env=False
        ) as client,
    ):
        if browser:
            link = await client.post(
                LOGIN_LINK_PATH,
                json={"namespace": "default", "run_id": saved.run_id},
                headers=headers,
            )
            login = await client.get(link.json()["url"], headers=REDEMPTION)
            assert login.status_code == 303
            path = "/console" + path
            headers = SAME_ORIGIN

        for grant in (
            membership(scope.namespace_id, viewer=True),
            membership(scope.namespace_id, viewer=True, transcripts=True),
            membership(scope.namespace_id, operator=True, transcripts=True),
        ):
            authentication.memberships[case.principal.owner] = (
                grant,
                membership(other, viewer=True, transcripts=True),
            )
            responses.append(await client.get(path, headers=headers))

    assert [response.status_code for response in responses] == [403, 200, 404]
    assert RunResult.model_validate_json(responses[1].content) == saved
    assert CANARY not in responses[0].text + responses[2].text
    assert calls == [(scope.namespace_id, scope.run_id)]
