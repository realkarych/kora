import asyncio
import json
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select

from kora.api.console_assets import ConsoleAssets
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.client import KoraClient
from kora.conformance.authentication import authentication_context
from kora.conformance.capture import Capture
from kora.db.tables import graph, run_account
from kora.db.team_authentication import TeamDirectory
from kora.models.graphs import DeployResponse
from kora.models.preflight import AccountStatus, ExecutorEvidence, PreflightResponse
from kora.models.runs import AcceptedRun
from kora.models.webhooks import WebhookResponse
from kora.models.worker_claims import WorkerClaimRequest
from kora.plugins.authentication.oidc_identity import OidcClient
from kora.standalone.team_authentication import team_routes
from kora.standalone.team_server import (
    TeamServerSettings,
    TeamWorkerBindingSettings,
    build_team_server_apps,
)
from kora.standalone.team_storage import TeamStorageSettings
from tests.api.deployment_cases import preparer
from tests.api.run_read_support import authorization
from tests.api.support import api_capture, lifespan, storage_dir
from tests.api.test_compare_matches import deploy_request
from tests.api.test_console_sessions import ORIGIN
from tests.api.test_webhooks import install, signed
from tests.cli.test_example_catalog import CHECKOUT
from tests.engine.start_cases import start_rows
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.authentication.test_oidc import ISSUER, SUBJECT, client, signer
from tests.team_authorization.test_team_browser import CALLBACK
from tests.team_authorization.test_team_preflight import offline_oidc
from tests.team_authorization.test_team_worker import TeamCase, case

__all__ = [
    "api_capture",
    "case",
    "client",
    "offline_oidc",
    "preparer",
    "signer",
    "storage_dir",
]

GRAPH = Path("examples/ci-decision/graph.py")
BASE = "/api/v1/namespaces/default/graphs/ci_decision"
BINDING = BASE + "/triggers/webhooks/checkout_ci"
HOOK = "/api/v1/hooks/default/ci_decision/checkout_ci"
DELIVERY = "checkout-61-2"


@pytest.mark.asyncio
async def test_team_ci_delivery_pins_one_diagnostic_claim(
    case: TeamCase,
    client: OidcClient,
    offline_oidc: httpx.AsyncClient,
    directory: TeamDirectory,
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
) -> None:
    service = case.service
    database, clock = service.database, service.clock
    assert isinstance(clock, AuthorityClock)
    async with database.read_snapshot() as reader:
        owner = await directory.owner(reader, ISSUER, SUBJECT)
    assert owner is not None
    team = team_routes(
        ORIGIN,
        ConsoleAssets(b"doc", {}),
        database,
        clock,
        replace(client, redirect_uri=ORIGIN + CALLBACK),
        offline_oidc,
    )
    context = replace(authentication_context(api_capture), clock=clock)
    operator = authorization((await team.issue(owner, "cli", context)).token)
    keys = storage_dir / "keys"
    keys.mkdir(mode=0o700)
    registration = case.runner.worker
    settings = TeamServerSettings(
        database=database.settings,
        namespace_name="default",
        storage=TeamStorageSettings(storage_dir),
        instance_admins=frozenset(),
        host="127.0.0.1",
        port=8480,
        origin=ORIGIN,
        tls_cert_file=storage_dir / "cert",
        tls_key_file=storage_dir / "key",
        worker_port=8481,
        worker_binding=TeamWorkerBindingSettings(
            registration.name,
            registration.incarnation_id,
            registration.execution_domain_id,
        ),
        webhook_secrets=keys,
    )
    apps = build_team_server_apps(
        settings,
        database,
        service.namespace_id,
        service.records.storage,
        clock,
        service.diagnostics,
        preparer,
        team=team,
    )
    assert apps.controller is not None
    assert apps.worker is not None
    assert apps.scheduler is not None
    source = await deploy_request(GRAPH)
    payload = json.dumps(CHECKOUT, separators=(",", ":")).encode()
    headers = signed(clock, payload, message=DELIVERY)
    query = WorkerClaimRequest(
        runtime=registration.runtime,
        incarnation_id=registration.incarnation_id,
        execution_domain_id=registration.execution_domain_id,
        claim_id=service.identifiers.new(),
        max=1,
    )
    apps.controller.activate()
    try:
        async with (
            lifespan(apps.primary),
            lifespan(apps.worker),
            KoraClient(
                "http://127.0.0.1", case.credential.token, asgi_app=apps.worker
            ) as worker,
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=apps.primary),
                base_url=ORIGIN,
                trust_env=False,
            ) as http,
        ):
            await worker.register_worker(registration)
            checked = await http.post(
                BASE + "/preflight",
                headers=operator,
                json=source.model_dump(mode="json"),
            )
            before = PreflightResponse.model_validate_json(checked.content)
            deployed = await http.post(
                BASE + "/versions",
                headers=operator,
                json=source.model_dump(mode="json"),
            )
            version = DeployResponse.model_validate_json(
                deployed.content
            ).graph_version_id
            async with database.read_snapshot() as reader:
                graph_id = await reader.scalar(
                    select(graph.c.id).where(graph.c.name == source.graph)
                )
            assert isinstance(graph_id, str)
            await case.enable(graph_id, True)
            rechecked = await http.post(
                BASE + "/preflight",
                headers=operator,
                json=source.model_dump(mode="json"),
            )
            after = PreflightResponse.model_validate_json(rechecked.content)
            binding = await http.put(BINDING, headers=operator)
            (entry,) = WebhookResponse.model_validate_json(binding.content).items
            install(keys, entry.binding_id)
            override = json.dumps({**CHECKOUT, "graph_version": version}).encode()
            await apps.scheduler.recover()

            stale = await http.post(
                HOOK,
                content=payload,
                headers=signed(clock, payload, message=DELIVERY, offset=-301),
            )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(
                    app=apps.primary, client=("192.0.2.1", 1234)
                ),
                base_url=ORIGIN,
                trust_env=False,
            ) as remote:
                off_host = await remote.post(HOOK, content=payload, headers=headers)
            refused = await http.post(
                HOOK,
                content=override,
                headers=signed(clock, override, message=DELIVERY),
            )
            first = await http.post(HOOK, content=payload, headers=headers)
            replay = await http.post(HOOK, content=payload, headers=headers)
            async with asyncio.timeout(30), asyncio.TaskGroup() as tasks:
                tasks.create_task(apps.scheduler.run())
                try:
                    claim = None
                    while claim is None:
                        claim = (
                            await worker.claim_worker(registration.name, query)
                        ).claim
                finally:
                    apps.scheduler.stop()
            await case.enable(graph_id, False)
            denied = await http.post(HOOK, content=payload, headers=headers)
            rows = await start_rows(database)
            async with database.read_snapshot() as reader:
                revision = await reader.scalar(
                    select(run_account.c.revision).where(
                        run_account.c.run_id == claim.run_id
                    )
                )
    finally:
        apps.controller.drain()
        team.console.sessions.close()
        team.close()

    assert before.installation.valid
    assert before.operator
    assert before.account is AccountStatus.REQUIRES_PUBLICATION
    assert before.executor is ExecutorEvidence.REGISTRATION_ONLY
    assert after == before.model_copy(update={"account": AccountStatus.ENABLED})
    assert after.ir_digest == deployed.json()["ir_digest"]
    assert stale.status_code == 401
    assert off_host.status_code == 403
    assert refused.status_code == 422
    assert first.status_code == 201
    accepted = AcceptedRun.model_validate_json(first.content)
    assert accepted.graph_version_id == version
    assert replay.status_code == 200
    assert AcceptedRun.model_validate_json(replay.content) == accepted
    assert denied.status_code == 403
    assert len(rows["run"]) == len(rows["receipt"]) == 1
    assert rows["receipt"][0]["auth_kind"] == "hmac"
    assert revision == 1
    assert "run_" + claim.run_id == accepted.run_id
    assert "gv_" + claim.execution_context.graph_version_id == version
    assert claim.node_path == "triage"
    assert claim.params == CHECKOUT
    assert not claim.secret_aliases
    assert not claim.resources
