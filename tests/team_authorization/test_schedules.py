from dataclasses import replace
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import select, update

from kora.api.application import create_application
from kora.api.console_assets import ConsoleAssets
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.api.weekly import WeeklyRunner
from kora.conformance.authentication import authentication_context
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.tables import graph, run_account
from kora.db.team_authentication import TeamDirectory
from kora.engine.graph_accounts import GraphAccounts
from kora.engine.team_execution import TeamExecution
from kora.plugins.authentication.oidc_identity import OidcClient
from kora.plugins.authentication.team_credentials import TeamCredentials
from kora.standalone.team_authentication import team_routes
from tests.api.deployment_cases import HARNESS, preparer
from tests.api.run_read_support import authorization
from tests.api.support import RequestIds, api_capture, deployment_services
from tests.api.test_deploy_route import body
from tests.api.test_schedules import DUE, PATH, SET, schedule
from tests.db.seed import Seeder
from tests.engine.graph_output_cases import child
from tests.engine.start_cases import start_rows
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.authentication.test_oidc import client, signer
from tests.team_authorization.test_team_browser import CALLBACK, person
from tests.team_authorization.test_team_clients import GRAPH, grant, single_step

__all__ = ["api_capture", "preparer", "client", "signer"]


@pytest.mark.asyncio
@pytest.mark.parametrize("catch_up", [False, True])
@pytest.mark.parametrize("change", ["operator", "account", "profile", "overlap"])
async def test_scheduled_team_authority_after_token_expiry(
    database: Database,
    preparer: DeploymentPreparer,
    api_capture: Capture,
    client: OidcClient,
    directory: TeamDirectory,
    accounts: GraphAccounts,
    change: str,
    catch_up: bool,
) -> None:
    async with database.transaction() as writer:
        namespace_id = await Seeder(writer).namespace()
    owner = await person(database, directory)
    await grant(database, directory, owner, namespace_id)
    clock = AuthorityClock(DUE - timedelta(days=1))
    credentials = TeamCredentials(database, directory)
    ctx = replace(authentication_context(api_capture), clock=clock)
    token = await credentials.issue(owner, "cli", ctx)
    headers = authorization(token.value)
    origin = "https://team.test"
    confirmed = True
    profile = TeamExecution(
        HARNESS, "local", "worker", "incarnation", "domain", lambda: confirmed
    )
    services = replace(
        deployment_services(database, preparer, HARNESS), team_execution=profile
    )
    ir = single_step()
    child(ir, "graph")["overlap"] = "skip"
    async with httpx.AsyncClient(trust_env=False) as transport:
        team = team_routes(
            origin,
            ConsoleAssets(b"doc", {}),
            database,
            clock,
            replace(client, redirect_uri=origin + CALLBACK),
            transport,
        )
        app = create_application(
            team.authenticator,
            api_capture.diagnostics,
            clock,
            RequestIds(),
            services,
            team=team,
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=origin, trust_env=False
        ) as http:
            deployed = await http.post(
                PATH.removesuffix("/triggers") + "/versions",
                headers=headers,
                json=body(ir, GRAPH),
            )
            assert deployed.status_code == 201, deployed.text
            version = deployed.json()["graph_version_id"]
            async with database.transaction() as writer:
                graph_id = await writer.scalar(select(graph.c.id))
                assert isinstance(graph_id, str)
                await accounts.set_enabled(
                    writer, namespace_id, graph_id, True, clock.now()
                )
            async with database.transaction() as writer:
                await writer.execute(update(directory.membership).values(viewer=False))
            settings = schedule(version)
            settings["params"] = {}
            if catch_up:
                settings.update(cron="* * * * *", misfire="fire_once")
            configured = await http.put(SET, headers=headers, json=settings)
            assert configured.status_code == 200, configured.text
            assert configured.json() == {"items": []}
            denied = await http.get(PATH, headers=headers)
            assert denied.status_code == 403
            async with database.transaction() as writer:
                await writer.execute(update(directory.membership).values(viewer=True))

            clock.moment = DUE
            assert token.expires_at < clock.now()
            first = await WeeklyRunner(services, clock).tick()
            replay = await WeeklyRunner(services, clock).tick()
            clock.moment += timedelta(weeks=1)
            async with database.transaction() as writer:
                if change == "operator":
                    await writer.execute(
                        update(directory.membership).values(operator=False)
                    )
                if change == "account":
                    await accounts.set_enabled(
                        writer, namespace_id, graph_id, False, clock.now()
                    )
                if change == "profile":
                    confirmed = False
            second = await WeeklyRunner(services, clock).tick()
            refresh = await credentials.issue(owner, "mcp", ctx)
            shown = await http.get(PATH, headers=authorization(refresh.value))
            rows = await start_rows(database)
            async with database.read_transaction() as reader:
                revisions = (await reader.scalars(select(run_account.c.revision))).all()

    assert first
    assert not replay
    assert second
    assert revisions == [1]
    assert len(rows["run"]) == 1
    assert shown.status_code == 200
    last = shown.json()["items"][0]["last"]
    if catch_up:
        assert last["scheduled_at"] == "2026-12-18T06:01:00.000000Z"
        assert shown.json()["items"][0]["next_fire_at"] == "2026-12-25T06:01:00.000000Z"
    else:
        assert last["scheduled_at"] == "2026-12-25T06:00:00.000000Z"
    assert last["run_id"] is None
    if change == "overlap":
        assert (last["outcome"], last["reason"]) == ("skipped", "overlap")
        assert len(rows["receipt"]) == 2
    else:
        assert (last["outcome"], last["reason"]) == ("rejected", "forbidden")
        assert len(rows["receipt"]) == 1
