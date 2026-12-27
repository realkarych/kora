import asyncio
import json
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from typing import Literal
from unittest.mock import create_autospec

import httpx
import pytest
import pytest_asyncio
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from httpx import AsyncClient
from sqlalchemy import func, insert, select, text, update

from kora.api.agent_execution import AgentExecutionRefused
from kora.api.console_assets import ConsoleAssets
from kora.api.exchange import ApiExchange
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.client.errors import ApiError
from kora.conformance.authentication import authentication_context
from kora.conformance.capture import Capture
from kora.conformance.harness import ConformanceSink, Trace
from kora.db.connection import Database, Dialect
from kora.db.tables import (
    api_token,
    artifact_version,
    attempt,
    graph,
    namespace,
    usage_record,
)
from kora.db.tables import run as runs
from kora.db.tables import worker as workers
from kora.db.team_authentication import TeamDirectory
from kora.engine.graph_accounts import GraphAccounts
from kora.engine.locks import Scope, ScopeKind, TransitionLocks
from kora.ir.graph_json import ObjectReader
from kora.ir.json import JsonObject, JsonValue
from kora.models.artifacts import ArtifactDetail, ArtifactPage
from kora.models.first_agent import (
    FirstAgentInstallation,
    FirstAgentProvider,
    prepare_personal_request,
)
from kora.models.graphs import DeployResponse
from kora.models.run_cost import RunCostTree
from kora.models.run_events import RunEventPage
from kora.models.run_list import RunListPage
from kora.models.run_result import RunResult
from kora.models.runs import AcceptedRun
from kora.models.workers import WorkerRegistration
from kora.plugins.authentication.oidc_identity import OidcClient
from kora.plugins.authentication.team_credentials import TeamCredentials
from kora.plugins.harness.codex.app_server_session import AppServerTurnSession
from kora.plugins.harness.codex.app_server_usage import ConfirmedUsage, TokenCounts
from kora.plugins.harness.codex.launch_configuration import CODEX_VERSION
from kora.plugins.harness.codex.terminal_result import project_terminal_result
from kora.plugins.harness.codex.usage_events import CodexUsageEvents, UsageStamp
from kora.plugins.harness.pi.staged import PI_SUITE_VERSION
from kora.protocols.evidence import (
    ClosureEvidence,
    DispatcherClosure,
    DispatcherQuiescence,
    EvidenceScope,
    NormalCompletionQuiescence,
)
from kora.protocols.first_agent import FirstAgentMismatch
from kora.protocols.harness import (
    DenialSample,
    SessionResult,
    UnconfirmedSample,
    UsageEvent,
)
from kora.protocols.history import GrantHistorySnapshot
from kora.protocols.identity import GrantBinding
from kora.runner.usage import UsageLedger
from kora.standalone._worker_credential import WorkerCredential
from kora.standalone.team_authentication import team_routes
from kora.standalone.team_service import TeamService
from kora.standalone.team_worker import (
    CancelledTurn,
    DispatchCancelled,
    TeamTurn,
    TeamWorker,
)
from tests.api.claim_support import BEARER
from tests.api.deployment_cases import preparer
from tests.api.run_read_support import authorization
from tests.api.scheduler_claim_support import service_identity
from tests.api.support import api_capture, lifespan, storage_dir
from tests.api.test_console_sessions import ORIGIN
from tests.api.test_graph_default import pause_default_change
from tests.api.worker_cancellation import CancelAtHeartbeat
from tests.api.worker_support import registration
from tests.db.closing import ConnectionLedger, until
from tests.db.seed import START, Seeder
from tests.db.test_graph_physical_lifetime import wait_for_postgres_lock
from tests.engine.graph_output_cases import child
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.authentication.team import membership
from tests.plugins.authentication.test_oidc import SUBJECT, client, issued, signer
from tests.plugins.harness.codex.test_app_server_errors import CANARY, detail
from tests.plugins.harness.codex.test_app_server_output import (
    item,
    terminal_frame,
    terminal_params,
)
from tests.plugins.harness.codex.test_app_server_turn import THREAD, completed, started
from tests.plugins.harness.codex.wire_fixture import wire
from tests.team_authorization.test_team_browser import (
    CALLBACK,
    CODE,
    LOGIN,
    person,
    sign_in_query,
)
from tests.team_authorization.test_team_clients import grant, pair

__all__ = ["api_capture", "storage_dir", "preparer", "signer", "client"]
BASE = "/api/v1/namespaces/default/graphs/feedback"
PARAMS = {"M1": "late", "M2": "refund", "M3": "lost", "M4": "charge"}
ANSWER = {"M1": "delivery", "M2": "billing", "M3": "delivery", "M4": "billing"}


@dataclass
class RecordedSupervisor:
    worker: WorkerRegistration
    installation: FirstAgentInstallation
    answer: Mapping[str, JsonValue]
    active: bool = True
    turns: int = 0
    before_turn: Callable[[], Awaitable[None]] | None = None
    after_turn: Callable[[], Awaitable[None]] | None = None
    scope: EvidenceScope = EvidenceScope.LEADER_GROUP_ENV_SWEEP
    personal: bool = False
    registry: Path | None = None
    error_code: str | None = None
    expected_params: Mapping[str, JsonValue] = field(default_factory=lambda: PARAMS)

    def confirmed(
        self, installation: FirstAgentInstallation, registration: WorkerRegistration
    ) -> bool:
        return (
            self.active
            and self.worker == registration
            and self.installation == installation
        )

    def closure(
        self, grant: GrantBinding, history: GrantHistorySnapshot
    ) -> ClosureEvidence:
        return ClosureEvidence(
            runtime=NormalCompletionQuiescence(
                kind="normal_completion",
                attempt_id=history.attempt_id,
                execution_domain_id=grant.execution_domain_id,
                record_ref="recorded",
                observed_at=START,
                scope=self.scope,
            ),
            dispatchers=(
                DispatcherClosure(
                    quiescence=DispatcherQuiescence(
                        attempt_id=history.attempt_id,
                        execution_domain_id=grant.execution_domain_id,
                        dispatcher_id=grant.dispatcher_id,
                        worker_incarnation_id=grant.incarnation_id,
                        lease_generation=grant.lease_epoch,
                        closed_at=START,
                        evidence_ref="recorded",
                    ),
                    provenance="registry_acknowledgement",
                    process=None,
                ),
            ),
            publication=None,
        )

    async def run(
        self,
        payload: bytes,
        grant: GrantBinding,
        history: GrantHistorySnapshot,
        *,
        deadline: float,
        stop: asyncio.Event,
        authorize: Callable[[], Awaitable[None]],
    ) -> TeamTurn | CancelledTurn:
        if self.before_turn is not None:
            await self.before_turn()
        try:
            await authorize()
        except DispatchCancelled:
            return CancelledTurn(self.closure(grant, history))
        self.turns += 1
        request = ObjectReader(payload.decode(), allow_whitespace=True).object()
        config = request["config"]
        rendered = request["rendered"]
        assert isinstance(config, dict)
        assert isinstance(rendered, dict)
        prompt = rendered["prompt"]
        assert isinstance(prompt, str)
        assert (
            json.loads(prompt.split("Input data (JSON)\n")[1]) == self.expected_params
        )
        version = self.installation.harness.implementation_version
        harness = "pi" if version == PI_SUITE_VERSION else "codex"
        assert config["harness"] == harness
        assert config["tool_policy"] == {"deny": ["*"]}
        assert request["secret_aliases"] == {}
        assert request["resources"] == []
        schema = config["output_schema"]
        assert isinstance(schema, dict)
        async with wire() as connection:
            session = AppServerTurnSession(THREAD, max_messages=2, max_tools=16)
            operation = connection.start(
                session.run(
                    connection.rpc,
                    prompt=prompt,
                    output_schema=dict(schema),
                    deadline=deadline,
                    stop=stop,
                )
            )
            sent = await connection.peer_reader.readline()
            assert b"turn/start" in sent
            await connection.send(
                started(),
                completed(status="failed", error=detail(self.error_code))
                if self.error_code is not None
                else terminal_frame(terminal_params([item(json.dumps(self.answer))])),
            )
            await operation
            terminal = project_terminal_result(
                session.snapshot(), thread_id=THREAD, output_required=True
            )
        assert terminal is not None
        sink = ConformanceSink(None, Trace())
        events = CodexUsageEvents(
            sink,
            message_id="turn",
            next_stamp=lambda: UsageStamp("observed", 1),
            model="fixture",
        )
        events.observe(ConfirmedUsage(TokenCounts(100, 20, 30, 10, 4), START, False))
        event = sink.events[0]
        assert isinstance(event, UsageEvent)
        ledger = UsageLedger()
        ledger.observe(event.data)
        result = SessionResult(
            harness=harness,
            installed_version=version,
            session_id=None,
            billing_class="subscription" if self.personal else "api_key",
            stop_reason="failed" if self.error_code is not None else "completed",
            terminal_reason="completed"
            if harness == "pi"
            else terminal.data.terminal_reason,
            api_error_status=terminal.http_status,
            error_class=terminal.failure_class,
            error_summary=None,
            output=terminal.output,
            output_diagnostic=terminal.output_diagnostic,
            usage=ledger.rows(),
            usage_coverage=ledger.coverage(result_seen=True),
            turns=1,
            denials=DenialSample(items=(), total=0),
            denials_complete=True,
            unconfirmed_calls=UnconfirmedSample(items=(), total=0),
            policy_bypass=False,
        )
        closure = self.closure(grant, history)
        if self.after_turn is not None:
            await self.after_turn()
        return TeamTurn(
            "sha256:" + sha256(payload).hexdigest(), "fixture", result, closure
        )


@dataclass(frozen=True, slots=True)
class TeamCase:
    service: TeamService
    credential: WorkerCredential
    runner: RecordedSupervisor
    routes: Callable[[TeamService], Awaitable[ApiExchange]]
    login: Callable[[AsyncClient, str], Awaitable[dict[str, str]]]
    colleague: str
    ir: JsonObject

    @asynccontextmanager
    async def open(self) -> AsyncGenerator[tuple[TeamWorker, AsyncClient]]:
        async with self.service.worker(
            self.credential, self.runner.installation, self.runner.worker, self.runner
        ) as worker:
            app = await self.routes(self.service)
            async with (
                lifespan(app),
                AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url=ORIGIN,
                    trust_env=False,
                ) as browser,
            ):
                yield worker, browser

    async def publish(
        self, browser: AsyncClient, headers: dict[str, str]
    ) -> tuple[str, str]:
        deployed = await browser.post(
            BASE + "/versions",
            json={"graph": "feedback", "ir": self.ir, "resources": []},
            headers=headers,
        )
        assert deployed.status_code == 201, deployed.text
        version = DeployResponse.model_validate_json(deployed.content).graph_version_id
        namespace = self.service.namespace_id
        async with self.service.database.transaction() as writer:
            graph_id = await writer.scalar(
                select(graph.c.id).where(graph.c.namespace_id == namespace)
            )
            assert isinstance(graph_id, str)
        await self.enable(graph_id, True)
        return graph_id, version

    async def enable(self, graph_id: str, enabled: bool) -> None:
        async with self.service.database.transaction() as writer:
            await GraphAccounts().set_enabled(
                writer,
                self.service.namespace_id,
                graph_id,
                enabled,
                self.service.clock.now(),
            )

    async def start(
        self,
        browser: AsyncClient,
        headers: dict[str, str],
        version: str,
        *,
        key: str = "fixture",
    ) -> str:
        response = await browser.post(
            BASE + "/runs",
            json={"params": PARAMS, "graph_version": version},
            headers=headers | {"idempotency-key": key},
        )
        assert response.status_code == 201, response.text
        return AcceptedRun.model_validate_json(response.content).run_id


@pytest_asyncio.fixture
async def case(
    team_harness: Literal["codex", "pi"],
    compiled_feedback_graph: bytes,
    database: Database,
    directory: TeamDirectory,
    storage_dir: Path,
    api_capture: Capture,
    preparer: DeploymentPreparer,
    signer: RSAPrivateKey,
    client: OidcClient,
) -> AsyncGenerator[TeamCase]:
    ledger = ConnectionLedger(database)
    clock = AuthorityClock()
    async with database.transaction() as writer:
        seed = Seeder(writer)
        namespace = await seed.namespace()
        foreign = await seed.namespace("another")
    operator = await person(database, directory)
    await grant(database, directory, operator, namespace)
    await grant(database, directory, operator, foreign)
    colleague = await person(database, directory, "colleague")
    stranger = await person(database, directory, "stranger")
    async with database.transaction() as writer:
        for owner, team in ((colleague, namespace), (stranger, foreign)):
            access = membership(team, viewer=True, transcripts=True)
            await writer.execute(
                insert(directory.membership).values(
                    owner_id=owner, **access.model_dump(), **Seeder(writer).stamps()
                )
            )
    identity = await service_identity(database, namespace)
    credential = WorkerCredential(identity.principal, BEARER)
    registered = registration(identity)
    root = storage_dir / "store"
    service = TeamService(
        database, namespace, root, clock, api_capture.diagnostics, harness=team_harness
    )
    ids = service.identifiers

    def provider(version: str) -> FirstAgentProvider:
        return FirstAgentProvider(
            selection_id=ids.new(), selection_revision=1, implementation_version=version
        )

    installation = FirstAgentInstallation(
        execution_domain_id=registered.execution_domain_id,
        runtime=provider("local"),
        vcs=provider("git"),
        harness=provider(PI_SUITE_VERSION if team_harness == "pi" else CODEX_VERSION),
    )
    runner = RecordedSupervisor(
        registered, installation, ANSWER, registry=storage_dir / "registry"
    )
    ir = ObjectReader(compiled_feedback_graph.decode(), allow_whitespace=True).object()
    child(ir, "graph", "nodes", "triage", "config")["harness"] = team_harness
    transport = create_autospec(AsyncClient, instance=True)

    async def login(browser: AsyncClient, subject: str) -> dict[str, str]:
        query = sign_in_query(await browser.get(LOGIN))
        transport.send.return_value = httpx.Response(
            200, json=issued(signer, query["nonce"], {"sub": subject})
        )
        response = await browser.get(
            CALLBACK, params={"state": query["state"], "code": CODE}
        )
        assert response.status_code == 303
        token, _ = await pair(browser)
        return {"authorization": "Bearer " + token.token}

    oidc = replace(client, redirect_uri=ORIGIN + CALLBACK)
    assets = ConsoleAssets(b"doc", {})

    async def routes(instance: TeamService) -> ApiExchange:
        team = team_routes(ORIGIN, assets, instance.database, clock, oidc, transport)
        return await instance.application(preparer, team)

    yield TeamCase(service, credential, runner, routes, login, colleague, dict(ir))

    assert service.execution is None
    assert ledger.outstanding == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("team_harness", ["codex", "pi"])
async def test_team_worker_runs_and_reopens_saved_result(
    case: TeamCase,
    directory: TeamDirectory,
    storage_dir: Path,
    api_capture: Capture,
) -> None:
    service = case.service
    base = "/api/v1/namespaces/default"
    async with case.open() as (worker, browser):
        operator = await case.login(browser, SUBJECT)
        viewer = await case.login(browser, "colleague")
        other = await case.login(browser, "stranger")
        _, version = await case.publish(browser, operator)
        run = await case.start(browser, operator, version)
        run_path = f"{base}/runs/{run}"
        path = run_path + "/result"

        async with asyncio.timeout(30):
            await worker.run_once()
        saved = await browser.get(path, headers=viewer)
        denied = await browser.get(path, headers=other)
        limited = await browser.get(path, headers=operator)

        assert saved.status_code == 200, saved.text
        result = RunResult.model_validate_json(saved.content)
        assert result.run_id == run
        assert result.graph_version_id == version
        assert result.output == ANSWER
        assert len(result.usage) == 1
        assert result.usage[0].billing_class == "api_key"
        assert result.usage[0].output_tokens == 10
        assert denied.status_code == 404
        assert denied.json()["error"]["code"] == "API001"
        assert limited.status_code == 403

    roles = directory.membership
    colleague = update(roles).where(
        roles.c.owner_id == case.colleague,
        roles.c.namespace_id == service.namespace_id,
    )

    async def set_transcripts(enabled: bool) -> None:
        async with database.transaction() as writer:
            await writer.execute(colleague.values(transcripts=enabled))

    database = Database(service.database.settings)
    try:
        restarted = TeamService(
            database,
            service.namespace_id,
            storage_dir / "store",
            service.clock,
            service.diagnostics,
            harness=service.harness,
        )
        app = await case.routes(restarted)
        async with (
            lifespan(app),
            AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url=ORIGIN, trust_env=False
            ) as browser,
        ):
            reopened = await browser.get(path, headers=viewer)
            unavailable = await browser.post(
                BASE + "/runs",
                json={"params": PARAMS, "graph_version": version},
                headers=operator | {"idempotency-key": "restart"},
            )
            await set_transcripts(False)
            revoked = await browser.get(path, headers=viewer)
            await set_transcripts(True)

            history = await browser.get(base + "/runs", headers=viewer)
            (original,) = RunListPage.model_validate_json(history.content).items
            assert original.run_id == run
            assert original.graph_version_id == version
            assert original.finished_at is not None
            cutoff = original.finished_at + timedelta(days=30)
            clock = service.clock
            assert isinstance(clock, AuthorityClock)
            clock.moment = cutoff - timedelta(microseconds=1)
            credentials = TeamCredentials(database, directory)
            ctx = replace(authentication_context(api_capture), clock=clock)
            token = await credentials.issue(case.colleague, "cli", ctx)
            fresh = authorization(token.value)
            page = await browser.get(run_path + "/artifacts", headers=fresh)
            artifacts = ArtifactPage.model_validate_json(page.content).items
            (summary,) = (item for item in artifacts if item.output_name == "summary")
            artifact = f"{base}/artifacts/{summary.id}"

            early = await browser.get(path, headers=fresh)
            preview = await browser.get(artifact, headers=fresh)
            cost = await browser.get(run_path + "/cost", headers=fresh)
            clock.moment = cutoff
            await set_transcripts(False)
            forbidden = await browser.get(path, headers=fresh)
            await set_transcripts(True)
            expired = await browser.get(path, headers=fresh)
            detail = await browser.get(artifact, headers=fresh)
            retained = await browser.get(run_path + "/cost", headers=fresh)
            current = await browser.get(base + "/runs", headers=fresh)
    finally:
        await database.close()

    assert reopened.content == saved.content
    assert unavailable.status_code == revoked.status_code == 403
    assert case.runner.turns == 1
    assert early.status_code == preview.status_code == 200
    assert early.content == saved.content
    visible = ArtifactDetail.model_validate_json(preview.content)
    assert visible.run_id == run
    assert visible.attempt_id == result.attempt_id
    assert visible.type_name == "StructuredOutput"
    assert visible.payload_state == "present"
    assert visible.preview_source == "inline"
    assert visible.preview == ANSWER
    assert forbidden.status_code == 403
    assert forbidden.json()["error"]["code"] == "API005"
    assert expired.status_code == 404
    assert expired.json()["error"]["code"] == "API001"
    assert detail.status_code == 200
    assert detail.json() == visible.model_dump(mode="json") | {
        "payload_state": "expired",
        "preview": None,
        "preview_source": None,
    }
    assert cost.status_code == retained.status_code == 200
    before = RunCostTree.model_validate_json(cost.content)
    after = RunCostTree.model_validate_json(retained.content)
    assert before.run_id == after.run_id == run
    assert before.token_totals.output_tokens == result.usage[0].output_tokens
    assert after.token_totals == before.token_totals
    assert after.cost == before.cost.model_copy(update={"as_of": cutoff})
    (node,) = after.nodes
    (charge,) = node.attempts
    assert charge.attempt_id == result.attempt_id
    assert current.status_code == 200
    assert RunListPage.model_validate_json(current.content).items == (original,)


@pytest.mark.asyncio
async def test_revoked_claim_cannot_be_sealed_or_sent_to_a_personal_worker(
    case: TeamCase,
) -> None:
    async with case.open() as (worker, browser):
        operator = await case.login(browser, SUBJECT)
        graph_id, version = await case.publish(browser, operator)
        await case.start(browser, operator, version)
        async with asyncio.timeout(30):
            claim = await worker.next_claim()

        with pytest.raises(FirstAgentMismatch):
            prepare_personal_request(claim, worker.installation, version=CODEX_VERSION)
        await case.enable(graph_id, False)
        await case.enable(graph_id, True)
        with pytest.raises(ApiError) as rejected:
            await worker.execute(claim)
        async with case.service.database.read_transaction() as reader:
            sealed = await reader.scalar(select(attempt.c.execution_request))

        assert rejected.value.status == 409
        assert sealed is None
        assert case.runner.turns == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["revoked", "schema", "subscription", "closure"])
@pytest.mark.parametrize("team_harness", ["codex", "pi"])
async def test_untrusted_or_revoked_results_are_never_published(
    case: TeamCase, fault: str
) -> None:
    async with case.open() as (worker, browser):
        operator = await case.login(browser, SUBJECT)
        viewer = await case.login(browser, "colleague")
        graph_id, version = await case.publish(browser, operator)
        run = await case.start(browser, operator, version)

        async def revoke() -> None:
            await case.enable(graph_id, False)

        if fault == "revoked":
            case.runner.after_turn = revoke
        elif fault == "schema":
            case.runner.answer = {**ANSWER, "M1": "unsupported"}
        elif fault == "subscription":
            case.runner.personal = True
        elif fault == "closure":
            case.runner.scope = EvidenceScope.LEADER_GROUP
        uncertain = fault in ("closure", "subscription")

        async with asyncio.timeout(30):
            if uncertain:
                with pytest.raises(AgentExecutionRefused):
                    await worker.run_once()
            else:
                await worker.run_once()
        result = await browser.get(
            f"/api/v1/namespaces/default/runs/{run}/result", headers=viewer
        )
        async with case.service.database.read_transaction() as reader:
            status = await reader.scalar(select(attempt.c.status))
            count = await reader.scalar(
                select(func.count()).select_from(artifact_version)
            )
            usage = await reader.scalar(select(func.count()).select_from(usage_record))

        assert result.status_code == 409
        assert result.json()["error"]["code"] == "API002"
        assert count == 0
        assert case.runner.turns == 1
        assert status == ("claimed" if uncertain else "failed")
        assert usage == (0 if uncertain else 1)


@pytest.mark.asyncio
async def test_stopped_and_superseded_workers_cannot_authorize_a_start(
    case: TeamCase,
) -> None:
    async with case.open() as (worker, browser):
        operator = await case.login(browser, SUBJECT)
        _, version = await case.publish(browser, operator)
        body = {"params": PARAMS, "graph_version": version}
        headers = operator | {"idempotency-key": "unavailable"}
        replacement = worker.registration.model_copy(
            update={
                "incarnation_id": "replacement",
                "process": worker.registration.process.model_copy(update={"pid": 2345}),
            }
        )

        case.runner.active = False
        stopped = await browser.post(BASE + "/runs", json=body, headers=headers)
        case.runner.active = True
        await worker.client.register_worker(replacement)
        superseded = await browser.post(BASE + "/runs", json=body, headers=headers)

        assert stopped.status_code == superseded.status_code == 403
        assert case.runner.turns == 0
    with pytest.raises(AgentExecutionRefused):
        async with case.open():
            pytest.fail("A superseded registration was reactivated.")


@pytest.mark.asyncio
async def test_team_service_rejects_a_foreign_grant_and_a_personal_database(
    case: TeamCase,
) -> None:
    service = case.service
    principal = case.credential.principal
    foreign = principal.namespaces[0].model_copy(
        update={"namespace_id": service.identifiers.new()}
    )
    wrong = replace(
        case,
        credential=replace(
            case.credential,
            principal=principal.model_copy(update={"namespaces": (foreign,)}),
        ),
    )

    with pytest.raises(AgentExecutionRefused):
        async with wrong.open():
            pytest.fail("A foreign worker was admitted.")
    async with service.database.transaction() as writer:
        await Seeder(writer).token("a" * 64)
    with pytest.raises(AgentExecutionRefused):
        await case.routes(service)
    with pytest.raises(AgentExecutionRefused):
        async with case.open():
            pytest.fail("A personal installation was admitted.")

    assert case.runner.turns == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "timing",
    [
        "before_launch",
        "before_seal",
        "before_dispatch",
        "before_heartbeat",
        "after_heartbeat",
    ],
)
@pytest.mark.parametrize("team_harness", ["codex", "pi"])
async def test_operator_cancel_keeps_usage_and_waits_for_worker_closure(
    case: TeamCase, timing: str
) -> None:
    database = case.service.database
    async with case.open() as (worker, browser):
        operator = await case.login(browser, SUBJECT)
        _, version = await case.publish(browser, operator)
        run_id = await case.start(browser, operator, version)
        path = f"/api/v1/namespaces/default/runs/{run_id}/cancel"
        receipts: list[str] = []
        states: list[str] = []

        async def cancel() -> None:
            page = await browser.get(path + "-preview", headers=operator)
            response = await browser.post(
                path, headers=operator, json={"revision": page.json()["revision"]}
            )
            receipts.append(response.json()["status"])
            async with database.read_transaction() as reader:
                states.append(str(await reader.scalar(select(attempt.c.status))))

        if timing in ("before_seal", "after_heartbeat"):
            worker = replace(
                worker,
                client=CancelAtHeartbeat(
                    worker.client,
                    cancel,
                    "before_seal" if timing == "before_seal" else "after_closure",
                ),
            )
        elif timing == "before_dispatch":
            case.runner.before_turn = cancel
        elif timing == "before_heartbeat":
            case.runner.after_turn = cancel

        async with asyncio.timeout(30):
            claim = await worker.next_claim()
            if timing == "before_launch":
                await cancel()
            await worker.execute(claim)
        case.runner.after_turn = None
        case.runner.before_turn = None
        retired = (
            worker.channel.claim,
            worker.channel.descriptor,
            worker.channel.delivery,
            worker.channel.report,
        )
        after = await browser.get(path + "-preview", headers=operator)
        async with database.read_transaction() as reader:
            state, dispatcher_open, request, recovery = (
                await reader.execute(
                    select(
                        attempt.c.status,
                        attempt.c.current_dispatcher_open,
                        attempt.c.execution_request,
                        attempt.c.recovery,
                    )
                )
            ).one()
            publications = await reader.scalar(
                select(func.count()).select_from(artifact_version)
            )
            usage = await reader.scalar(select(func.count()).select_from(usage_record))

        next_run = await case.start(browser, operator, version, key="second")
        async with asyncio.timeout(30):
            await worker.run_once()
        async with database.read_transaction() as reader:
            second = await reader.scalar(
                select(runs.c.status).where(runs.c.id == next_run[4:])
            )

        assert receipts == [
            "cancelled" if timing == "after_heartbeat" else "cancellation_requested"
        ]
        assert states == ["cancelled" if timing == "after_heartbeat" else "claimed"]
        assert state == after.json()["run_status"] == "cancelled"
        assert after.json()["outstanding_attempts"] == 0
        assert dispatcher_open is False
        if timing in ("before_launch", "before_seal"):
            assert request is None
            assert recovery["worker"]["termination"]["scope"] == "no_runner_started"
        else:
            assert request is not None
            assert recovery["worker"]["normal_completion"]["scope"] == case.runner.scope
            assert recovery["worker"]["termination"] is None
        assert usage == int(timing in ("before_heartbeat", "after_heartbeat"))
        assert publications == 0
        assert retired == (None, None, None, None)
        assert second == "succeeded"
        assert case.runner.turns == 1 + int(
            timing in ("before_heartbeat", "after_heartbeat")
        )
        assert not worker.stop.is_set()


@pytest.mark.asyncio
async def test_team_start_waits_for_capacity_before_pinning_the_worker(
    case: TeamCase,
) -> None:
    database = case.service.database
    ready = asyncio.Event()
    resume = asyncio.Event()
    async with case.open() as (worker, browser):
        operator = await case.login(browser, SUBJECT)
        _, version = await case.publish(browser, operator)
        run_id = await case.start(browser, operator, version)
        path = f"/api/v1/namespaces/default/runs/{run_id}/cancel"
        claim = await worker.next_claim()

        async def cancel() -> None:
            page = await browser.get(path + "-preview", headers=operator)
            response = await browser.post(
                path, headers=operator, json={"revision": page.json()["revision"]}
            )
            response.raise_for_status()
            ready.set()
            await resume.wait()

        worker = replace(
            worker, client=CancelAtHeartbeat(worker.client, cancel, "before_closure")
        )
        blocked = text(
            "SELECT count(DISTINCT pid) >= :expected FROM pg_locks "
            "WHERE NOT granted AND locktype = 'advisory' AND classid = :scope "
            "AND pg_backend_pid() = ANY(pg_blocking_pids(pid))"
        )

        async with asyncio.timeout(30), asyncio.TaskGroup() as tasks:
            tasks.create_task(worker.execute(claim))
            await ready.wait()
            async with database.transaction() as writer:
                locks = TransitionLocks(writer)
                await locks.acquire_run(case.service.identifiers.new())
                await locks.acquire_scopes((Scope(ScopeKind.GLOBAL),))
                second = tasks.create_task(
                    case.start(browser, operator, version, key="concurrent")
                )

                async def wait_for_capacity_waiters(expected: int) -> None:
                    if database.dialect is Dialect.POSTGRESQL:
                        while not await writer.scalar(
                            blocked,
                            {"expected": expected, "scope": int(ScopeKind.GLOBAL)},
                        ):
                            pass
                    else:
                        await until(lambda: database.units_in_flight() >= expected + 1)

                await wait_for_capacity_waiters(1)
                resume.set()
                await wait_for_capacity_waiters(2)
                writable = await writer.scalar(
                    select(workers.c.id)
                    .where(workers.c.id == worker.registration.name)
                    .with_for_update(skip_locked=True)
                )
        async with asyncio.timeout(30):
            await worker.run_once()
        async with database.read_transaction() as reader:
            original = (
                await reader.execute(
                    select(attempt.c.status, attempt.c.current_dispatcher_open).where(
                        attempt.c.id == claim.attempt_id
                    )
                )
            ).one()
            following = await reader.scalar(
                select(runs.c.status).where(runs.c.id == second.result()[4:])
            )

        assert writable == worker.registration.name
        assert original == ("cancelled", False)
        assert following == "succeeded"
        assert not worker.stop.is_set()


@pytest.mark.asyncio
async def test_cancelled_turn_drops_the_profile_and_keeps_unverified_work_charged(
    case: TeamCase,
) -> None:
    observed = asyncio.Event()

    async def block() -> None:
        observed.set()
        await asyncio.Future[None]()

    async def execute() -> None:
        async with case.open() as (worker, browser):
            operator = await case.login(browser, SUBJECT)
            _, version = await case.publish(browser, operator)
            await case.start(browser, operator, version)
            await worker.run_once()

    case.runner.after_turn = block

    async with asyncio.timeout(30), asyncio.TaskGroup() as tasks:
        task = tasks.create_task(execute())
        await observed.wait()
        task.cancel()
    async with case.service.database.read_transaction() as reader:
        state = (
            await reader.execute(
                select(attempt.c.status, attempt.c.current_dispatcher_open)
            )
        ).one()
        count = await reader.scalar(select(func.count()).select_from(artifact_version))

    assert state == ("claimed", True)
    assert count == 0
    assert task.cancelled()
    assert case.service.execution is None


@pytest.mark.asyncio
async def test_only_the_registered_namespace_and_tool_free_graph_can_start(
    case: TeamCase,
) -> None:
    service = case.service
    async with case.open() as (_, browser):
        operator = await case.login(browser, SUBJECT)
        _, version = await case.publish(browser, operator)
        foreign = deepcopy(case.ir)
        child(foreign, "graph")["namespace"] = "another"
        other = BASE.replace("/default/", "/another/")
        deployed = await browser.post(
            other + "/versions",
            json={"graph": "feedback", "ir": foreign, "resources": []},
            headers=operator,
        )
        foreign_version = DeployResponse.model_validate_json(
            deployed.content
        ).graph_version_id
        async with service.database.transaction() as writer:
            other_ns = await writer.scalar(
                select(namespace.c.id).where(namespace.c.name == "another")
            )
            foreign_graph = await writer.scalar(
                select(graph.c.id).where(graph.c.namespace_id == other_ns)
            )
            assert isinstance(other_ns, str)
            assert isinstance(foreign_graph, str)
            await GraphAccounts().set_enabled(
                writer, other_ns, foreign_graph, True, service.clock.now()
            )
        extra = deepcopy(case.ir)
        child(extra, "graph", "nodes", "triage", "config")["tool_policy"] = {
            "allow": ["*"]
        }
        headers = operator | {"idempotency-key": "attempt"}

        refused = await browser.post(
            other + "/runs",
            json={"params": PARAMS, "graph_version": foreign_version},
            headers=headers,
        )
        tools = await browser.post(
            BASE + "/versions",
            json={"graph": "feedback", "ir": extra, "resources": []},
            headers=operator,
        )
        async with service.database.transaction() as writer:
            await writer.execute(
                update(api_token)
                .where(api_token.c.id == case.credential.principal.token_id)
                .values(digest="c" * 64)
            )
        rotated = await browser.post(
            BASE + "/runs",
            json={"params": PARAMS, "graph_version": version},
            headers=headers,
        )
        async with service.database.read_transaction() as reader:
            count = await reader.scalar(select(func.count()).select_from(runs))

        assert refused.status_code == rotated.status_code == 403
        assert tools.status_code == 422
        assert count == 0
        assert case.runner.turns == 0


@pytest.mark.asyncio
async def test_committing_profile_pins_credential_and_registration(
    case: TeamCase,
) -> None:
    service = case.service
    database = service.database
    principal = case.credential.principal

    async def writable() -> tuple[object, object]:
        async with database.transaction() as writer:
            return (
                await writer.scalar(
                    select(workers.c.id)
                    .where(workers.c.id == principal.owner)
                    .with_for_update(skip_locked=True)
                ),
                await writer.scalar(
                    select(api_token.c.id)
                    .where(api_token.c.id == principal.token_id)
                    .with_for_update(skip_locked=True)
                ),
            )

    async with case.open() as (worker, _):
        profile = worker.execution
        async with database.transaction() as writer:
            if database.dialect is Dialect.POSTGRESQL:
                pid = await writer.scalar(select(func.pg_backend_pid()))
                assert type(pid) is int
                async with asyncio.TaskGroup() as group:
                    async with database.transaction() as poll:
                        await poll.scalar(
                            select(workers.c.id)
                            .where(workers.c.id == principal.owner)
                            .with_for_update()
                        )
                        check = group.create_task(
                            profile.available_for(
                                writer, service.namespace_id, lock=True
                            )
                        )
                        await wait_for_postgres_lock(database, pid)
                current = check.result()
                during = await writable()
            else:
                current = await profile.available_for(
                    writer, service.namespace_id, lock=True
                )
                during = None
        after = await writable()

        assert current
        if database.dialect is Dialect.POSTGRESQL:
            assert during == (None, None)
        assert after == (principal.owner, principal.token_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["policy", "account", "reenabled"])
async def test_no_grant_if_authority_changes_while_queued(
    case: TeamCase, change: str
) -> None:
    service = case.service
    database = service.database

    async def policy(value: JsonObject) -> None:
        async with database.transaction() as writer:
            await writer.execute(
                update(namespace)
                .where(namespace.c.id == service.namespace_id)
                .values(policy=value, policy_revision=namespace.c.policy_revision + 1)
            )

    async with case.open() as (worker, browser):
        operator = await case.login(browser, SUBJECT)
        graph_id, version = await case.publish(browser, operator)
        original = await case.start(browser, operator, version)
        async with asyncio.timeout(30):
            while True:
                async with database.read_transaction() as reader:
                    if await reader.scalar(select(attempt.c.status)) == "created":
                        break

        if change == "policy":
            await policy({"require_protected_execution": False})
        elif change == "account":
            await case.enable(graph_id, False)
        else:
            async with database.transaction() as writer:
                for enabled in (False, True):
                    await GraphAccounts().set_enabled(
                        writer,
                        service.namespace_id,
                        graph_id,
                        enabled,
                        service.clock.now(),
                    )
        denied = await worker.claim()
        if change != "policy":
            async with asyncio.timeout(30):
                while True:
                    async with database.read_transaction() as reader:
                        if (
                            await reader.scalar(
                                select(runs.c.status).where(~runs.c.needs_scheduling)
                            )
                            == "cancelled"
                        ):
                            break
        async with database.read_transaction() as reader:
            state = (
                await reader.execute(
                    select(attempt.c.status, attempt.c.lease_epoch, attempt.c.worker_id)
                )
            ).one()
        if change == "policy":
            await policy({})
            expected = original
        else:
            if change == "account":
                await case.enable(graph_id, True)
            expected = await case.start(browser, operator, version, key="following")
        async with asyncio.timeout(30):
            claim = await worker.next_claim()
            await worker.execute(claim)

        assert denied is None
        assert state == ("created" if change == "policy" else "cancelled", 0, None)
        assert claim.run_id == expected.removeprefix("run_")
        assert case.runner.turns == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["credential", "registration", "account"])
async def test_dispatch_rechecks_authority_after_seal(
    case: TeamCase, change: str
) -> None:
    database = case.service.database
    async with case.open() as (worker, browser):
        operator = await case.login(browser, SUBJECT)
        graph_id, version = await case.publish(browser, operator)
        await case.start(browser, operator, version)

        async def revoke() -> None:
            if change == "account":
                await case.enable(graph_id, False)
                await case.enable(graph_id, True)
                return
            async with database.transaction() as writer:
                if change == "credential":
                    await writer.execute(
                        update(api_token)
                        .where(api_token.c.id == case.credential.principal.token_id)
                        .values(digest="b" * 64)
                    )
                else:
                    await writer.execute(
                        update(workers)
                        .where(workers.c.id == worker.registration.name)
                        .values(incarnation_id="new-incarnation")
                    )

        case.runner.before_turn = revoke

        async with asyncio.timeout(30):
            with pytest.raises(AgentExecutionRefused):
                await worker.run_once()
        async with database.read_transaction() as reader:
            state = (
                await reader.execute(
                    select(
                        attempt.c.execution_request, attempt.c.current_dispatcher_open
                    )
                )
            ).one()

        assert state.execution_request is not None
        assert state.current_dispatcher_open is True
        assert case.runner.turns == 0
        assert not worker.execution.confirmed()


async def publish_revisions(
    case: TeamCase, browser: AsyncClient, editor: dict[str, str]
) -> tuple[str, str]:
    _, first = await case.publish(browser, editor)
    revised = deepcopy(case.ir)
    child(revised, "graph", "nodes", "triage", "config")["prompt"] = (
        "Group tickets by topic."
    )
    deployed = await browser.post(
        BASE + "/versions",
        json={"graph": "feedback", "ir": revised, "resources": []},
        headers=editor,
    )
    second = DeployResponse.model_validate_json(deployed.content).graph_version_id
    return first, second


@pytest.mark.asyncio
async def test_rollback_requires_editor_until_commit(
    case: TeamCase, directory: TeamDirectory
) -> None:
    database = case.service.database
    roles = directory.membership
    async with case.open() as (_, browser):
        editor = await case.login(browser, SUBJECT)
        first, second = await publish_revisions(case, browser, editor)
        change = {"graph_version": first, "expected_graph_version": second}
        async with pause_default_change(
            database, browser, BASE + "/default-version", editor, change
        ) as pending:
            async with database.transaction() as writer:
                await writer.execute(
                    update(roles)
                    .where(
                        roles.c.namespace_id == case.service.namespace_id,
                        roles.c.editor.is_(True),
                    )
                    .values(editor=False)
                )
        refused = await pending
        card = await browser.get(
            "/api/v1/namespaces/default/launchable-graphs/feedback", headers=editor
        )

    assert refused.status_code == 403
    assert card.json()["graph_version_id"] == second


@pytest.mark.asyncio
async def test_rollback_keeps_an_accepted_run_and_its_reopened_result_on_b(
    case: TeamCase, storage_dir: Path
) -> None:
    service = case.service
    async with case.open() as (worker, browser):
        editor = await case.login(browser, SUBJECT)
        viewer = await case.login(browser, "colleague")
        first, second = await publish_revisions(case, browser, editor)
        headers = editor | {"idempotency-key": "unpinned"}
        accepted = await browser.post(
            BASE + "/runs", json={"params": PARAMS}, headers=headers
        )
        receipt = AcceptedRun.model_validate_json(accepted.content)
        path = f"/api/v1/namespaces/default/runs/{receipt.run_id}/result"

        selected = await browser.put(
            BASE + "/default-version",
            json={"graph_version": first, "expected_graph_version": second},
            headers=editor,
        )
        async with asyncio.timeout(30):
            await worker.run_once()
        saved = await browser.get(path, headers=viewer)
        replayed = await browser.post(
            BASE + "/runs", json={"params": PARAMS}, headers=headers
        )

    reopened = Database(service.database.settings)
    try:
        restarted = TeamService(
            reopened,
            service.namespace_id,
            storage_dir / "store",
            service.clock,
            service.diagnostics,
            harness=service.harness,
        )
        app = await case.routes(restarted)
        async with (
            lifespan(app),
            AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url=ORIGIN, trust_env=False
            ) as browser,
        ):
            result = await browser.get(path, headers=viewer)
            card = await browser.get(
                "/api/v1/namespaces/default/launchable-graphs/feedback", headers=viewer
            )
    finally:
        await reopened.close()

    assert first != second
    assert selected.status_code == 200
    assert accepted.status_code == 201
    assert replayed.status_code == 200
    assert replayed.json() == accepted.json()
    assert saved.status_code == result.status_code == 200
    assert saved.content == result.content
    output = RunResult.model_validate_json(result.content)
    assert output.graph_version_id == receipt.graph_version_id == second
    assert output.output == ANSWER
    assert card.json()["graph_version_id"] == first
    assert case.runner.turns == 1


@pytest.mark.asyncio
async def test_bearer_session_discovery_filters_team_memberships(
    case: TeamCase,
) -> None:
    async with case.open() as (_, browser):
        viewer = await case.login(browser, "colleague")
        other = await case.login(browser, "stranger")
        browser.cookies.clear()
        path = "/api/v1/auth/current-session"

        current = await browser.get(path, headers=viewer)
        foreign = await browser.get(path, headers=other)
        denied = await browser.get(
            path, headers={**viewer, "sec-fetch-site": "cross-site"}
        )

    assert current.status_code == foreign.status_code == 200
    assert current.headers["cache-control"] == "no-store"
    assert current.json()["items"] == [{"name": "default", "transcripts": True}]
    assert foreign.json()["items"] == [{"name": "another", "transcripts": True}]
    assert denied.status_code == 403
    assert "default" not in denied.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("code", "reason"),
    [
        ("rateLimitExceeded", "provider_limited"),
        ("unauthorized", "config_error"),
        ("serverOverloaded", "harness_error"),
    ],
)
async def test_team_worker_preserves_codex_terminal_failure_and_usage(
    case: TeamCase, code: str, reason: str
) -> None:
    async with case.open() as (worker, browser):
        operator = await case.login(browser, SUBJECT)
        viewer = await case.login(browser, "colleague")
        _, version = await case.publish(browser, operator)
        run_id = await case.start(browser, operator, version)
        path = f"/api/v1/namespaces/default/runs/{run_id}"
        case.runner.error_code = code

        async with asyncio.timeout(30):
            await worker.run_once()
        history = await browser.get(path + "/events", headers=viewer)
        result = await browser.get(path + "/result", headers=viewer)
        async with case.service.database.read_transaction() as reader:
            published = await reader.scalar(
                select(func.count()).select_from(artifact_version)
            )
            usage = await reader.scalar(select(func.count()).select_from(usage_record))
            error = await reader.scalar(select(attempt.c.error_class))

    assert published == 0
    assert usage == 1
    assert error == reason
    assert history.status_code == 200
    assert CANARY not in history.text
    page = RunEventPage.model_validate_json(history.content)
    failed = [item for item in page.items if item.kind.endswith(".failed")]
    assert [item.kind for item in failed] == [
        "run.failed",
        "node.failed",
        "attempt.failed",
    ]
    assert all(item.reason == reason for item in failed)
    assert result.status_code == 409
    assert result.json()["error"]["details"]["reason"] == "run_failed"


@pytest.mark.asyncio
async def test_team_worker_drain_reports_shutdown_without_publishing_output(
    case: TeamCase,
) -> None:
    async with case.open() as (worker, browser):
        operator = await case.login(browser, SUBJECT)
        viewer = await case.login(browser, "colleague")
        _, version = await case.publish(browser, operator)
        run_id = await case.start(browser, operator, version)
        path = f"/api/v1/namespaces/default/runs/{run_id}"

        async def drain() -> None:
            worker.stop.set()

        case.runner.after_turn = drain

        async with asyncio.timeout(30):
            await worker.run_once()
        history = await browser.get(path + "/events", headers=viewer)
        result = await browser.get(path + "/result", headers=viewer)
        async with case.service.database.read_transaction() as reader:
            published = await reader.scalar(
                select(func.count()).select_from(artifact_version)
            )
            error = await reader.scalar(select(attempt.c.error_class))

    assert published == 0
    assert error == "infrastructure"
    assert history.status_code == 200
    page = RunEventPage.model_validate_json(history.content)
    failed = [item for item in page.items if item.kind.endswith(".failed")]
    assert [item.kind for item in failed] == [
        "run.failed",
        "node.failed",
        "attempt.failed",
    ]
    assert all(item.reason == "worker_shutdown" for item in failed)
    assert result.status_code == 409
    assert result.json()["error"]["details"]["reason"] == "run_failed"
