import asyncio
import socket
import ssl
from dataclasses import replace
from pathlib import Path
from unittest.mock import create_autospec

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from httpx import AsyncClient
from sqlalchemy import event as sql_events
from sqlalchemy import select, update

from kora.api.application import create_application
from kora.api.console_assets import ConsoleAssets
from kora.api.console_routes import REDEMPTION, SESSION
from kora.api.exchange import COMPONENT
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.api.run_trigger_route import manual_start_preparation
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.tables import event, graph, run_account
from kora.db.team_authentication import TeamDirectory
from kora.engine.graph_accounts import GraphAccounts
from kora.engine.start_acceptance import (
    AcceptanceOutcome,
    BrowserStart,
    ManualStartSelection,
    StartAcceptance,
    accept_manual_start,
)
from kora.engine.start_records import prepare_manual_start_request
from kora.engine.team_execution import TeamExecution
from kora.ir.json import JsonObject
from kora.models.console import LOGIN_LINK_PATH
from kora.plugins.authentication.oidc_identity import OidcClient
from kora.protocols.authentication import AuthenticationContext
from kora.standalone.team_authentication import team_routes
from tests.api.deployment_cases import HARNESS, preparer
from tests.api.run_read_support import authorization
from tests.api.support import RequestIds, api_capture, deployment_services
from tests.api.test_console_graphs import DETAILS, LIST, START
from tests.api.test_console_sessions import SAME_ORIGIN
from tests.api.test_deploy_route import body
from tests.client.support import write_tls_material
from tests.db.seed import Seeder
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.authentication.test_oidc import client, issued, signer
from tests.team_authorization.test_team_browser import (
    CALLBACK,
    CODE,
    LOGIN,
    mutation,
    person,
    sign_in_query,
)
from tests.team_authorization.test_team_clients import (
    BASE,
    GRAPH,
    grant,
    pair,
    serve,
    single_step,
)

__all__ = ["api_capture", "client", "preparer", "signer"]


@pytest.mark.asyncio
@pytest.mark.parametrize("direct_first", [True, False], ids=["oidc", "link"])
async def test_console_keeps_viewer_operator_and_team_execution_separate(
    direct_first: bool,
    database: Database,
    directory: TeamDirectory,
    api_capture: Capture,
    client: OidcClient,
    signer: RSAPrivateKey,
    preparer: DeploymentPreparer,
    accounts: GraphAccounts,
    tmp_path: Path,
) -> None:
    owner = await person(database, directory)
    async with database.transaction() as writer:
        namespace = await Seeder(writer).namespace()
    await grant(database, directory, owner, namespace)
    clock = AuthorityClock()
    transport = create_autospec(AsyncClient, instance=True)
    tls = write_tls_material(tmp_path)
    trust = ssl.create_default_context(cafile=str(tls.authority))
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 0))
        origin = f"https://127.0.0.1:{listener.getsockname()[1]}"
        team = team_routes(
            origin,
            ConsoleAssets(b"doc", {}),
            database,
            clock,
            replace(client, redirect_uri=origin + CALLBACK),
            transport,
        )
        ready = False
        profile = TeamExecution(
            HARNESS, "local", "worker", "incarnation", "domain", lambda: ready
        )
        services = replace(
            deployment_services(database, preparer, HARNESS), team_execution=profile
        )
        app = create_application(
            team.authenticator,
            api_capture.diagnostics,
            clock,
            RequestIds(),
            services,
            team=team,
        )

        async def change(**rights: bool) -> None:
            async with database.transaction() as writer:
                await writer.execute(
                    update(directory.membership)
                    .where(directory.membership.c.owner_id == owner)
                    .values(**rights)
                )

        async with (
            serve(app, listener, tls) as access,
            AsyncClient(base_url=origin, trust_env=False, verify=trust) as browser,
        ):
            query = sign_in_query(await browser.get(LOGIN))
            transport.send.return_value = httpx.Response(
                200, json=issued(signer, query["nonce"])
            )
            login = await browser.get(
                CALLBACK, params={"state": query["state"], "code": CODE}
            )
            assert login.status_code == 303
            cli, _ = await pair(browser)
            published = await browser.post(
                BASE + "/versions",
                headers=authorization(cli.token),
                json=body(single_step(), GRAPH),
            )
            version = published.json()["graph_version_id"]
            request: JsonObject = {"graph_version": version, "params": {}}
            async with database.transaction() as writer:
                graph_id = await writer.scalar(
                    select(graph.c.id).where(graph.c.name == GRAPH)
                )
                assert isinstance(graph_id, str)
                await accounts.set_enabled(
                    writer, namespace, graph_id, True, clock.now()
                )
            key = {"idempotency-key": "browser"}
            cookie = browser.cookies[SESSION]
            session = team.console.sessions.current(cookie)
            assert session is not None
            assert team.console.authenticate_browser is not None
            principal = await team.console.authenticate_browser(
                owner,
                session.credential.token_id,
                AuthenticationContext(
                    logger=api_capture.diagnostics.logger(COMPONENT), clock=clock
                ),
            )
            proof = BrowserStart(
                owner,
                session.credential.token_id,
                lambda: team.console.sessions.current(cookie) is session,
            )
            prepared = prepare_manual_start_request(
                namespace, graph_id, {}, graph_version_id=version.removeprefix("gv_")
            )

            async def stale_start(key: str) -> StartAcceptance:
                result = await accept_manual_start(
                    ManualStartSelection(database, profile, clock.now),
                    principal,
                    prepared,
                    key,
                    manual_start_preparation(services, prepared, key),
                    deadline=asyncio.get_running_loop().time() + 10,
                    identifiers=services.identifiers,
                    clock=clock.now,
                    browser=proof,
                )
                assert isinstance(result, StartAcceptance)
                return result

            direct_headers = mutation(browser) | key
            async with database.read_transaction() as reader:
                tokens = (await reader.scalars(select(directory.token.c.id))).all()
            engine = database.writer_engine.sync_engine
            receipt_written = asyncio.Event()

            def expire_after_receipt(
                connection: object, cursor: object, statement: str, *args: object
            ) -> None:
                if statement.lstrip().startswith("INSERT INTO inbound_event "):
                    receipt_written.set()
                    clock.moment = session.expires

            ready = True
            page = await browser.get(LIST, headers=SAME_ORIGIN)
            direct = await browser.get(DETAILS, headers=SAME_ORIGIN)
            wrong_origin = await browser.post(
                START,
                headers={**direct_headers, "origin": "https://other.invalid"},
                json=request,
            )
            bad_csrf = await browser.post(
                START,
                headers={**direct_headers, "x-csrf-token": "0" * 64},
                json=request,
            )
            started = repeated = None
            if direct_first:
                started = await browser.post(
                    START, headers=direct_headers, json=request
                )
                repeated = await browser.post(
                    START, headers=direct_headers, json=request
                )
            await change(operator=False)
            revoked = await browser.post(START, headers=direct_headers, json=request)
            stale_grant = await stale_start("browser")
            await change(operator=True)
            if direct_first:
                clock.moment = session.expires
            sql_events.listen(engine, "after_cursor_execute", expire_after_receipt)
            try:
                expired = await browser.post(
                    START, headers=direct_headers, json=request
                )
            finally:
                sql_events.remove(engine, "after_cursor_execute", expire_after_receipt)
            stale_session = await stale_start("browser")
            link = await browser.post(
                LOGIN_LINK_PATH,
                headers=authorization(cli.token),
                json={"destination": "session"},
            )
            redeemed = await browser.get(link.json()["url"], headers=REDEMPTION)
            headers = mutation(browser) | key
            ready = False
            unavailable = await browser.get(DETAILS, headers=SAME_ORIGIN)
            disabled = await browser.post(START, headers=headers, json=request)
            ready = True
            await change(operator=False)
            viewer = await browser.get(DETAILS, headers=SAME_ORIGIN)
            denied = await browser.post(START, headers=headers, json=request)
            await change(operator=True)
            card = await browser.get(DETAILS, headers=SAME_ORIGIN)
            linked = await browser.post(START, headers=headers, json=request)
            await change(operator=False, viewer=False)
            replay = await browser.post(START, headers=headers, json=request)
            removed = await browser.get(DETAILS, headers=SAME_ORIGIN)

    async with database.read_transaction() as reader:
        remaining = (await reader.scalars(select(directory.token.c.id))).all()
        binding = (await reader.execute(select(run_account))).mappings().one()
        actor = await reader.scalar(
            select(event.c.actor).where(event.c.run_id == binding["run_id"])
        )
    assert page.json()["items"][0]["graph_version_id"] == version
    assert direct.headers["X-Kora-Start"] == "request"
    assert "X-Kora-Evaluations" not in direct.headers
    assert "X-Kora-Experiments" not in direct.headers
    assert expired.status_code == 401
    assert receipt_written.is_set() is not direct_first
    assert stale_grant == stale_session == StartAcceptance(AcceptanceOutcome.REFUSED)
    assert sorted(remaining) == sorted(tokens)
    assert session.credential.token_id not in remaining
    assert redeemed.status_code == 303
    assert unavailable.headers["X-Kora-Start"] == "unavailable"
    assert viewer.headers["X-Kora-Start"] == "denied"
    assert card.headers["X-Kora-Start"] == "request"
    assert linked.status_code == (200 if direct_first else 201)
    assert linked.json()["run_id"] == "run_" + binding["run_id"]
    if direct_first:
        assert started is not None
        assert repeated is not None
        assert started.status_code == 201
        assert repeated.status_code == 200
        assert started.json() == repeated.json() == linked.json()
    assert actor == {
        "kind": "user",
        "owner": owner,
        "token_id": session.credential.token_id if direct_first else cli.token_id,
    }
    for response in (
        wrong_origin,
        bad_csrf,
        revoked,
        disabled,
        denied,
        replay,
        removed,
    ):
        assert response.status_code == 403
        assert binding["run_id"] not in response.text
    log = str(api_capture.finish()) + access.getvalue()
    assert all(value not in log for value in (cli.token, headers["x-csrf-token"], CODE))
