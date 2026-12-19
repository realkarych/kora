import asyncio
import json
import logging
import socket
import ssl
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import replace
from io import StringIO
from pathlib import Path
from unittest.mock import create_autospec

import httpx
import pytest
import uvicorn
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from httpx import AsyncClient
from sqlalchemy import insert, select, update
from starlette.types import ASGIApp

from kora.api.application import create_application
from kora.api.console_assets import ConsoleAssets
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.api.run_event_route import RunEventRoute
from kora.api.run_result_route import RunResultRoute
from kora.api.team_routes import TokenReceipt
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.tables import event, graph, run_account
from kora.db.team_authentication import TeamDirectory
from kora.engine.graph_accounts import GraphAccounts
from kora.engine.team_execution import TeamExecution
from kora.ir.json import JsonObject
from kora.models.run_result import RunResult
from kora.plugins.authentication.oidc_identity import OidcClient
from kora.standalone.team_authentication import team_routes
from tests.api.deployment_cases import HARNESS, preparer, skeleton_ir
from tests.api.run_read_support import authorization
from tests.api.support import RequestIds, api_capture, deployment_services
from tests.api.test_deploy_route import body
from tests.api.test_launchable_graphs import PATH
from tests.api.test_run_result import CANARY, saved_result
from tests.cli.test_deploy_command import kora
from tests.client.support import BOUND, ReadyServer, TlsMaterial, write_tls_material
from tests.db.closing import ConnectionLedger
from tests.db.seed import Seeder
from tests.engine.graph_output_cases import child
from tests.mcp.test_stdio_deploy import start
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.authentication.team import membership
from tests.plugins.authentication.test_oidc import client, issued, signer
from tests.team_authorization.test_team_browser import (
    CALLBACK,
    CODE,
    LOGIN,
    TOKENS,
    mutation,
    person,
    sign_in_query,
)

__all__ = ["api_capture", "client", "preparer", "signer"]
GRAPH = "report"
BASE = f"/api/v1/namespaces/default/graphs/{GRAPH}"


def single_step() -> JsonObject:
    ir = skeleton_ir(graph=GRAPH, namespace="default")
    nodes = child(ir, "graph", "nodes")
    del nodes["gate"], nodes["approve"]
    return ir


@asynccontextmanager
async def serve(
    app: ASGIApp, listener: socket.socket, tls: TlsMaterial
) -> AsyncGenerator[StringIO]:
    server = ReadyServer(
        uvicorn.Config(
            app,
            log_config=None,
            access_log=True,
            interface="asgi3",
            http="h11",
            proxy_headers=False,
            ssl_certfile=str(tls.certificate),
            ssl_keyfile=str(tls.key),
        )
    )
    logger = logging.getLogger("uvicorn.access")
    output = StringIO()
    handler = logging.StreamHandler(output)
    level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    task = asyncio.create_task(server.serve(sockets=[listener]))
    try:
        await asyncio.wait_for(server.ready.wait(), BOUND)
        yield output
    finally:
        logger.removeHandler(handler)
        logger.setLevel(level)
        server.should_exit = True
        await asyncio.wait_for(task, BOUND)


async def grant(
    database: Database, directory: TeamDirectory, owner: str, namespace_id: str
) -> None:
    access = membership(namespace_id, viewer=True, editor=True, operator=True)
    async with database.transaction() as writer:
        await writer.execute(
            insert(directory.membership).values(
                owner_id=owner, **access.model_dump(), **Seeder(writer).stamps()
            )
        )


async def pair(browser: AsyncClient) -> tuple[TokenReceipt, TokenReceipt]:
    direct = mutation(browser)
    cli = await browser.post(TOKENS, headers=direct, json={"purpose": "cli"})
    mcp = await browser.post(TOKENS, headers=direct, json={"purpose": "mcp"})
    return TokenReceipt.model_validate_json(
        cli.content
    ), TokenReceipt.model_validate_json(mcp.content)


@pytest.mark.asyncio
async def test_direct_oidc_session_and_revocable_clients_over_https(
    database: Database,
    directory: TeamDirectory,
    api_capture: Capture,
    client: OidcClient,
    signer: RSAPrivateKey,
    preparer: DeploymentPreparer,
    tmp_path: Path,
) -> None:
    ledger = ConnectionLedger(database)
    scope, saved = await saved_result(database)
    reads: list[tuple[str, str]] = []

    async def read(namespace_id: str, run_id: str) -> RunResult:
        reads.append((namespace_id, run_id))
        return saved

    available = asyncio.Event()
    profile = TeamExecution(
        HARNESS, "local", "worker", "incarnation", "domain", available.is_set
    )
    owner = await person(database, directory)
    await grant(database, directory, owner, scope.namespace_id)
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
        app = create_application(
            team.authenticator,
            api_capture.diagnostics,
            clock,
            RequestIds(),
            replace(
                deployment_services(database, preparer, HARNESS), team_execution=profile
            ),
            run_events=RunEventRoute(database, clock),
            run_result=RunResultRoute(database, read),
            team=team,
        )
        async with (
            serve(app, listener, tls) as access,
            AsyncClient(
                base_url=origin,
                trust_env=False,
                verify=trust,
                headers={"Connection": "close"},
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
            cli, mcp = await pair(browser)
            common = {"KORA_URL": origin, "KORA_CA_BUNDLE": str(tls.authority)}
            env = common | {"KORA_NAMESPACE": "default", "KORA_TOKEN": cli.token}
            headers = {"authorization": "Bearer " + cli.token}
            personal = await browser.get(PATH, headers=authorization())
            deployment = await browser.post(
                BASE + "/versions", headers=headers, json=body(single_step(), GRAPH)
            )
            assert deployment.status_code == 201
            version = deployment.json()["graph_version_id"]
            session = await start(common | {"KORA_MCP_TOKEN": mcp.token}, "operating")

            async def tool(name: str, **arguments: str) -> JsonObject:
                response = await session.request(
                    "tools/call",
                    {
                        "name": "kora_" + name,
                        "arguments": {"namespace": "default", **arguments},
                    },
                )
                return child(response, "result", "structuredContent")

            try:
                cli_card = await kora(["launchable-graphs", GRAPH, "--json"], env)
                mcp_card = await tool("launchable_graphs", graph=GRAPH)
                cli_denied = await kora(["result", saved.run_id, "--json"], env)
                mcp_denied = await tool("result", run_id=saved.run_id)
                args = {
                    "graph": GRAPH,
                    "graph_version": version,
                    "idempotency_key": "bound",
                }
                trigger = [
                    "trigger",
                    GRAPH,
                    "--graph-version",
                    version,
                    "--idempotency-key",
                    "bound",
                    "--json",
                ]
                no_profile = await tool("trigger", **args)
                refused = await kora(trigger, env)
                available.set()
                no_account = await tool("trigger", **args)
                async with database.transaction() as writer:
                    graph_id = await writer.scalar(
                        select(graph.c.id).where(graph.c.name == GRAPH)
                    )
                    assert isinstance(graph_id, str)
                    await GraphAccounts().set_enabled(
                        writer, scope.namespace_id, graph_id, True, clock.now()
                    )
                started = await kora(trigger, env)
                replay = await tool("trigger", **args)
                async with database.transaction() as writer:
                    binding = (
                        (await writer.execute(select(run_account))).mappings().one()
                    )
                    actor = await writer.scalar(
                        select(event.c.actor).where(event.c.run_id == binding["run_id"])
                    )
                    await GraphAccounts().set_enabled(
                        writer, scope.namespace_id, graph_id, False, clock.now()
                    )
                no_replay = await tool("trigger", **args)
                async with database.transaction() as writer:
                    await writer.execute(
                        update(directory.membership)
                        .where(directory.membership.c.owner_id == owner)
                        .values(transcripts=True)
                    )
                cli_saved = await kora(["result", saved.run_id, "--json"], env)
                mcp_saved = await tool("result", run_id=saved.run_id)
                revoked = await browser.delete(
                    TOKENS + "/" + cli.token_id, headers=mutation(browser)
                )
                stale = await kora(["result", saved.run_id, "--json"], env)
                active = await tool("result", run_id=saved.run_id)
                async with database.transaction() as writer:
                    await writer.execute(
                        update(directory.membership)
                        .where(directory.membership.c.owner_id == owner)
                        .values(viewer=False)
                    )
                reduced = await tool("launchable_graphs", graph=GRAPH)
                revoked_mcp = await browser.delete(
                    TOKENS + "/" + mcp.token_id, headers=mutation(browser)
                )
                stale_mcp = await tool("result", run_id=saved.run_id)
            finally:
                status, stderr = await session.close()
    diagnostics = json.dumps(api_capture.finish())

    assert CALLBACK in access.getvalue()
    assert query["state"] not in access.getvalue()
    assert personal.status_code == 401
    assert status == cli_card.code == cli_saved.code == 0
    assert json.loads(cli_card.stdout) == mcp_card
    assert mcp_card["graph_version_id"] == version
    assert cli_denied.code == stale.code == 1
    assert json.loads(cli_denied.stdout)["error"]["code"] == "API005"
    assert refused.code == 1
    assert json.loads(refused.stdout)["error"]["code"] == "API005"
    assert started.code == 0
    assert json.loads(started.stdout) == replay
    assert replay["run_id"] == "run_" + binding["run_id"]
    assert binding["graph_id"] == graph_id
    assert binding["revision"] == 1
    assert actor == {"kind": "user", "owner": owner, "token_id": cli.token_id}
    for result in (mcp_denied, no_profile, no_account, no_replay, reduced):
        assert child(result, "error")["code"] == "API005"
        assert CANARY not in json.dumps(result)
    assert (
        json.loads(cli_saved.stdout)
        == mcp_saved
        == active
        == saved.model_dump(mode="json")
    )
    assert revoked.status_code == revoked_mcp.status_code == 204
    assert (
        json.loads(stale.stdout)["error"]["code"]
        == child(stale_mcp, "error")["code"]
        == "API009"
    )
    assert reads == [(scope.namespace_id, scope.run_id)] * 3
    assert ledger.outstanding == 0
    for value in (CODE, cli.token, mcp.token, CANARY):
        assert value not in diagnostics + access.getvalue()
        assert value.encode() not in stderr + cli_denied.stdout + stale.stdout
