from dataclasses import replace
from unittest.mock import create_autospec

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from httpx import AsyncClient
from sqlalchemy import select

from kora.api.application import create_application
from kora.api.console_assets import ConsoleAssets
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.api.worker_claims_route import WorkerClaimsRoute
from kora.client import KoraClient
from kora.client.errors import ApiError
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.tables import graph
from kora.db.team_authentication import TeamDirectory
from kora.engine.graph_accounts import GraphAccounts
from kora.engine.team_execution import TeamExecution
from kora.engine.worker_claim_poll import WorkerClaimPoll
from kora.models.graphs import DeployResponse
from kora.models.runs import AcceptedRun
from kora.plugins.authentication.oidc_identity import OidcClient
from kora.plugins.authentication.static_token import StaticTokenAuthenticator
from kora.standalone.team_authentication import team_routes
from tests.api.claim_support import BEARER, LIMITS
from tests.api.deployment_cases import HARNESS, preparer
from tests.api.scheduler_claim_support import (
    promote_and_admit_agent,
    scheduler_claim_setup,
)
from tests.api.support import RequestIds, api_capture, deployment_services, lifespan
from tests.api.test_console_sessions import ORIGIN
from tests.api.test_deploy_route import body
from tests.api.worker_support import CAPABILITIES
from tests.db.closing import ConnectionLedger
from tests.engine.attempt_admission_support import SELECTION
from tests.engine.claim_support import UNCERTAINTY, state
from tests.engine.test_http_trigger_admission import KEY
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
@pytest.mark.parametrize("before_first", [True, False])
async def test_team_request_through_scheduler_to_tool_free_claim(
    database: Database,
    directory: TeamDirectory,
    api_capture: Capture,
    client: OidcClient,
    signer: RSAPrivateKey,
    preparer: DeploymentPreparer,
    accounts: GraphAccounts,
    before_first: bool,
) -> None:
    ledger = ConnectionLedger(database)
    setup = await scheduler_claim_setup(
        database, preparer, api_capture, namespace="default"
    )
    namespace = setup.user.principal.namespaces[0].namespace_id
    owner = await person(database, directory)
    await grant(database, directory, owner, namespace)
    clock = setup.clock
    transport = create_autospec(AsyncClient, instance=True)
    team = team_routes(
        ORIGIN,
        ConsoleAssets(b"doc", {}),
        database,
        clock,
        replace(client, redirect_uri=ORIGIN + CALLBACK),
        transport,
    )
    registration = setup.registration
    execution = TeamExecution(
        HARNESS,
        registration.runtime,
        registration.name,
        registration.incarnation_id,
        registration.execution_domain_id,
        lambda: True,
    )
    services = replace(
        deployment_services(database, preparer, HARNESS), team_execution=execution
    )
    app = create_application(
        team.authenticator,
        api_capture.diagnostics,
        clock,
        RequestIds(),
        services,
        team=team,
    )
    poll = WorkerClaimPoll(
        database,
        {
            "local": replace(
                CAPABILITIES, default_stall_after=SELECTION.default_stall_after
            )
        },
        clock,
        LIMITS,
        UNCERTAINTY,
        identifiers=setup.processor.identifiers,
        team=execution,
    )
    worker_app = create_application(
        StaticTokenAuthenticator({}, database),
        api_capture.diagnostics,
        clock,
        RequestIds(),
        worker_claims=WorkerClaimsRoute(poll),
    )
    async with (
        lifespan(app),
        lifespan(worker_app),
        AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=ORIGIN, trust_env=False
        ) as browser,
        KoraClient("http://127.0.0.1", BEARER, asgi_app=setup.app) as ordinary,
        KoraClient("http://127.0.0.1", BEARER, asgi_app=worker_app) as worker,
    ):
        registered = await ordinary.register_worker(registration)
        query = sign_in_query(await browser.get(LOGIN))
        transport.send.return_value = httpx.Response(
            200, json=issued(signer, query["nonce"])
        )
        signed_in = await browser.get(
            CALLBACK, params={"state": query["state"], "code": CODE}
        )
        assert signed_in.status_code == 303
        cli, _ = await pair(browser)
        headers = {"authorization": "Bearer " + cli.token}
        response = await browser.post(
            BASE + "/versions", json=body(single_step(), GRAPH), headers=headers
        )
        deployed = DeployResponse.model_validate_json(response.content)
        async with database.transaction() as writer:
            graph_id = await writer.scalar(
                select(graph.c.id).where(graph.c.name == GRAPH)
            )
            assert isinstance(graph_id, str)
            await accounts.set_enabled(writer, namespace, graph_id, True, clock.now())
        started = await browser.post(
            BASE + "/runs",
            json={"params": {}, "graph_version": deployed.graph_version_id},
            headers=headers | {"idempotency-key": KEY},
        )
        accepted = AcceptedRun.model_validate_json(started.content)
        await promote_and_admit_agent(setup, accepted, deployed)
        clock.advance(1)
        worker_id = registered.worker_id

        assert registered.worker_id == registration.name
        if not before_first:
            issued_claim = await worker.claim_worker(worker_id, setup.request)
            replay = await worker.claim_worker(worker_id, setup.request)
            assert issued_claim.claim is not None
            assert issued_claim.claim.run_id == accepted.run_id.removeprefix("run_")
            assert issued_claim.claim.resolved_config["tool_policy"] == {"deny": ["*"]}
            assert not issued_claim.claim.secret_aliases
            assert replay == issued_claim
            with pytest.raises(ApiError) as ordinary_replay:
                await ordinary.claim_worker(worker_id, setup.request)
            assert ordinary_replay.value.code == "API008"
        async with database.transaction() as writer:
            await accounts.set_enabled(writer, namespace, graph_id, False, clock.now())
        before = await state(database)
        if before_first:
            denied = await worker.claim_worker(worker_id, setup.request)
            assert denied.claim is None
        else:
            with pytest.raises(ApiError) as rejected:
                await worker.claim_worker(worker_id, setup.request)
            assert rejected.value.code == "API008"
        after = await state(database)

    assert before["attempt_dispatcher"] == after["attempt_dispatcher"]
    assert before["attempt"] == after["attempt"]
    assert ledger.outstanding == 0
