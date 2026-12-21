import json

import httpx
import pytest
from sqlalchemy import event, update

from kora.api.application import create_application
from kora.api.console_assets import ConsoleAssets
from kora.api.console_routes import REDEMPTION
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.api.run_event_route import RunEventRoute
from kora.api.run_inputs_route import RunInputsRoute
from kora.client import KoraClient
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.tables import api_token, graph_version
from kora.ir.json import JsonObject
from kora.models.console import LOGIN_LINK_PATH
from kora.models.graphs import OpaqueObject
from kora.models.runs import AcceptedRun, TriggerRequest
from kora.plugins.authentication.static_token import StaticTokenAuthenticator
from kora.standalone.console import InstalledConsole
from tests.api.deployment_cases import HARNESS, preparer
from tests.api.run_read_support import VIEWER_CREDENTIAL, authorization, token
from tests.api.support import (
    RequestIds,
    api_capture,
    client_for,
    deployment_services,
    lifespan,
)
from tests.api.test_console_sessions import ORIGIN, SAME_ORIGIN
from tests.api.test_launchable_graphs import PATH as CATALOG
from tests.api.test_launchable_graphs import SCHEMA, publish
from tests.api.test_run_events import DisconnectableEventPage
from tests.cli.process import kora
from tests.client.support import running_app
from tests.db.closing import ConnectionLedger
from tests.db.seed import Seeder
from tests.engine.graph_output_cases import child
from tests.engine.test_run_input_reads import is_side_query, seed
from tests.mcp.session import start
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.authentication.team import LocalTeamAuthenticator, membership

__all__ = ["api_capture", "preparer"]
PATH = "/api/v1/namespaces/default/runs/{run}/inputs"
CANARY = "private-input-canary"


@pytest.mark.asyncio
async def test_inputs_follow_the_pinned_version_and_current_grant_across_clients(
    database: Database, preparer: DeploymentPreparer, api_capture: Capture
) -> None:
    async with database.transaction() as writer:
        ns = await Seeder(writer).namespace()
    owner = await token(database, ns, transcripts=True)
    app = create_application(
        StaticTokenAuthenticator({}, database),
        api_capture.diagnostics,
        AuthorityClock(),
        RequestIds(),
        deployment_services(database, preparer, HARNESS),
        run_inputs=RunInputsRoute(database),
    )
    params = OpaqueObject({"name": CANARY})
    async with KoraClient("http://127.0.0.1", VIEWER_CREDENTIAL, asgi_app=app) as local:
        version = await publish(local)
        receipt = await local.trigger(
            "default", "report", TriggerRequest(params=params)
        )
        assert isinstance(receipt.response, AcceptedRun)
        run = receipt.response.run_id
        await publish(local, revision=2)
    path = PATH.format(run=run)
    async with (
        running_app(app) as origin,
        KoraClient(origin, VIEWER_CREDENTIAL) as reader,
        httpx.AsyncClient(base_url=origin, trust_env=False) as client,
    ):
        env = {"KORA_URL": origin, "KORA_TOKEN": VIEWER_CREDENTIAL}
        command = ["inputs", run, "--namespace", "default", "--json"]
        session = await start(
            {"KORA_URL": origin, "KORA_MCP_TOKEN": VIEWER_CREDENTIAL}, "operating"
        )
        arguments: JsonObject = {"namespace": "default", "run_id": run}

        try:
            remote = await client.get(path, headers=authorization())
            saved = await reader.get_run_inputs("default", run)
            cli = await kora(command, env)
            mcp = await session.request(
                "tools/call", {"name": "kora_inputs", "arguments": arguments}
            )
            async with database.transaction() as writer:
                await writer.execute(
                    update(api_token)
                    .where(api_token.c.id == owner)
                    .values(namespaces=[{"namespace_id": ns, "transcripts": False}])
                )
            denied = await client.get(path, headers=authorization())
            refused = await kora(command, env)
            error = await session.request(
                "tools/call", {"name": "kora_inputs", "arguments": arguments}
            )
        finally:
            code, stderr = await session.close()

    assert code == cli.code == 0
    assert remote.status_code == 200
    assert (
        remote.headers["cache-control"] == denied.headers["cache-control"] == "no-store"
    )
    assert (
        remote.json()
        == saved.document
        == json.loads(cli.stdout)
        == child(mcp, "result", "structuredContent")
        == {
            "graph": "report",
            "graph_version_id": version,
            "graph_version_number": 1,
            "run_id": run,
            "truncated": False,
            "params": params,
        }
    )
    assert denied.status_code == 403
    assert refused.code == 1
    assert child(error, "result")["isError"] is True
    assert (
        denied.json()["error"]["code"]
        == json.loads(refused.stdout)["error"]["code"]
        == child(error, "result", "structuredContent", "error")["code"]
        == "API005"
    )
    assert (
        CANARY.encode()
        not in denied.content + refused.stdout + refused.stderr + cli.stderr + stderr
    )
    assert CANARY not in str(error) + str(api_capture.finish()) + repr(saved)
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_inputs_resolve_run_before_requiring_same_namespace_transcripts(
    database: Database,
    api_capture: Capture,
) -> None:
    binding = await seed(database, params=b'{"value":9007199254740993}')
    ns = binding.namespace_id
    async with database.transaction() as writer:
        other = await Seeder(writer).namespace("other")
    await token(database, ns)
    auth = LocalTeamAuthenticator(database)
    app = create_application(
        auth,
        api_capture.diagnostics,
        AuthorityClock(),
        RequestIds(),
        run_inputs=RunInputsRoute(database),
    )
    path = PATH.format(run="run_" + binding.run_id)
    basic = membership(ns, viewer=True)
    allowed = membership(ns, viewer=True, transcripts=True)
    elsewhere = membership(other, viewer=True, transcripts=True)
    headers = authorization()

    async with client_for(app) as client:
        anonymous = await client.get(path)
        auth.memberships["saved-actor"] = (
            membership(ns, operator=True, transcripts=True),
        )
        hidden = await client.get(path, headers=headers)
        auth.memberships["saved-actor"] = (basic, elsewhere)
        absent = await client.get(PATH.format(run="run_" + "0" * 26), headers=headers)
        foreign = await client.get(path.replace("default", "other"), headers=headers)
        missing = await client.get(path.replace("default", "unknown"), headers=headers)
        denied = await client.get(path, headers=headers)
        auth.memberships["saved-actor"] = (allowed,)
        extra = await client.get(path + "?raw=true", headers=headers)
        body = await client.request("GET", path, headers=headers, content=b"x")
        visible = await client.get(path, headers=headers)

    assert anonymous.status_code == 401
    for response in (hidden, absent, foreign, missing):
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "API001"
    assert denied.status_code == 403
    assert denied.json()["error"]["code"] == "API005"
    assert extra.status_code == body.status_code == 422
    assert visible.status_code == 200
    assert visible.json()["params"] == {"value": 9007199254740993}
    for response in (anonymous, hidden, absent, foreign, missing, denied, extra, body):
        assert "9007199254740993" not in response.text
        assert response.headers["cache-control"] == "no-store"
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payload", "truncated"),
    [
        (b"{}", False),
        (b'{"x":"' + b"a" * (16384 - 8) + b'"}', False),
        (b'{"x":"' + b"a" * (16385 - 8) + b'"}', True),
        (b'{"x":' + b"[" * 31 + b"]" * 31 + b"}", False),
        (b'{"x":' + b"[" * 32 + b"]" * 32 + b"}", True),
    ],
    ids=["empty", "byte-limit", "too-large", "depth-limit", "too-deep"],
)
async def test_input_preview_bounds(
    database: Database,
    api_capture: Capture,
    payload: bytes,
    truncated: bool,
) -> None:
    binding = await seed(database, params=payload)
    await token(database, binding.namespace_id, transcripts=True)
    app = create_application(
        StaticTokenAuthenticator({}, database),
        api_capture.diagnostics,
        AuthorityClock(),
        RequestIds(),
        run_inputs=RunInputsRoute(database),
    )

    async with KoraClient(
        "http://127.0.0.1", VIEWER_CREDENTIAL, asgi_app=app
    ) as client:
        result = await client.get_run_inputs("default", "run_" + binding.run_id)

    assert result.response.truncated is truncated
    assert result.response.params == (None if truncated else json.loads(payload))
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_console_inspection_requires_live_session_and_honors_retirement(
    database: Database, preparer: DeploymentPreparer, api_capture: Capture
) -> None:
    async with database.transaction() as writer:
        ns = await Seeder(writer).namespace()
    owner = await token(database, ns, transcripts=True)
    clock = AuthorityClock()
    auth = StaticTokenAuthenticator({}, database)
    console = InstalledConsole(ORIGIN, ConsoleAssets(b"document", {}))
    app = create_application(
        auth,
        api_capture.diagnostics,
        clock,
        RequestIds(),
        deployment_services(database, preparer, HARNESS),
        run_events=RunEventRoute(database, clock),
        run_inputs=RunInputsRoute(database),
        console=console.routes(database, clock, auth),
    )
    async with (
        lifespan(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=ORIGIN, trust_env=False
        ) as browser,
    ):
        async with KoraClient(
            "http://127.0.0.1", VIEWER_CREDENTIAL, asgi_app=app
        ) as client:
            version = await publish(client)
            receipt = await client.trigger(
                "default",
                "report",
                TriggerRequest(params=OpaqueObject({"name": CANARY})),
            )
            assert isinstance(receipt.response, AcceptedRun)
            run = receipt.response.run_id
            await publish(client, revision=2)
        async with database.transaction() as writer:
            await writer.execute(
                update(graph_version)
                .where(graph_version.c.id == version[3:])
                .values(status="retired")
            )
        link = await browser.post(
            LOGIN_LINK_PATH,
            json={"namespace": "default", "run_id": run},
            headers=authorization(),
        )
        path = "/console" + PATH.format(run=run)
        details = "/console" + CATALOG + "/report?graph_version=" + version

        anonymous = await browser.get(path, headers=SAME_ORIGIN)
        await browser.get(link.json()["url"], headers=REDEMPTION)
        visible = await browser.get(path, headers=SAME_ORIGIN)
        release = await browser.get(details, headers=SAME_ORIGIN)
        wrong = await browser.get(path, headers={**SAME_ORIGIN, **authorization()})
        cross = await browser.get(path, headers={"sec-fetch-site": "cross-site"})
        async with database.transaction() as writer:
            await writer.execute(
                update(api_token)
                .where(api_token.c.id == owner)
                .values(namespaces=[{"namespace_id": ns, "transcripts": False}])
            )
        revoked = await browser.get(path, headers=SAME_ORIGIN)

    assert anonymous.status_code == 401
    assert visible.status_code == release.status_code == 200
    assert visible.json()["params"] == {"name": CANARY}
    assert release.json()["params_schema"] == SCHEMA
    assert release.json()["graph_version_id"] == version
    assert release.headers["x-kora-start"] == "unavailable"
    assert visible.headers["cache-control"] == "no-store"
    for response in (wrong, cross, revoked):
        assert response.status_code == 403
        assert CANARY not in response.text
    assert CANARY not in str(api_capture.finish())


@pytest.mark.asyncio
async def test_denied_inputs_skip_storage_and_disconnect_releases_snapshot(
    database: Database, api_capture: Capture
) -> None:
    binding = await seed(database, params=b'{"value":"private-input-canary"}')
    await token(database, binding.namespace_id, transcripts=True)
    await token(database, binding.namespace_id, "viewer")
    app = create_application(
        StaticTokenAuthenticator({}, database),
        api_capture.diagnostics,
        AuthorityClock(),
        RequestIds(),
        run_inputs=RunInputsRoute(database),
    )
    path = PATH.format(run="run_" + binding.run_id)
    call = DisconnectableEventPage(
        path, headers=[(b"authorization", authorization()["Authorization"].encode())]
    )
    engine = database.reader_engine.sync_engine
    ledger = ConnectionLedger(database)
    readers = 0

    def drop(connection: object, cursor: object, statement: str, *args: object) -> None:
        nonlocal readers
        if is_side_query(statement):
            readers += 1
            call.dropped.set()

    event.listen(engine, "before_cursor_execute", drop)
    try:
        async with client_for(app) as client:
            denied = await client.get(path, headers=authorization("viewer"))
        denied_reads = readers
        await call.run(app)
    finally:
        event.remove(engine, "before_cursor_execute", drop)

    assert denied.status_code == 403
    assert denied_reads == 0
    assert readers == 1
    assert call.status == 503
    assert CANARY.encode() not in call.body + denied.content
    assert ledger.outstanding == database.units_in_flight() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("side_row", "payload"),
    [
        (False, b'{"x":"private-input-canary"}'),
        (True, b'{"x":"private-input-canary","x":false}'),
        (True, b'{"x":"private-input-canary'),
    ],
    ids=["missing", "duplicate-key", "unterminated"],
)
async def test_inputs_fail_closed_on_missing_or_invalid_saved_bytes(
    database: Database, api_capture: Capture, side_row: bool, payload: bytes
) -> None:
    binding = await seed(database, params=payload, side_row=side_row)
    await token(database, binding.namespace_id, transcripts=True)
    app = create_application(
        StaticTokenAuthenticator({}, database),
        api_capture.diagnostics,
        AuthorityClock(),
        RequestIds(),
        run_inputs=RunInputsRoute(database),
    )
    path = PATH.format(run="run_" + binding.run_id)

    async with client_for(app) as client:
        result = await client.get(path, headers=authorization())

    assert result.status_code == 500
    assert result.json()["error"]["code"] == "API010"
    assert CANARY not in result.text + str(api_capture.finish())
    assert database.units_in_flight() == 0
