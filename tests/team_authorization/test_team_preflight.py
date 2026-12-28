import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, replace

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncConnection
from starlette.types import Receive, Scope, Send

from kora.api.application import create_application
from kora.api.console_assets import ConsoleAssets
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.api.graph_services import GraphServices
from kora.api.team_routes import TeamRoutes
from kora.conformance.authentication import authentication_context
from kora.conformance.capture import Capture
from kora.db.connection import Database
from kora.db.tables import graph, namespace, team_membership, team_token
from kora.db.team_authentication import TeamDirectory
from kora.db.tokens import revoke_token
from kora.engine.custom_publishers import PublicationPlan
from kora.engine.graph_accounts import GraphAccounts
from kora.engine.team_execution import TeamExecution
from kora.engine.worker_registration import Registration, register_worker
from kora.ir.agent_workspace import RepositoryGrant
from kora.models.graphs import DeployResponse
from kora.models.preflight import AccountStatus, ExecutorEvidence
from kora.plugins.authentication.oidc_identity import OidcClient
from kora.protocols.publisher import Grant, PublicationIntent, PublisherCatalog
from kora.standalone.team_authentication import team_routes
from kora.standalone.team_server import TeamServerController, TeamWorkerBindingSettings
from tests.api.deployment_cases import preparer
from tests.api.scheduler_claim_support import service_identity
from tests.api.support import RequestIds, api_capture, deployment_services
from tests.api.test_console_sessions import ORIGIN
from tests.api.test_deploy_route import rows
from tests.api.test_graph_preflight import GRAPH, PATH, PUBLISH, report, submission
from tests.api.worker_support import registration
from tests.db.seed import Seeder
from tests.engine.graph_output_cases import child
from tests.engine.start_cases import start_rows
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.authentication.test_oidc import client, signer
from tests.team_authorization.test_team_browser import CALLBACK, person
from tests.team_authorization.test_team_clients import grant

__all__ = ["api_capture", "client", "preparer", "signer"]


@dataclass(frozen=True, repr=False)
class Team:
    services: GraphServices
    routes: TeamRoutes
    capture: Capture
    namespace_id: str
    clock: AuthorityClock
    authorization: str

    def http(self, execution: TeamExecution | None = None) -> httpx.AsyncClient:
        app = create_application(
            self.routes.authenticator,
            self.capture.diagnostics,
            self.clock,
            RequestIds(),
            replace(self.services, team_execution=execution),
            team=self.routes,
        )
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url=ORIGIN,
            headers={"Authorization": self.authorization},
            trust_env=False,
        )


@pytest_asyncio.fixture
async def offline_oidc() -> AsyncIterator[httpx.AsyncClient]:
    async def unused(scope: Scope, receive: Receive, send: Send) -> None:
        raise AssertionError("Pre-issued credentials must not contact OIDC.")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=unused), trust_env=False
    ) as client:
        yield client


@pytest_asyncio.fixture
async def team(
    database: Database,
    directory: TeamDirectory,
    preparer: DeploymentPreparer,
    api_capture: Capture,
    client: OidcClient,
    offline_oidc: httpx.AsyncClient,
) -> AsyncIterator[Team]:
    owner = await person(database, directory)
    async with database.transaction() as writer:
        namespace_id = await Seeder(writer).namespace()
    await grant(database, directory, owner, namespace_id)
    clock = AuthorityClock()
    routes = team_routes(
        ORIGIN,
        ConsoleAssets(b"doc", {}),
        database,
        clock,
        replace(client, redirect_uri=ORIGIN + CALLBACK),
        offline_oidc,
    )
    services = deployment_services(database, preparer, "codex")
    services = replace(services, selection=replace(services.selection, team_agent=True))
    context = replace(authentication_context(api_capture), clock=clock)
    token = await routes.issue(owner, "cli", context)
    try:
        yield Team(
            services,
            routes,
            api_capture,
            namespace_id,
            clock,
            "Bearer " + token.token,
        )
    finally:
        routes.console.sessions.close()
        routes.close()


@pytest.mark.asyncio
async def test_new_team_graph_requires_publication_even_for_an_editor(
    database: Database, team: Team
) -> None:
    async with database.transaction() as writer:
        await writer.execute(
            update(team_membership).values(viewer=False, operator=False)
        )
    before = await start_rows(database)
    payload = submission()

    async with team.http() as http:
        response = report(await http.post(PATH, json=payload))

    assert response.installation.valid
    assert not response.operator
    assert response.account is AccountStatus.REQUIRES_PUBLICATION
    assert response.executor is ExecutorEvidence.UNBOUND
    assert await rows(database) == (0, 0)
    assert await start_rows(database) == before


@pytest.mark.asyncio
async def test_unpublished_change_uses_the_current_account_without_releasing_it(
    database: Database, team: Team, accounts: GraphAccounts
) -> None:
    async with team.http() as http:
        published = await http.post(PUBLISH, json=submission())
        assert published.status_code == 201
        async with database.read_transaction() as reader:
            graph_id = await reader.scalar(
                select(graph.c.id).where(graph.c.name == GRAPH)
            )
        assert isinstance(graph_id, str)
        changed = submission()
        child(changed, "ir", "graph", "nodes", "triage", "config")["prompt"] = (
            "Inspect the failed assertion."
        )
        before = await start_rows(database)

        absent = report(await http.post(PATH, json=changed))
        async with database.transaction() as writer:
            await accounts.set_enabled(
                writer, team.namespace_id, graph_id, True, team.clock.now()
            )
        enabled = report(await http.post(PATH, json=changed))
        async with database.transaction() as writer:
            await accounts.set_enabled(
                writer, team.namespace_id, graph_id, False, team.clock.now()
            )
        disabled = report(await http.post(PATH, json=changed))

    assert absent.account is disabled.account is AccountStatus.UNAVAILABLE
    assert enabled.account is AccountStatus.ENABLED
    assert enabled.ir_digest != published.json()["ir_digest"]
    assert absent.ir_digest == enabled.ir_digest == disabled.ir_digest
    assert enabled.operator
    assert enabled.installation.valid
    assert enabled.executor is ExecutorEvidence.UNBOUND
    assert await rows(database) == (1, 1)
    assert await start_rows(database) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["operator", "editor", "token"])
async def test_current_authority_after_upload_and_before_the_next_body(
    database: Database, team: Team, role: str
) -> None:
    payload = json.dumps(submission()).encode()
    received = False

    async def change() -> AsyncIterator[bytes]:
        async with database.transaction() as writer:
            if role == "token":
                await writer.execute(
                    update(team_token).values(revoked_at=team.clock.now())
                )
            else:
                await writer.execute(update(team_membership).values({role: False}))
        yield payload

    async def next_body() -> AsyncIterator[bytes]:
        nonlocal received
        received = True
        yield payload

    async with team.http() as http:
        during = await http.post(PATH, content=change())
        later = await http.post(PATH, content=next_body())

    if role == "operator":
        assert not report(during).operator
        assert not report(later).operator
        assert received
    else:
        assert during.status_code == 403
        assert later.status_code == (403 if role == "editor" else 401)
        assert not received
    assert await rows(database) == (0, 0)
    assert not team.services.preparer.busy
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("local", [False, True])
async def test_registration_is_evidence_only_and_requires_live_worker_authority(
    database: Database, team: Team, local: bool
) -> None:
    policy = (RepositoryGrant("checkout", "a" * 40, False),) if local else ()
    selection = replace(
        team.services.selection, local_team=local, repository_grants=policy
    )
    team = replace(team, services=replace(team.services, selection=selection))
    identity = await service_identity(database, team.namespace_id)
    worker = registration(identity)
    binding = TeamWorkerBindingSettings(
        worker.name, worker.incarnation_id, worker.execution_domain_id, harness="codex"
    )
    controller = TeamServerController(database, team.namespace_id, binding, team.clock)
    controller.activate()
    execution = replace(
        controller.execution(), local_team=local, repository_grants=policy
    )
    payload = submission()

    async with team.http(execution) as http:
        unregistered = report(await http.post(PATH, json=payload))
        async with database.transaction() as writer:
            await register_worker(
                writer,
                Registration(
                    worker.name,
                    worker.incarnation_id,
                    worker.runtime,
                    worker.execution_domain_id,
                    worker.version,
                    worker.capacity,
                    worker.process,
                ),
                identity.principal,
                portable=False,
                now=team.clock.now(),
                event_id=team.services.identifiers.new(),
            )
        registered = report(await http.post(PATH, json=payload))
        async with team.http(
            replace(execution, recorded_profile="recorded")
        ) as recorded:
            replay = report(await recorded.post(PATH, json=payload))
        async with team.http(replace(execution, harness="pi")) as mismatched:
            mismatch = report(await mismatched.post(PATH, json=payload))
        async with team.http(replace(execution, local_team=not local)) as drift:
            wrong_mode = report(await drift.post(PATH, json=payload))
        grants = (RepositoryGrant("other", "b" * 40, True),)
        async with team.http(replace(execution, repository_grants=grants)) as stale:
            wrong_policy = report(await stale.post(PATH, json=payload))
        async with database.transaction() as writer:
            await revoke_token(writer, identity.principal.token_id)
        revoked = report(await http.post(PATH, json=payload))
        controller.drain()
        inactive = report(await http.post(PATH, json=payload))

    assert unregistered.executor is ExecutorEvidence.NOT_REGISTERED
    assert registered.executor is ExecutorEvidence.REGISTRATION_ONLY
    assert replay.executor is ExecutorEvidence.RECORDED_ONLY
    assert mismatch.executor is ExecutorEvidence.MISMATCH
    assert wrong_mode.executor is ExecutorEvidence.MISMATCH
    assert wrong_policy.executor is ExecutorEvidence.MISMATCH
    assert revoked.executor is ExecutorEvidence.AUTHORITY_UNAVAILABLE
    assert inactive.executor is ExecutorEvidence.INACTIVE
    for observation in (
        unregistered,
        registered,
        replay,
        mismatch,
        wrong_mode,
        wrong_policy,
        revoked,
        inactive,
    ):
        assert observation.installation.valid
        assert observation.operator
        assert observation.account is AccountStatus.REQUIRES_PUBLICATION
    assert await rows(database) == (0, 0)


@pytest.mark.asyncio
async def test_cancelling_worker_inspection_releases_snapshot_and_rechecks_policy(
    database: Database, team: Team
) -> None:
    entered = asyncio.Event()

    async def wait(connection: AsyncConnection, lock: bool) -> bool:
        assert not lock
        entered.set()
        await asyncio.Event().wait()
        return True

    execution = TeamExecution(
        "codex",
        "local",
        "worker",
        "incarnation",
        "domain",
        lambda: True,
        namespace_id=team.namespace_id,
        current_registration=wait,
    )
    payload = submission()

    async with team.http(execution) as http:
        async with asyncio.TaskGroup() as group:
            pending = group.create_task(http.post(PATH, json=payload))
            await asyncio.wait_for(entered.wait(), 5)
            pending.cancel()
        async with database.transaction() as writer:
            await writer.execute(
                update(namespace).values(policy={"require_protected_execution": True})
            )
        response = report(await http.post(PATH, json=payload))

    assert pending.cancelled()
    assert response.installation.valid
    assert response.executor is ExecutorEvidence.UNSUPPORTED_POLICY
    assert await rows(database) == (0, 0)
    assert not team.services.preparer.busy
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_editor_revoked_during_worker_check_cannot_receive_the_report(
    database: Database, team: Team
) -> None:
    entered = asyncio.Event()
    resume = asyncio.Event()

    async def pause(connection: AsyncConnection, lock: bool) -> bool:
        entered.set()
        await resume.wait()
        return False

    execution = TeamExecution(
        "codex",
        "local",
        "worker",
        "incarnation",
        "domain",
        lambda: True,
        namespace_id=team.namespace_id,
        current_registration=pause,
    )

    async with team.http(execution) as http, asyncio.TaskGroup() as group:
        pending = group.create_task(http.post(PATH, json=submission()))
        await asyncio.wait_for(entered.wait(), 5)
        async with database.transaction() as writer:
            await writer.execute(update(team_membership).values(editor=False))
        resume.set()

    assert pending.result().status_code == 403
    assert await rows(database) == (0, 0)
    assert database.units_in_flight() == 0


@pytest.mark.asyncio
async def test_preflight_and_deploy_refuse_an_unavailable_publisher(
    database: Database, team: Team, accounts: GraphAccounts
) -> None:
    body = submission()
    async with team.http() as http:
        response = await http.post(PUBLISH, json=body)
        deployed = DeployResponse.model_validate_json(response.content)
    async with database.transaction() as writer:
        graph_id = await writer.scalar(select(graph.c.id).where(graph.c.name == GRAPH))
        assert isinstance(graph_id, str)
        await accounts.set_enabled(
            writer, team.namespace_id, graph_id, True, team.clock.now()
        )
    destination = Grant(
        namespace_id=team.namespace_id,
        graph_id=graph_id,
        graph_version_id=deployed.graph_version_id.removeprefix("gv_"),
        step="triage",
        destination="telegram:report",
    )

    async def unused(run_id: str, node_id: str) -> tuple[PublicationIntent, bytes]:
        raise AssertionError

    plan = PublicationPlan(
        destination,
        deployed.deployment_digest,
        PublisherCatalog((), (destination,)),
        unused,
    )
    execution = TeamExecution(
        "codex",
        "local",
        "worker",
        "version",
        "domain",
        lambda: True,
        namespace_id=team.namespace_id,
        publication=plan,
    )

    async with team.http(execution) as http:
        preflight = await http.post(PATH, json=body)
        deploy = await http.post(PUBLISH, json=body)

    assert preflight.status_code == deploy.status_code == 403
    assert await rows(database) == (1, 1)
