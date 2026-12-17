import json
from collections.abc import AsyncIterator
from dataclasses import replace
from unittest.mock import create_autospec

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from httpx import AsyncClient
from sqlalchemy import select, update

from kora.api.application import create_application
from kora.api.console_assets import ConsoleAssets
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.tables import graph_version, run_account
from kora.db.team_authentication import TeamDirectory
from kora.ir.json import JsonObject
from kora.plugins.authentication.oidc_identity import OidcClient
from kora.standalone.team_authentication import team_routes
from tests.api.deployment_cases import HARNESS, preparer
from tests.api.support import RequestIds, api_capture, deployment_services, lifespan
from tests.api.test_console_sessions import ORIGIN
from tests.api.test_deploy_route import body
from tests.db.seed import Seeder
from tests.engine.start_cases import start_rows
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.authentication.test_oidc import client, issued, signer
from tests.team_authorization.test_team_browser import (
    CALLBACK,
    CODE,
    LOGIN,
    person,
    sign_in_query,
)
from tests.team_authorization.test_team_clients import (
    BASE,
    GRAPH,
    grant,
    pair,
    single_step,
)

__all__ = ["api_capture", "client", "preparer", "signer"]


@pytest.mark.asyncio
async def test_team_rechecks_editor_and_refuses_starts_without_a_profile(
    database: Database,
    directory: TeamDirectory,
    api_capture: Capture,
    client: OidcClient,
    signer: RSAPrivateKey,
    preparer: DeploymentPreparer,
) -> None:
    owner = await person(database, directory)
    async with database.transaction() as writer:
        namespace = await Seeder(writer).namespace()
    await grant(database, directory, owner, namespace)
    clock = AuthorityClock()
    transport = create_autospec(AsyncClient, instance=True)
    team = team_routes(
        ORIGIN,
        ConsoleAssets(b"doc", {}),
        database,
        clock,
        replace(client, redirect_uri=ORIGIN + CALLBACK),
        transport,
    )
    services = deployment_services(database, preparer, HARNESS)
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

    async def during_body(payload: JsonObject, **rights: bool) -> AsyncIterator[bytes]:
        await change(**rights)
        yield json.dumps(payload).encode()

    async with (
        lifespan(app),
        AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=ORIGIN, trust_env=False
        ) as browser,
    ):
        query = sign_in_query(await browser.get(LOGIN))
        transport.send.return_value = httpx.Response(
            200, json=issued(signer, query["nonce"])
        )
        signed_in = await browser.get(
            CALLBACK, params={"state": query["state"], "code": CODE}
        )
        assert signed_in.status_code == 303
        cli, _ = await pair(browser)
        headers = {
            "authorization": "Bearer " + cli.token,
            "content-type": "application/json",
        }
        publish = BASE + "/versions"
        runs = BASE + "/runs"
        refused = await browser.post(
            publish,
            headers=headers,
            content=during_body(body(single_step(), GRAPH), editor=False),
        )
        async with database.read_transaction() as reader:
            unpublished = await reader.scalar(select(graph_version.c.id))
        await change(editor=True)
        published = await browser.post(
            publish, headers=headers, json=body(single_step(), GRAPH)
        )
        assert published.status_code == 201
        request: JsonObject = {
            "params": {},
            "graph_version": published.json()["graph_version_id"],
        }
        keyed = headers | {"idempotency-key": "first"}
        before = await start_rows(database)

        denied = await browser.post(runs, headers=keyed, json=request)
        repeated = await browser.post(runs, headers=keyed, json=request)
        after = await start_rows(database)
    async with database.read_transaction() as reader:
        binding = await reader.scalar(select(run_account.c.run_id))

    assert refused.status_code == 403
    assert unpublished is None
    assert denied.status_code == repeated.status_code == 403
    assert before == after
    assert binding is None
