import asyncio
import json
from collections.abc import AsyncIterator

import httpx
import pytest
from sqlalchemy import update

from kora.api.application import create_application
from kora.api.console_assets import ConsoleAssets
from kora.api.console_routes import CSRF, REDEMPTION
from kora.api.console_sessions import SESSION_LIFETIME
from kora.api.graph_deployment import PreparedDeployment
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.api.run_event_route import RunEventRoute
from kora.client import KoraClient
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.tables import api_token
from kora.db.tokens import revoke_token
from kora.models.console import LOGIN_LINK_PATH
from kora.models.runs import AcceptedRun
from kora.plugins.authentication.static_token import StaticTokenAuthenticator
from kora.standalone.console import InstalledConsole
from tests.api import deployment_cases
from tests.api.deployment_cases import HARNESS, default_prepared_deployment, preparer
from tests.api.run_read_support import VIEWER_CREDENTIAL, authorization, token
from tests.api.support import RequestIds, api_capture, deployment_services, lifespan
from tests.api.test_console_sessions import HTTP_ORIGIN, LOGOUT, ORIGIN, SAME_ORIGIN
from tests.api.test_launchable_graphs import PATH, PRIVATE, SCHEMA, publish
from tests.db.closing import ConnectionLedger, until
from tests.db.seed import Seeder
from tests.engine.start_cases import start_rows
from tests.plugins.authentication.support import AuthorityClock

__all__ = ["api_capture", "default_prepared_deployment", "preparer"]
LIST = "/console" + PATH
DETAILS = LIST + "/report"
START = "/console/api/v1/namespaces/default/graphs/report/runs"
PARAMS = {"name": "private-graph-input"}


@pytest.mark.asyncio
async def test_queued_reads_recheck_identity_and_access_before_new_publications(
    database: Database,
    preparer: DeploymentPreparer,
    api_capture: Capture,
    default_prepared_deployment: PreparedDeployment,
) -> None:
    async with database.transaction() as writer:
        ns = await Seeder(writer).namespace(deployment_cases.NAMESPACE)
    viewer = await token(database, ns)
    publisher = await token(database, ns, "publisher")
    reassigned = await token(database, ns, "reassigned")
    revoked = await token(database, ns, "revoked")
    card = (
        PATH.replace("default", deployment_cases.NAMESPACE)
        + "/"
        + deployment_cases.GRAPH
    )
    clock = AuthorityClock()
    auth = StaticTokenAuthenticator({}, database)
    console = InstalledConsole(ORIGIN, ConsoleAssets(b"<html><head></head></html>", {}))
    app = create_application(
        auth,
        api_capture.diagnostics,
        clock,
        RequestIds(),
        deployment_services(database, preparer, HARNESS),
        console=console.routes(database, clock, auth),
    )
    async with (
        lifespan(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=ORIGIN, trust_env=False
        ) as browser,
    ):
        link = await browser.post(
            LOGIN_LINK_PATH, headers=authorization(), json={"destination": "session"}
        )
        login = await browser.get(link.json()["url"], headers=REDEMPTION)
        assert login.status_code == 303

        async with asyncio.TaskGroup() as group:
            async with preparer.hold():
                bearer = group.create_task(browser.get(card, headers=authorization()))
                session = group.create_task(
                    browser.get("/console" + card, headers=SAME_ORIGIN)
                )
                changed = group.create_task(
                    browser.get(card, headers=authorization("reassigned"))
                )
                invalid = group.create_task(
                    browser.get(card, headers=authorization("revoked"))
                )
                await until(lambda: preparer.waiting_reads == 4)
                async with database.transaction() as writer:
                    await revoke_token(writer, revoked)
                    await writer.execute(
                        update(api_token)
                        .where(api_token.c.id == viewer)
                        .values(namespaces=[])
                    )
                    await writer.execute(
                        update(api_token)
                        .where(api_token.c.id == reassigned)
                        .values(owner="new-owner")
                    )
                await deployment_cases.publish(
                    database, default_prepared_deployment, ns, publisher, "saved-actor"
                )
        fresh = await browser.get(card, headers=authorization())
        visible = await browser.get(card, headers=authorization("publisher"))

    assert visible.status_code == 200
    assert fresh.status_code == 403
    assert invalid.result().status_code == 401
    assert invalid.result().headers["cache-control"] == "no-store"
    for response in (bearer.result(), session.result(), changed.result()):
        assert response.status_code == fresh.status_code
        assert visible.json()["graph_version_id"] not in response.text
        assert response.headers["cache-control"] == "no-store"
    assert preparer.waiting_reads == database.units_in_flight() == 0
    assert not preparer.busy


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("origin", "csrf_name"), [(ORIGIN, CSRF), (HTTP_ORIGIN, "kora_csrf")]
)
async def test_session_discovers_pins_and_reopens_a_run(
    database: Database,
    preparer: DeploymentPreparer,
    api_capture: Capture,
    origin: str,
    csrf_name: str,
) -> None:
    ledger = ConnectionLedger(database)
    async with database.transaction() as writer:
        ns = await Seeder(writer).namespace()
    identity = await token(database, ns)
    clock = AuthorityClock()
    auth = StaticTokenAuthenticator({}, database)
    console = InstalledConsole(origin, ConsoleAssets(b"<html><head></head></html>", {}))
    app = create_application(
        auth,
        api_capture.diagnostics,
        clock,
        RequestIds(),
        deployment_services(database, preparer, HARNESS),
        run_events=RunEventRoute(database, clock),
        console=console.routes(database, clock, auth),
    )
    async with (
        lifespan(app),
        KoraClient("http://127.0.0.1", VIEWER_CREDENTIAL, asgi_app=app) as author,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=origin, trust_env=False
        ) as browser,
    ):
        version = await publish(author)
        await publish(author, "second")
        link = await browser.post(
            LOGIN_LINK_PATH, headers=authorization(), json={"destination": "session"}
        )
        login = await browser.get(link.json()["url"], headers=REDEMPTION)
        assert login.status_code == 303
        headers = {
            **SAME_ORIGIN,
            "origin": origin,
            "x-csrf-token": browser.cookies[csrf_name],
            "idempotency-key": "one",
        }
        body = {"graph_version": version, "params": PARAMS}

        console_page = await browser.get("/console/session")
        schema = await browser.get("/api/v1/openapi.json", headers=authorization())
        listing = await browser.get(LIST + "?limit=1", headers=SAME_ORIGIN)
        details = await browser.get(DETAILS, headers=SAME_ORIGIN)
        await publish(author, revision=2)
        topology_path = f"{DETAILS}/topology?graph_version={version}"
        topology = await browser.get(topology_path, headers=SAME_ORIGIN)
        bearer = await browser.get(
            topology_path, headers={**SAME_ORIGIN, **authorization()}
        )
        cross_site = await browser.get(
            topology_path, headers={"sec-fetch-site": "cross-site"}
        )
        first = await browser.post(START, json=body, headers=headers)
        receipt = AcceptedRun.model_validate_json(first.content)
        again = await browser.post(START, json=body, headers=headers)
        changed = await browser.post(
            START, json={**body, "params": {"name": "changed"}}, headers=headers
        )
        history = await browser.get(
            f"/console/api/v1/namespaces/default/runs/{receipt.run_id}/events",
            headers=SAME_ORIGIN,
        )
        async with database.transaction() as writer:
            await writer.execute(
                update(api_token)
                .where(api_token.c.id == identity)
                .values(namespaces=[])
            )
        continued = await browser.get(
            LIST,
            params={"limit": 1, "cursor": listing.json()["next_cursor"]},
            headers=SAME_ORIGIN,
        )
        denied = await browser.get(DETAILS, headers=SAME_ORIGIN)
        inaccessible = await browser.get(topology_path, headers=SAME_ORIGIN)
        replay = await browser.post(START, json=body, headers=headers)
        async with database.transaction() as writer:
            await revoke_token(writer, identity)
        revoked = await browser.get(LIST, headers=SAME_ORIGIN)
        signed_out = await browser.get(topology_path, headers=SAME_ORIGIN)

    entry = {"graph": "report", "graph_version_id": version, "number": 1}
    assert (
        console_page.text.count('<meta name="kora-topology" content="enabled" />') == 1
    )
    assert schema.status_code == 200
    assert schema.json()["components"]["securitySchemes"]["SessionCookie"] == {
        "type": "apiKey",
        "in": "cookie",
        "name": csrf_name.replace("csrf", "session"),
    }
    assert schema.json()["paths"]["/api/v1/auth/current-session"]["get"][
        "security"
    ] == [{"BearerAuth": []}, {"SessionCookie": []}]
    assert all(not path.startswith("/console/") for path in schema.json()["paths"])
    assert listing.json()["items"] == [entry]
    assert listing.json()["next_cursor"]
    assert details.json() == {**entry, "params_schema": SCHEMA}
    assert details.headers["X-Kora-Start"] == "request"
    assert topology.status_code == 200
    assert topology.json()["graph_version_id"] == version
    assert "X-Kora-Start" not in topology.headers
    assert PRIVATE not in topology.text
    assert bearer.status_code == cross_site.status_code == 403
    assert inaccessible.status_code == 404
    assert version not in inaccessible.text
    assert signed_out.status_code == 401
    assert (first.status_code, again.status_code) == (201, 200)
    assert receipt.graph_version_id == version
    assert first.json() == again.json()
    assert changed.status_code == 409
    assert changed.json()["error"]["code"] == "API004"
    assert history.json()["items"][0]["run_id"] == receipt.run_id
    assert continued.status_code == denied.status_code == replay.status_code == 403
    assert receipt.run_id not in replay.text
    assert revoked.status_code == 401
    assert all(
        r.headers["cache-control"] == "no-store"
        for r in (
            listing,
            details,
            topology,
            first,
            again,
            denied,
            revoked,
            inaccessible,
            signed_out,
        )
    )
    records = str(api_capture.finish())
    assert all(
        value not in records
        for value in (
            PRIVATE,
            PARAMS["name"],
            VIEWER_CREDENTIAL,
            headers["x-csrf-token"],
        )
    )
    assert not preparer.busy
    assert ledger.outstanding == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("origin", "csrf_name"), [(ORIGIN, CSRF), (HTTP_ORIGIN, "kora_csrf")]
)
async def test_only_a_current_session_can_submit_a_pinned_request(
    database: Database,
    preparer: DeploymentPreparer,
    api_capture: Capture,
    origin: str,
    csrf_name: str,
) -> None:
    async with database.transaction() as writer:
        ns = await Seeder(writer).namespace()
    await token(database, ns)
    clock = AuthorityClock()
    auth = StaticTokenAuthenticator({}, database)
    console = InstalledConsole(origin, ConsoleAssets(b"<html><head></head></html>", {}))
    app = create_application(
        auth,
        api_capture.diagnostics,
        clock,
        RequestIds(),
        deployment_services(database, preparer, HARNESS),
        console=console.routes(database, clock, auth),
    )
    async with (
        lifespan(app),
        KoraClient("http://127.0.0.1", VIEWER_CREDENTIAL, asgi_app=app) as author,
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=origin, trust_env=False
        ) as browser,
    ):
        body = {"graph_version": await publish(author), "params": PARAMS}
        link = await browser.post(
            LOGIN_LINK_PATH, headers=authorization(), json={"destination": "session"}
        )
        anonymous = await browser.get(LIST, headers=SAME_ORIGIN)
        await browser.get(link.json()["url"], headers=REDEMPTION)
        headers = {
            **SAME_ORIGIN,
            "origin": origin,
            "x-csrf-token": browser.cookies[csrf_name],
            "idempotency-key": "private-key",
        }
        invalid = [
            {**headers, **authorization()},
            {**headers, "sec-fetch-site": "cross-site"},
            {**headers, "origin": "https://other.invalid"},
            {**headers, "x-csrf-token": "0" * 64},
            {k: v for k, v in headers.items() if k != "origin"},
            {k: v for k, v in headers.items() if k != "x-csrf-token"},
        ]

        async def expire() -> AsyncIterator[bytes]:
            clock.moment += SESSION_LIFETIME
            yield json.dumps(body).encode()

        refused = [
            await browser.post(START, json=body, headers=item) for item in invalid
        ]
        wrong_site = await browser.get(DETAILS)
        mixed = await browser.get(LIST, headers=SAME_ORIGIN | authorization())
        public = await browser.get(PATH, headers=SAME_ORIGIN)
        public_start = await browser.post(
            START.removeprefix("/console"), json=body, headers=headers
        )
        lossy = await browser.post(
            START,
            content=json.dumps(body).replace(
                '"name":', '"count": 9007199254740993.0, "name":'
            ),
            headers=headers | {"content-type": "application/json"},
        )
        invalid_requests = [
            await browser.post(START + "?key=x", json=body, headers=headers),
            await browser.post(START, json={"params": PARAMS}, headers=headers),
            await browser.post(
                START, json=body | {"allow_unenforced_secrets": True}, headers=headers
            ),
            await browser.post(
                START,
                json=body,
                headers={k: v for k, v in headers.items() if k != "idempotency-key"},
            ),
            await browser.post(
                START,
                json={"params": {}, "graph_version": body["graph_version"]},
                headers=headers,
            ),
        ]
        expired = await browser.post(
            START,
            content=expire(),
            headers=headers | {"content-type": "application/json"},
        )
        logout = await browser.delete(LOGOUT, headers=headers)
        rows = await start_rows(database)

    assert (
        anonymous.status_code == public.status_code == public_start.status_code == 401
    )
    assert all(r.status_code == 403 for r in (*refused, wrong_site, mixed))
    assert lossy.status_code == 422
    assert lossy.json()["error"]["code"] == "API003"
    assert lossy.json()["error"]["details"] == {
        "field_path": "params.count",
        "rule": "number_precision",
        "expected": "number preserving integer precision",
    }
    assert "9007199254740993" not in lossy.text
    assert all(r.status_code == 422 for r in invalid_requests)
    assert expired.status_code == logout.status_code == 401
    assert not any(rows.values())
