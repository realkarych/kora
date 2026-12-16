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
from kora.api.exchange import ApiExchange
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.api.graph_services import GraphServices
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.tables import (
    graph,
    graph_version,
    run_account,
)
from kora.db.tables import namespace as namespace_table
from kora.db.team_authentication import TeamDirectory
from kora.engine.graph_accounts import GraphAccounts
from kora.engine.team_execution import TeamExecution
from kora.ir.json import JsonObject
from kora.plugins.authentication.oidc_identity import OidcClient
from kora.standalone.team_authentication import team_routes
from tests.api.deployment_cases import HARNESS, preparer, skeleton_ir
from tests.api.support import RequestIds, api_capture, deployment_services, lifespan
from tests.api.test_console_sessions import ORIGIN
from tests.api.test_deploy_route import body
from tests.db.seed import Seeder
from tests.engine.graph_output_cases import child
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
async def test_team_start_requires_current_operator_and_an_enforceable_graph(
    database: Database,
    directory: TeamDirectory,
    api_capture: Capture,
    client: OidcClient,
    signer: RSAPrivateKey,
    preparer: DeploymentPreparer,
    accounts: GraphAccounts,
) -> None:
    owner = await person(database, directory)
    async with database.transaction() as writer:
        namespace = await Seeder(writer).namespace()
    await grant(database, directory, owner, namespace)
    clock = AuthorityClock()
    transport = create_autospec(AsyncClient, instance=True)

    def application(services: GraphServices) -> ApiExchange:
        team = team_routes(
            ORIGIN,
            ConsoleAssets(b"doc", {}),
            database,
            clock,
            replace(client, redirect_uri=ORIGIN + CALLBACK),
            transport,
        )
        return create_application(
            team.authenticator,
            api_capture.diagnostics,
            clock,
            RequestIds(),
            services,
            team=team,
        )

    execution = TeamExecution(
        HARNESS, "local", "worker", "incarnation", "domain", lambda: True
    )
    services = deployment_services(database, preparer, HARNESS)
    app = application(replace(services, team_execution=execution))
    without_profile = application(services)
    commands = skeleton_ir(graph=GRAPH, namespace="default")
    restricted = single_step()
    child(restricted, "graph", "nodes", "agent", "config")["tool_policy"] = {
        "deny": ["Bash"]
    }
    extension = single_step()
    child(extension, "graph", "nodes", "agent", "config")["x-extra"] = True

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
        lifespan(without_profile),
        AsyncClient(
            transport=httpx.ASGITransport(app=without_profile),
            base_url=ORIGIN,
            trust_env=False,
        ) as blocked,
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
        versions: list[str] = []
        for ir in (commands, extension, restricted, single_step()):
            saved = await browser.post(publish, headers=headers, json=body(ir, GRAPH))
            assert saved.status_code == 201
            versions.append(saved.json()["graph_version_id"])
        async with database.transaction() as writer:
            graph_id = await writer.scalar(
                select(graph.c.id).where(graph.c.name == GRAPH)
            )
            assert isinstance(graph_id, str)
            await accounts.set_enabled(writer, namespace, graph_id, True, clock.now())
        request: JsonObject = {"params": {}, "graph_version": versions[-1]}
        keyed = headers | {"idempotency-key": "first"}
        before = await start_rows(database)

        denied = [
            await browser.post(
                runs, headers=keyed, json={**request, "graph_version": version}
            )
            for version in versions[:-1]
        ]
        denied.append(await blocked.post(runs, headers=keyed, json=request))
        denied.append(
            await browser.post(
                runs, headers=keyed, json={**request, "allow_unenforced_secrets": True}
            )
        )
        denied.append(
            await browser.post(
                runs, headers=keyed, content=during_body(request, operator=False)
            )
        )
        await change(operator=True, viewer=False, editor=False)
        async with database.transaction() as writer:
            await writer.execute(
                update(namespace_table)
                .where(namespace_table.c.id == namespace)
                .values(policy_revision=2, policy={"tool_policy": {"deny": ["Bash"]}})
            )
        denied.append(await browser.post(runs, headers=keyed, json=request))
        async with database.transaction() as writer:
            await writer.execute(
                update(namespace_table)
                .where(namespace_table.c.id == namespace)
                .values(policy_revision=3, policy={})
            )
        unchanged = await start_rows(database)
        async with database.read_transaction() as reader:
            early_binding = await reader.scalar(select(run_account.c.run_id))
        accepted = await browser.post(runs, headers=keyed, json=request)
        after = await start_rows(database)
        denied.append(await blocked.post(runs, headers=keyed, json=request))
        denied.append(
            await browser.post(
                runs,
                headers=keyed,
                content=during_body(request, operator=False, admin=True, approve=True),
            )
        )
        denied.append(await browser.post(runs, headers=keyed, json=request))
        final = await start_rows(database)
    async with database.read_transaction() as reader:
        binding = (await reader.execute(select(run_account))).mappings().one()

    assert refused.status_code == 403
    assert unpublished is None
    assert [response.status_code for response in denied] == [403] * 10
    assert before == unchanged
    assert early_binding is None
    assert accepted.status_code == 201
    assert after == final
    assert accepted.json()["run_id"] == "run_" + binding["run_id"]
    assert all(binding["run_id"] not in response.text for response in denied)
    assert len(after["run"]) == len(after["receipt"]) == len(after["event"]) == 1
