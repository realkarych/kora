import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import timedelta
from hashlib import sha256
from pathlib import Path
from typing import Self
from unittest.mock import create_autospec

import httpx
import pytest
import pytest_asyncio
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from httpx import AsyncClient
from sqlalchemy import select, update

from kora.api.console_assets import ConsoleAssets
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.db.attempt_capacity import AttemptCapacity, read_attempt_capacity
from kora.db.tables import api_token, artifact_version, attempt, namespace
from kora.db.worker_claims import worker_slot_available
from kora.engine.repair_plan import RepairPlan
from kora.ir.json import JsonObject, parse_json_object
from kora.ir.vcs_ref_json import canonical_bytes
from kora.models.first_agent import prepare_docker_team_request
from kora.models.run_result import RunResult
from kora.models.team_http_worker import (
    WORKER_AGENT_COMPLETE_PATH,
    WORKER_AGENT_SEAL_PATH,
    WorkerAgentSealRequest,
)
from kora.models.worker_claims import (
    WorkerClaim,
    WorkerClaimRequest,
    WorkerClaimResponse,
)
from kora.models.worker_history import WorkerHistoryQuery
from kora.models.worker_usage import UsageReport
from kora.plugins.authentication.oidc_identity import OidcClient
from kora.plugins.harness.codex.personal_result import source_digest
from kora.plugins.runtime.docker import DockerRuntimeConfiguration
from kora.plugins.vcs.git import GitHeadReader
from kora.protocols.agent_session_snapshot import prepare_logical_session
from kora.protocols.evidence import (
    ClosureEvidence,
    ContainerLabels,
    ContainerTerminationEvidence,
    EvidenceScope,
    NormalCompletionQuiescence,
    TerminationReceipt,
)
from kora.protocols.history import GrantHistoryPage
from kora.protocols.worker_heartbeats import WorkerHeartbeat
from kora.standalone.team_authentication import team_routes
from kora.standalone.team_docker_worker import DockerWorkerConfiguration
from kora.standalone.team_harness import TEAM_HARNESS_VERSIONS, TeamHarness
from kora.standalone.team_server import (
    TeamServerApps,
    TeamServerConfigError,
    TeamServerSettings,
    TeamWorkerBindingSettings,
    build_team_server_apps,
)
from kora.standalone.team_storage import TeamStorageSettings
from kora.standalone.team_worker import TeamTurn
from tests.api.deployment_cases import preparer
from tests.api.support import api_capture, lifespan, storage_dir
from tests.api.test_console_sessions import ORIGIN
from tests.db.seed import START
from tests.engine.graph_output_cases import child
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.authentication.test_oidc import SUBJECT, client, issued, signer
from tests.team_authorization.test_team_browser import (
    CALLBACK,
    CODE,
    LOGIN,
    sign_in_query,
)
from tests.team_authorization.test_team_clients import pair
from tests.team_authorization.test_team_worker import ANSWER, BASE, TeamCase, case

__all__ = ["api_capture", "case", "client", "preparer", "signer", "storage_dir"]
IMAGE = "sha256:" + "a" * 64


async def _next_claim(
    worker: httpx.AsyncClient, worker_id: str, query: WorkerClaimRequest
) -> WorkerClaim:
    async with asyncio.timeout(30):
        while True:
            response = await worker.post(
                f"/api/v1/workers/{worker_id}/claims",
                json=query.model_dump(mode="json"),
            )
            assert response.status_code == 200, response.text
            claim = WorkerClaimResponse.model_validate_json(response.content).claim
            if claim is not None:
                return claim


@dataclass(frozen=True, slots=True)
class DockerRun:
    case: TeamCase
    browser: httpx.AsyncClient
    worker: httpx.AsyncClient
    operator: dict[str, str]
    viewer: dict[str, str]
    graph_id: str
    run_id: str
    query: WorkerClaimRequest
    claim: WorkerClaim
    payload: bytes
    binding: WorkerAgentSealRequest
    installation: TeamWorkerBindingSettings

    @property
    def path(self) -> str:
        return f"/api/v1/namespaces/default/runs/{self.run_id}"

    async def cancel(self) -> httpx.Response:
        path = self.path + "/cancel"
        page = await self.browser.get(path + "-preview", headers=self.operator)
        return await self.browser.post(
            path, headers=self.operator, json={"revision": page.json()["revision"]}
        )

    async def seal(self) -> httpx.Response:
        return await self.worker.post(
            WORKER_AGENT_SEAL_PATH.format(attempt_id=self.claim.attempt_id),
            json=self.binding.model_dump(mode="json"),
        )

    async def complete(self, **outcome: object) -> httpx.Response:
        return await self.worker.post(
            WORKER_AGENT_COMPLETE_PATH.format(attempt_id=self.claim.attempt_id),
            json={**self.binding.model_dump(mode="json"), **outcome},
        )

    async def reclaim_after_expiry(self) -> Self:
        service = self.case.service
        clock = service.clock
        assert isinstance(clock, AuthorityClock)
        clock.moment = self.claim.lease_until + timedelta(seconds=1)
        query = self.query.model_copy(update={"claim_id": service.identifiers.new()})
        claim = await _next_claim(self.worker, self.binding.worker_id, query)
        binding = self.binding.model_copy(
            update={
                "dispatcher_id": claim.dispatcher_id,
                "lease_epoch": claim.lease_epoch,
            }
        )
        return replace(self, query=query, claim=claim, binding=binding)

    async def capacity(self) -> tuple[bool, AttemptCapacity]:
        service = self.case.service
        async with service.database.transaction() as writer:
            available = await worker_slot_available(
                writer,
                self.binding.worker_id,
                self.case.runner.worker.capacity,
                service.clock.now(),
            )
            reservations = await read_attempt_capacity(
                writer,
                namespace_id=self.claim.namespace_id,
                graph_id=self.graph_id,
                run_id=self.claim.run_id,
                runtime=self.query.runtime,
            )
        return available, reservations

    async def heartbeat(self, closure: ClosureEvidence | None = None) -> httpx.Response:
        body = WorkerHeartbeat(
            dispatcher_id=self.claim.dispatcher_id,
            lease_epoch=self.claim.lease_epoch,
            evidence=closure,
            grant_history_complete=self.claim.grant_history if closure else None,
        )
        return await self.worker.post(
            f"/api/v1/attempts/{self.claim.attempt_id}/heartbeat",
            json=body.model_dump(mode="json"),
        )

    async def retire(self, original: ClosureEvidence) -> httpx.Response:
        closure = self.closure(terminated=True)
        (current,) = closure.dispatchers
        quiescence = current.quiescence.model_copy(
            update={"closed_at": self.case.service.clock.now()}
        )
        current = current.model_copy(update={"quiescence": quiescence})
        return await self.heartbeat(
            closure.model_copy(update={"dispatchers": (*original.dispatchers, current)})
        )

    def closure(
        self,
        *,
        image: str = IMAGE,
        digest: str | None = None,
        terminated: bool = False,
        oom: bool = False,
    ) -> ClosureEvidence:
        claim = self.claim
        container = ContainerTerminationEvidence(
            container_id="b" * 64,
            labels=ContainerLabels(
                domain=claim.execution_domain_id,
                attempt=claim.attempt_id,
                request_digest=digest or "sha256:" + self.binding.request_digest,
                nonce="c" * 32,
            ),
            image_digest=image,
            restart_count=0,
            started_at=START,
            confirmed_started_at=START,
            status="exited",
            pid=0,
            cgroup_absent=True,
            oom_killed=oom,
        )
        runtime = (
            TerminationReceipt(
                kind="termination",
                execution_domain_id=claim.execution_domain_id,
                attempt_id=claim.attempt_id,
                stopped_at=START,
                scope=EvidenceScope.CONTAINER_CGROUP_V2,
                container=container,
                evidence_ref="verified",
                retirement_id="retired",
            )
            if terminated
            else NormalCompletionQuiescence(
                kind="normal_completion",
                execution_domain_id=claim.execution_domain_id,
                attempt_id=claim.attempt_id,
                observed_at=START,
                scope=EvidenceScope.CONTAINER_CGROUP_V2,
                container=container,
                record_ref="verified",
            )
        )
        return self.case.runner.closure(
            claim.current_grant, claim.grant_history
        ).model_copy(update={"runtime": runtime})

    async def result(self, image: str = IMAGE) -> JsonObject:
        result, usage = await self.prepare_result(image)
        response = await self.report_usage(usage)
        assert response.status_code == 200, response.text
        return result

    async def report_usage(self, usage: UsageReport) -> httpx.Response:
        return await self.worker.post(
            f"/api/v1/attempts/{self.claim.attempt_id}/usage",
            json=usage.model_dump(mode="json"),
        )

    async def prepare_result(
        self, image: str = IMAGE
    ) -> tuple[JsonObject, UsageReport]:
        claim = self.claim

        async def authorize() -> None:
            assert (await self.heartbeat()).status_code == 200

        turn = await self.case.runner.run(
            self.payload,
            claim.current_grant,
            claim.grant_history,
            deadline=asyncio.get_running_loop().time() + 30,
            stop=asyncio.Event(),
            authorize=authorize,
        )
        assert isinstance(turn, TeamTurn)
        usage = UsageReport(
            lease_epoch=claim.lease_epoch,
            dispatcher_id=claim.dispatcher_id,
            rows=turn.session.usage,
            coverage=turn.session.usage_coverage,
        )
        session = prepare_logical_session(
            turn.session,
            claim.price_table,
            harness=turn.session.harness,
            worker_id=claim.current_grant.worker_id,
            image_digest=image,
            duration_ms=10,
            capture="unavailable",
        )
        result: JsonObject = {
            "summary": dict(self.case.runner.answer),
            "session": session.value,
            "model": turn.model,
            "source_binding_digest": source_digest(
                claim.attempt_id,
                claim.node_path,
                turn.request_digest,
                turn.model,
                sha256(canonical_bytes(dict(self.case.runner.answer))).hexdigest(),
                sha256(session.canonical_bytes()).hexdigest(),
            ),
        }
        return result, usage


def docker_configuration(
    case: TeamCase, harness: TeamHarness | None = None
) -> DockerWorkerConfiguration:
    service = case.service
    selected = harness or service.harness
    ids = service.identifiers
    registration = case.runner.worker.model_copy(
        update={"runtime": "docker", "execution_domain_id": ids.new()}
    )
    original = case.runner.installation
    installation = original.model_copy(
        update={
            "harness": original.harness.model_copy(
                update={"implementation_version": TEAM_HARNESS_VERSIONS[selected]}
            ),
            "runtime": original.runtime.model_copy(
                update={"implementation_version": "1"}
            ),
            "vcs": original.vcs.model_copy(update={"implementation_version": "1"}),
            "execution_domain_id": registration.execution_domain_id,
        }
    )
    return DockerWorkerConfiguration(
        installation=installation,
        harness=selected,
        runtime=DockerRuntimeConfiguration(
            socket_path="/run/docker.sock",
            state_root="/worker",
            execution_domain_id=registration.execution_domain_id,
            worker_id=registration.name,
            incarnation_id=registration.incarnation_id,
            lease_epoch=1,
            image="offline/candidate@" + IMAGE,
            user="65534:65534",
            entrypoint=("/candidate",),
            pids_limit=16,
            memory_bytes=64 * 1024 * 1024,
        ),
    )


@dataclass(frozen=True, slots=True)
class DockerListener:
    apps: TeamServerApps
    binding: TeamWorkerBindingSettings
    browser: httpx.AsyncClient
    operator: dict[str, str]
    viewer: dict[str, str]


@asynccontextmanager
async def docker_listener(
    case: TeamCase,
    preparer: DeploymentPreparer,
    client: OidcClient,
    signer: RSAPrivateKey,
    storage_dir: Path,
    config: DockerWorkerConfiguration,
    *,
    heads: GitHeadReader | None = None,
    repair: RepairPlan | None = None,
) -> AsyncGenerator[DockerListener]:
    service = case.service
    runtime = config.runtime
    settings = TeamServerSettings(
        service.database.settings,
        "default",
        TeamStorageSettings(storage_dir),
        frozenset(),
        "127.0.0.1",
        8443,
        ORIGIN,
        storage_dir,
        storage_dir,
        worker_port=8444,
        review_heads=heads,
        repair=repair,
        worker_binding=TeamWorkerBindingSettings(
            runtime.worker_id,
            runtime.incarnation_id,
            runtime.execution_domain_id,
            "docker",
            config.harness,
            config,
        ),
    )
    async with service.database.transaction() as writer:
        await writer.execute(
            update(namespace)
            .where(namespace.c.id == service.namespace_id)
            .values(policy_revision=2)
        )
        await writer.execute(
            update(api_token)
            .where(api_token.c.id == case.credential.principal.token_id)
            .values(runtime="docker")
        )
    transport = create_autospec(AsyncClient, instance=True)
    team = team_routes(
        ORIGIN,
        ConsoleAssets(b"doc", {}),
        service.database,
        service.clock,
        replace(client, redirect_uri=ORIGIN + CALLBACK),
        transport,
    )
    apps = build_team_server_apps(
        settings,
        service.database,
        service.namespace_id,
        service.records.storage,
        service.clock,
        service.diagnostics,
        preparer,
        team=team,
    )
    assert apps.worker is not None
    assert apps.controller is not None
    assert apps.scheduler is not None
    assert settings.worker_binding is not None
    async with (
        lifespan(apps.primary),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=apps.primary),
            base_url=ORIGIN,
        ) as browser,
    ):

        async def login(subject: str) -> dict[str, str]:
            query = sign_in_query(await browser.get(LOGIN))
            now = int(service.clock.now().timestamp())
            transport.send.return_value = httpx.Response(
                200,
                json=issued(
                    signer,
                    query["nonce"],
                    {"sub": subject, "iat": now, "exp": now + 60},
                ),
            )
            callback = await browser.get(
                CALLBACK, params={"state": query["state"], "code": CODE}
            )
            assert callback.status_code == 303
            token, _ = await pair(browser)
            return {"authorization": "Bearer " + token.token}

        apps.controller.activate()
        try:
            operator, viewer = await login(SUBJECT), await login("colleague")
            child(case.ir, "runtime")["runtime"] = "docker"
            yield DockerListener(
                apps, settings.worker_binding, browser, operator, viewer
            )
        finally:
            apps.controller.drain()


@pytest_asyncio.fixture
async def docker_run(
    case: TeamCase,
    preparer: DeploymentPreparer,
    client: OidcClient,
    signer: RSAPrivateKey,
    storage_dir: Path,
) -> AsyncGenerator[DockerRun]:
    async with docker_scenario(
        case, preparer, client, signer, storage_dir, docker_configuration(case)
    ) as run:
        yield run


@asynccontextmanager
async def docker_scenario(
    case: TeamCase,
    preparer: DeploymentPreparer,
    client: OidcClient,
    signer: RSAPrivateKey,
    storage_dir: Path,
    config: DockerWorkerConfiguration,
    *,
    heads: GitHeadReader | None = None,
    repair: RepairPlan | None = None,
    start: Callable[[DockerListener], Awaitable[tuple[str, str]]] | None = None,
) -> AsyncGenerator[DockerRun]:
    service = case.service
    ids = service.identifiers
    installation = config.installation
    registration = case.runner.worker.model_copy(
        update={
            "runtime": "docker",
            "execution_domain_id": config.runtime.execution_domain_id,
        }
    )
    async with docker_listener(
        case, preparer, client, signer, storage_dir, config, heads=heads, repair=repair
    ) as site:
        apps = site.apps
        assert apps.worker is not None
        assert apps.scheduler is not None
        browser, operator, viewer = site.browser, site.operator, site.viewer
        async with (
            lifespan(apps.worker),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=apps.worker),
                base_url=ORIGIN,
                headers={"authorization": "Bearer " + case.credential.token},
            ) as worker,
        ):
            registered = await worker.post(
                "/api/v1/workers", json=registration.model_dump(mode="json")
            )
            assert registered.status_code == 200, registered.text
            if start is None:
                graph_id, version = await case.publish(browser, operator)
                run_id = await case.start(browser, operator, version)
            else:
                graph_id, run_id = await start(site)
            query = WorkerClaimRequest(
                runtime="docker",
                incarnation_id=registration.incarnation_id,
                execution_domain_id=registration.execution_domain_id,
                claim_id=ids.new(),
                max=1,
            )
            await apps.scheduler.recover()
            async with asyncio.timeout(30), asyncio.TaskGroup() as tasks:
                tasks.create_task(apps.scheduler.run())
                try:
                    claim = await _next_claim(worker, registration.name, query)
                finally:
                    apps.scheduler.stop()
            payload = prepare_docker_team_request(
                claim,
                installation,
                version=installation.harness.implementation_version,
                harness=service.harness,
            ).payload
            binding = WorkerAgentSealRequest(
                worker_id=registration.name,
                incarnation_id=registration.incarnation_id,
                execution_domain_id=registration.execution_domain_id,
                dispatcher_id=claim.dispatcher_id,
                lease_epoch=claim.lease_epoch,
                request_digest=sha256(payload).hexdigest(),
            )
            yield DockerRun(
                case,
                browser,
                worker,
                operator,
                viewer,
                graph_id,
                run_id,
                query,
                claim,
                payload,
                binding,
                site.binding,
            )


@pytest.mark.asyncio
@pytest.mark.parametrize("team_harness", ["codex", "pi"])
async def test_docker_request_to_saved_result(docker_run: DockerRun) -> None:
    run = docker_run
    seal = await run.seal()
    assert seal.status_code == 200, seal.text
    result = await run.result()
    closed = await run.heartbeat(run.closure())

    completed = await run.complete(result=result)
    saved = await run.browser.get(run.path + "/result", headers=run.viewer)
    available, reservations = await run.capacity()

    assert closed.status_code == 200, closed.text
    assert completed.status_code == 200, completed.text
    assert completed.json()["outcome"] == "succeeded"
    assert saved.status_code == 200, saved.text
    output = RunResult.model_validate_json(saved.content)
    assert output.output == ANSWER
    assert output.usage[0].output_tokens == 10
    assert available
    assert reservations.global_attempts == 0


@pytest.mark.asyncio
async def test_docker_selection_and_policy_fail_closed(docker_run: DockerRun) -> None:
    run = docker_run
    binding = run.installation
    config = binding.docker
    assert config is not None
    changed = config.installation.harness.model_copy(update={"selection_revision": 2})
    installation = config.installation.model_copy(update={"harness": changed})
    wrong = replace(
        binding, docker=config.model_copy(update={"installation": installation})
    )
    different = wrong.docker_request()(run.claim)
    mismatch = replace(
        run,
        binding=run.binding.model_copy(
            update={"request_digest": sha256(different).hexdigest()}
        ),
    )
    local = deepcopy(run.case.ir)
    child(local, "runtime")["runtime"] = "local"
    tools = deepcopy(run.case.ir)
    child(tools, "graph", "nodes", "triage", "config")["tool_policy"] = {"allow": ["*"]}

    rejected = [
        await run.browser.post(
            BASE + "/versions",
            headers=run.operator,
            json={"graph": "feedback", "ir": ir, "resources": []},
        )
        for ir in (local, tools)
    ]
    changed_provider = await mismatch.seal()
    async with run.case.service.database.transaction() as writer:
        await writer.execute(
            update(namespace)
            .where(namespace.c.id == run.claim.namespace_id)
            .values(
                policy={"require_protected_execution": True},
                policy_revision=namespace.c.policy_revision + 1,
            )
        )
    unsupported = await run.seal()

    assert config.runtime.capabilities().protected_execution
    assert all(response.status_code == 422 for response in rejected)
    assert changed_provider.status_code == 409, changed_provider.text
    assert unsupported.status_code == 409, unsupported.text
    for candidate in (
        replace(binding, docker=None),
        replace(binding, runtime="local"),
        replace(binding, incarnation_id="another"),
        replace(binding, execution_domain_id="another"),
        replace(binding, harness="pi" if binding.harness == "codex" else "codex"),
    ):
        with pytest.raises(TeamServerConfigError, match="invalid_docker_configuration"):
            candidate.docker_request()


@pytest.mark.asyncio
async def test_sealed_request_and_image_remain_pinned(docker_run: DockerRun) -> None:
    run = docker_run
    assert (await run.seal()).status_code == 200
    database = run.case.service.database
    async with database.transaction() as writer:
        await writer.execute(
            update(namespace)
            .where(namespace.c.id == run.claim.namespace_id)
            .values(
                policy={"require_protected_execution": True},
                policy_revision=namespace.c.policy_revision + 1,
            )
        )

    replay = await _next_claim(run.worker, run.binding.worker_id, run.query)
    result = await run.result()
    closed = await run.heartbeat(run.closure())
    completed = await run.complete(result=result)
    async with database.transaction() as writer:
        recovery = parse_json_object(await writer.scalar(select(attempt.c.recovery)))
        child(recovery, "worker", "normal_completion", "container")["image_digest"] = (
            "sha256:" + "f" * 64
        )
        await writer.execute(update(attempt).values(recovery=recovery))
    saved = await run.browser.get(run.path + "/result", headers=run.viewer)

    assert replay.current_grant == run.claim.current_grant
    assert replay.execution_request is not None
    assert replay.execution_request.digest == "sha256:" + run.binding.request_digest
    assert replay.execution_policy == run.claim.execution_policy
    assert replay.permitted_actions == ("observe", "retire")
    assert closed.status_code == 200, closed.text
    assert completed.status_code == 200, completed.text
    assert completed.json()["outcome"] == "succeeded"
    assert saved.status_code == 503, saved.text
    assert saved.json()["error"]["code"] == "API011"


@pytest.mark.asyncio
async def test_docker_rejects_unsealed_host_and_mismatched_closure(
    docker_run: DockerRun,
) -> None:
    run = docker_run
    wrong = replace(
        run, binding=run.binding.model_copy(update={"request_digest": "e" * 64})
    )
    host = run.case.runner.closure(run.claim.current_grant, run.claim.grant_history)

    refused = await wrong.seal()
    unsealed = await run.heartbeat(run.closure())
    accepted = await run.seal()
    local = await run.heartbeat(host)
    digest = await run.heartbeat(run.closure(digest=IMAGE))
    image = await run.heartbeat(run.closure(image="sha256:" + "f" * 64))
    async with run.case.service.database.read_transaction() as reader:
        state = (
            await reader.execute(
                select(attempt.c.current_dispatcher_open, attempt.c.recovery)
            )
        ).one()

    assert refused.status_code == 409, refused.text
    assert accepted.status_code == 200, accepted.text
    for response in (unsealed, local, digest, image):
        assert response.status_code == 422, response.text
    assert state == (True, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["oom", "termination", "session"])
async def test_docker_refuses_unverified_success(
    docker_run: DockerRun, fault: str
) -> None:
    run = docker_run
    assert (await run.seal()).status_code == 200
    result = await run.result(
        image="sha256:" + "f" * 64 if fault == "session" else IMAGE
    )
    closure = run.closure(terminated=fault == "termination", oom=fault == "oom")

    closed = await run.heartbeat(closure)
    completed = await run.complete(result=result)
    async with run.case.service.database.read_transaction() as reader:
        artifact = await reader.scalar(select(artifact_version.c.id))

    assert closed.status_code == 200, closed.text
    if fault == "session":
        assert completed.status_code == 200, completed.text
        assert completed.json()["outcome"] == "failed"
    else:
        assert completed.status_code == 409, completed.text
    assert artifact is None


@pytest.mark.asyncio
@pytest.mark.parametrize("revoked", [False, True])
async def test_docker_termination_after_stop_or_timeout(
    docker_run: DockerRun, revoked: bool
) -> None:
    run = docker_run
    assert (await run.seal()).status_code == 200
    if revoked:
        await run.case.enable(run.graph_id, False)

    checked = await run.heartbeat()
    closed = await run.heartbeat(run.closure(terminated=True))
    conflicting = await run.heartbeat(run.closure())
    completed = await run.complete(
        error_class="infrastructure" if revoked else "timeout"
    )

    assert checked.status_code == (409 if revoked else 200), checked.text
    assert closed.status_code == 200, closed.text
    assert conflicting.status_code == 409, conflicting.text
    assert "report_result" in closed.json()["permitted_actions"]
    assert completed.status_code == 200, completed.text
    assert completed.json()["outcome"] == "failed"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "when", ["before_seal", "before_start", "running", "closed", "closed_oom"]
)
async def test_docker_cancellation_requires_container_proof(
    docker_run: DockerRun, when: str
) -> None:
    run = docker_run
    if when != "before_seal":
        assert (await run.seal()).status_code == 200
    stopped = when in ("closed", "closed_oom")
    if stopped:
        completion = run.closure(oom=when == "closed_oom")
        assert (await run.heartbeat(completion)).status_code == 200
    proof = stopped or when == "running"
    closure = run.closure(terminated=True)
    if not proof:
        assert closure.runtime is not None
        closure = closure.model_copy(
            update={
                "runtime": closure.runtime.model_copy(
                    update={"scope": EvidenceScope.NO_RUNNER_STARTED, "container": None}
                )
            }
        )

    cancellation = await run.cancel()
    checked = await run.heartbeat() if not stopped else None
    closed = await run.heartbeat(closure) if not stopped else None
    late = await run.complete(error_class="timeout") if proof else None
    preview = await run.browser.get(run.path + "/cancel-preview", headers=run.operator)

    if not stopped:
        assert checked is not None
        assert checked.json()["desired_state"] == "cancel"
        assert closed is not None
        assert closed.status_code == (200 if proof else 422), closed.text
    if proof:
        assert late is not None
        assert late.status_code == 409, late.text
        assert late.json()["error"]["details"]["reason"] == "grant_cancelled"
    assert cancellation.json()["status"] == (
        "cancelled" if stopped else "cancellation_requested"
    )
    assert preview.json()["outstanding_attempts"] == (0 if proof else 1)


@pytest.mark.asyncio
async def test_docker_recovery_proves_history_on_private_listener_only(
    docker_run: DockerRun,
) -> None:
    run = docker_run
    assert (await run.seal()).status_code == 200
    service = run.case.service

    recovered = await run.reclaim_after_expiry()
    claim = recovered.claim
    replay = await _next_claim(run.worker, run.binding.worker_id, recovered.query)
    path = f"/api/v1/attempts/{claim.attempt_id}/grants"
    history = claim.grant_history
    params = WorkerHistoryQuery(
        lease_epoch=claim.lease_epoch,
        dispatcher_id=claim.dispatcher_id,
        snapshot_version=1,
        snapshot_upper_epoch=history.upper_epoch,
        snapshot_count=history.count,
        snapshot_digest=history.digest,
        received_count=0,
        prefix_digest=history.seed(),
    ).model_dump(exclude_none=True)
    private = await run.worker.get(path, params=params)
    unauthenticated = await run.worker.get(
        path, params=params, headers={"authorization": ""}
    )
    public = await run.browser.get(path, params=params, headers=run.viewer)
    stale = await run.heartbeat()
    closed = await recovered.retire(run.closure())
    async with service.database.read_transaction() as reader:
        state = (
            await reader.execute(select(attempt.c.status, attempt.c.recovery_required))
        ).one()

    assert claim.mode == "recover"
    assert replay == claim
    assert stale.status_code == 409
    assert claim.permitted_actions == ("observe", "retire")
    assert claim.execution_request is not None
    assert claim.execution_request.digest == "sha256:" + run.binding.request_digest
    assert private.status_code == 200, private.text
    assert GrantHistoryPage.model_validate_json(private.content).grants == (
        run.claim.current_grant,
        claim.current_grant,
    )
    assert unauthenticated.status_code == 401, unauthenticated.text
    assert public.status_code == 404, public.text
    assert closed.status_code == 200, closed.text
    assert closed.json()["grant_history_verified"] == history.model_dump(mode="json")
    assert "report_result" not in closed.json()["permitted_actions"]
    assert state == ("claimed", True)
