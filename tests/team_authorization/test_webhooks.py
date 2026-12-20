import json
import socket
import ssl
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select, update

from kora.api.application import create_application
from kora.api.console_assets import ConsoleAssets
from kora.api.graph_deployment_worker import DeploymentPreparer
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
from kora.standalone.webhook_keys import webhook_keys
from tests.api.deployment_cases import HARNESS, preparer
from tests.api.run_read_support import authorization
from tests.api.support import RequestIds, api_capture, deployment_services
from tests.api.test_deploy_route import body
from tests.api.test_webhooks import HOOK, MANAGE, MESSAGE, install, signed
from tests.cli.test_deploy_command import kora
from tests.client.support import write_tls_material
from tests.db.seed import Seeder
from tests.engine.graph_output_cases import child
from tests.engine.start_cases import start_rows
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.authentication.test_oidc import client, signer
from tests.team_authorization.test_git_release import operate, tools
from tests.team_authorization.test_team_browser import CALLBACK, person
from tests.team_authorization.test_team_clients import (
    BASE,
    GRAPH,
    grant,
    serve,
    single_step,
)

__all__ = ["api_capture", "preparer", "client", "signer"]


@pytest.mark.asyncio
async def test_https_webhook_clients_and_current_team_authority(
    database: Database,
    preparer: DeploymentPreparer,
    api_capture: Capture,
    client: OidcClient,
    directory: TeamDirectory,
    accounts: GraphAccounts,
    tmp_path: Path,
) -> None:
    async with database.transaction() as writer:
        namespace_id = await Seeder(writer).namespace()
    owner = await person(database, directory)
    await grant(database, directory, owner, namespace_id)
    clock = AuthorityClock()
    credentials = TeamCredentials(database, directory)
    ctx = replace(authentication_context(api_capture), clock=clock)
    cli = await credentials.issue(owner, "cli", ctx)
    mcp = await credentials.issue(owner, "mcp", ctx)
    headers = authorization(cli.value)
    confirmed = True
    profile = TeamExecution(
        HARNESS, "local", "worker", "incarnation", "domain", lambda: confirmed
    )
    services = replace(
        deployment_services(database, preparer, HARNESS), team_execution=profile
    )
    ir = single_step()
    child(ir, "graph")["overlap"] = "skip"
    secrets = tmp_path / "hooks"
    secrets.mkdir(mode=0o700)
    tls = write_tls_material(tmp_path)
    trust = ssl.create_default_context(cafile=str(tls.authority))
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        origin = f"https://127.0.0.1:{listener.getsockname()[1]}"
        env = {
            "KORA_URL": origin,
            "KORA_CA_BUNDLE": str(tls.authority),
            "KORA_NAMESPACE": "default",
        }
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
                webhook_keys=webhook_keys(secrets),
            )
            async with (
                serve(app, listener, tls) as access,
                httpx.AsyncClient(
                    base_url=origin,
                    trust_env=False,
                    verify=trust,
                    headers={"Connection": "close"},
                ) as http,
                tools(env | {"KORA_MCP_TOKEN": mcp.value}, "operating") as session,
            ):
                published = await http.post(
                    BASE + "/versions", headers=headers, json=body(ir, GRAPH)
                )
                assert published.status_code == 201
                async with database.transaction() as writer:
                    graph_id = await writer.scalar(select(graph.c.id))
                    assert isinstance(graph_id, str)
                    await accounts.set_enabled(
                        writer, namespace_id, graph_id, True, clock.now()
                    )
                    await writer.execute(
                        update(directory.membership).values(viewer=False)
                    )
                hidden = await http.put(MANAGE, headers=headers)
                denied = await http.get(MANAGE + "/status", headers=headers)
                async with database.transaction() as writer:
                    await writer.execute(
                        update(directory.membership).values(viewer=True)
                    )
                comparisons: list[tuple[object, object, object]] = []
                for action in ("set", "pause", "resume", "show"):
                    command = await kora(
                        ["webhook", action, GRAPH, "incoming", "--json"],
                        env | {"KORA_TOKEN": cli.value},
                    )
                    assert command.code == 0, command.stderr
                    via_tool = await operate(
                        session,
                        "webhook",
                        action=action,
                        trigger_name="incoming",
                        graph=GRAPH,
                    )
                    status = await http.get(MANAGE + "/status", headers=headers)
                    comparisons.append(
                        (json.loads(command.stdout), via_tool, status.json())
                    )
                key = install(secrets, status.json()["items"][0]["binding_id"])
                clock.moment = max(cli.expires_at, mcp.expires_at) + timedelta(
                    seconds=1
                )
                good = signed(clock, b"{}")
                skip = signed(clock, b"{}", message="skipped")

                first = await http.post(HOOK, content=b"{}", headers=good)
                overlap = await http.post(HOOK, content=b"{}", headers=skip)
                replay = await http.post(HOOK, content=b"{}", headers=skip)
                before = await start_rows(database)
                confirmed = False
                unavailable = await http.post(HOOK, content=b"{}", headers=good)
                confirmed = True
                async with database.transaction() as writer:
                    await accounts.set_enabled(
                        writer, namespace_id, graph_id, False, clock.now()
                    )
                revoked = [
                    await http.post(HOOK, content=b"{}", headers=h)
                    for h in (good, skip)
                ]
                async with database.transaction() as writer:
                    await accounts.set_enabled(
                        writer, namespace_id, graph_id, True, clock.now()
                    )
                    await writer.execute(
                        update(directory.membership).values(operator=False)
                    )
                forbidden = [
                    await http.post(HOOK, content=b"{}", headers=h)
                    for h in (good, skip, signed(clock, b"{}", message="new"))
                ]
                after = await start_rows(database)
                async with database.read_transaction() as reader:
                    revisions = (
                        await reader.scalars(select(run_account.c.revision))
                    ).all()

    assert hidden.json() == {"items": []}
    assert denied.status_code == 403
    assert all(command == tool == status for command, tool, status in comparisons)
    assert first.status_code == 201, first.text
    assert overlap.status_code == replay.status_code == 200
    assert (
        overlap.json()
        == replay.json()
        == {"outcome": "skipped", "reason": "overlap", "run_id": None}
    )
    assert all(r.status_code == 403 for r in [unavailable, *revoked, *forbidden])
    assert after == before
    assert len(after["receipt"]) == 2
    assert revisions == [1]
    for private in (
        key.read_text().strip(),
        good["webhook-signature"],
        MESSAGE,
        cli.value,
        mcp.value,
    ):
        assert private not in str(comparisons) + access.getvalue()
