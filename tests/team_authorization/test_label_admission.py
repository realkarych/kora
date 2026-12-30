import asyncio
import json
import os
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from pydantic import ValidationError
from sqlalchemy import select, update

from kora.api.console_assets import ConsoleAssets
from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.db.tables import (
    api_token,
    graph,
    inbound_event,
    run,
    team_membership,
    trigger_binding,
)
from kora.db.types import canonical_json
from kora.engine.repair_plan import RepairPlan, repair_evidence_matches
from kora.engine.webhook_start import webhook_key
from kora.ir.json import JsonObject, parse_json_object
from kora.ir.vcs_ref_json import canonical_bytes
from kora.models.first_agent import prepare_docker_team_request
from kora.models.graphs import DeployResponse
from kora.models.team_http_worker import WorkerAgentSealRequest
from kora.models.worker_claims import WorkerClaimRequest, WorkerClaimResponse
from kora.plugins.authentication.oidc_identity import OidcClient
from kora.plugins.vcs.git import GitHeadReader
from kora.standalone.local_repair import (
    RepairLabel,
    label_delivery,
    read_repair,
    repair_key,
)
from kora.standalone.team_authentication import team_routes
from kora.standalone.team_server import (
    TeamServerApps,
    TeamServerConfigError,
    TeamServerSettings,
    build_team_server_apps,
    read_team_server_settings,
)
from kora.standalone.team_storage import TeamStorageSettings
from tests.api.deployment_cases import preparer
from tests.api.support import api_capture, lifespan, storage_dir
from tests.api.test_console_bound_inbox import PUBLIC
from tests.api.test_console_sessions import ORIGIN
from tests.api.test_webhooks import install, signed
from tests.cli.test_flaky_test_example import EXAMPLE, FAILURE
from tests.cli.test_flaky_verifier import WAIT, Server, cli, verifier
from tests.engine.graph_output_cases import child
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.authentication.test_oidc import client, signer
from tests.standalone.repair_socket import Peer, peer
from tests.standalone.test_repair_publisher import TARGET as DESTINATION
from tests.team_authorization.test_local_repair import (
    BASE,
    GRAPH,
    TARGET,
    checkout,
    pending,
)
from tests.team_authorization.test_team_browser import CALLBACK
from tests.team_authorization.test_team_docker_admission import (
    DockerRun,
    docker_configuration,
    docker_listener,
)
from tests.team_authorization.test_team_server_cli_and_worker import write_tls_material
from tests.team_authorization.test_team_worker import TeamCase, case

__all__ = [
    "api_capture",
    "case",
    "client",
    "preparer",
    "peer",
    "signer",
    "storage_dir",
    "verifier",
]

HOOK = f"/api/v1/hooks/default/{GRAPH}/incoming"
MANAGE = BASE + "/triggers/webhooks/incoming"
LABEL: JsonObject = {
    "binding_id": "01ARZ3NDEKTSV4RRFFQ69G5FAV",
    "owner_id": "01ARZ3NDEKTSV4RRFFQ69G5FAW",
    "repository_id": 100,
    "issue_id": 200,
    "issue_number": 3,
    "sender_id": 400,
    "run_id": 500,
    "attempt": 1,
}


@pytest.mark.parametrize(
    "change",
    [
        {"binding_id": "bad"},
        {"owner_id": "81ARZ3NDEKTSV4RRFFQ69G5FAW"},
        {"repository_id": True},
        {"issue_id": -1},
        {"issue_number": 1.0},
        {"sender_id": "400"},
        {"run_id": 0},
        {"attempt": False},
        {"extra": "unexpected"},
    ],
)
def test_label_is_a_closed_strict_record(change: JsonObject) -> None:
    document = LABEL | change

    with pytest.raises(ValidationError) as refused:
        RepairLabel.model_validate(document)

    assert refused.value.error_count() == 1


@dataclass(frozen=True)
class Site:
    apps: TeamServerApps
    http: httpx.AsyncClient
    worker: httpx.AsyncClient


@dataclass(frozen=True)
class Intake:
    case: TeamCase
    client: OidcClient
    preparer: DeploymentPreparer
    settings: TeamServerSettings
    operator: dict[str, str]
    viewer: dict[str, str]
    version: str
    graph_id: str
    document: JsonObject
    params: JsonObject

    @asynccontextmanager
    async def serve(self, plan: RepairPlan | None = None) -> AsyncGenerator[Site]:
        service = self.case.service
        async with httpx.AsyncClient(trust_env=False) as transport:
            team = team_routes(
                ORIGIN,
                ConsoleAssets(b"doc", {}),
                service.database,
                service.clock,
                replace(self.client, redirect_uri=ORIGIN + CALLBACK),
                transport,
            )
            apps = build_team_server_apps(
                replace(self.settings, repair=plan),
                service.database,
                service.namespace_id,
                service.records.storage,
                service.clock,
                service.diagnostics,
                self.preparer,
                team=team,
            )
            assert apps.controller is not None
            assert apps.worker is not None
            async with (
                lifespan(apps.primary),
                lifespan(apps.worker),
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=apps.primary), base_url=ORIGIN
                ) as http,
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=apps.worker),
                    base_url=ORIGIN,
                    headers={"authorization": "Bearer " + self.case.credential.token},
                ) as worker,
            ):
                apps.controller.activate()
                try:
                    yield Site(apps, http, worker)
                finally:
                    apps.controller.drain()


@dataclass(frozen=True)
class Delivery:
    intake: Intake
    plan: RepairPlan
    label: RepairLabel
    message: str
    manual_key: str
    directory: Path
    settings: str

    async def send(
        self,
        site: Site,
        *,
        params: JsonObject | None = None,
        message: str | None = None,
        route: str = HOOK,
    ) -> httpx.Response:
        clock = self.intake.case.service.clock
        assert isinstance(clock, AuthorityClock)
        data = canonical_bytes(self.intake.params if params is None else params)
        headers = signed(
            clock, data, message=self.message if message is None else message
        )
        return await site.http.post(route, content=data, headers=headers)


async def deploy_intake(
    case: TeamCase,
    preparer: DeploymentPreparer,
    client: OidcClient,
    signer: RSAPrivateKey,
    storage_dir: Path,
    secrets: Path,
    *,
    name: str,
    document: JsonObject,
    repositories: dict[str, str],
    params: JsonObject,
) -> Intake:
    service = case.service
    secrets.mkdir(mode=0o700)
    config = docker_configuration(case)
    async with service.database.transaction() as writer:
        await writer.execute(
            update(team_membership)
            .where(team_membership.c.namespace_id == service.namespace_id)
            .values(viewer=True, approve=True, transcripts=True)
        )
    async with docker_listener(
        case, preparer, client, signer, storage_dir, config
    ) as initial:
        deployed = await initial.browser.post(
            f"/api/v1/namespaces/default/graphs/{name}/versions",
            headers=initial.operator,
            json={"graph": name, "ir": document, "resources": []},
        )
        assert deployed.status_code == 201, deployed.text
        version = DeployResponse.model_validate_json(deployed.content).graph_version_id
        async with service.database.read_snapshot() as reader:
            graph_id = await reader.scalar(
                select(graph.c.id).where(graph.c.name == name)
            )
        assert isinstance(graph_id, str)
        await case.enable(graph_id, True)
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
        worker_binding=initial.binding,
        review_heads=GitHeadReader.for_repositories(repositories, os.get_exec_path()),
        webhook_secrets=secrets,
    )
    intake = Intake(
        case,
        client,
        preparer,
        settings,
        initial.operator,
        initial.viewer,
        version,
        graph_id,
        document,
        params,
    )
    async with intake.serve() as site:
        registration = case.runner.worker.model_copy(
            update={
                "runtime": "docker",
                "execution_domain_id": config.runtime.execution_domain_id,
            }
        )
        registered = await site.worker.post(
            "/api/v1/workers", json=registration.model_dump(mode="json")
        )
        assert registered.status_code == 200, registered.text
    return intake


@pytest_asyncio.fixture
async def delivery(
    case: TeamCase,
    preparer: DeploymentPreparer,
    client: OidcClient,
    signer: RSAPrivateKey,
    storage_dir: Path,
    verifier: Server,
    tmp_path: Path,
) -> Delivery:
    service = case.service
    directory, base = checkout(tmp_path, verifier.original)
    secrets = tmp_path / "hooks"
    document = parse_json_object(
        json.loads(cli(tmp_path, script=EXAMPLE / "export_docker.py").stdout)
    )
    params: JsonObject = {
        "job": "e2e-checkout",
        "snippet": verifier.original,
        "log": f"FAILED {TARGET}::test_order_ready_banner - {FAILURE}",
    }
    case.runner.expected_params = params
    case.runner.answer = parse_json_object(json.loads(WAIT))
    repositories = {"checkout": str(directory)}
    intake = await deploy_intake(
        case,
        preparer,
        client,
        signer,
        storage_dir,
        secrets,
        name=GRAPH,
        document=document,
        repositories=repositories,
        params=params,
    )
    version = intake.version
    async with intake.serve() as site:
        for name in ("other", "incoming"):
            binding = await site.http.put(
                BASE + "/triggers/webhooks/" + name, headers=intake.operator
            )
            assert binding.status_code == 200, binding.text
            binding_id = binding.json()["items"][0]["binding_id"]
            install(secrets, binding_id)
    async with service.database.read_snapshot() as reader:
        owner = await reader.scalar(
            select(trigger_binding.c.spec["owner"].as_string()).where(
                trigger_binding.c.id == binding_id
            )
        )
    assert isinstance(owner, str)
    label = RepairLabel.model_validate(
        LABEL | {"binding_id": binding_id, "owner_id": owner}
    )
    raw = json.dumps(
        {
            "graph_version": version,
            "repo": "checkout",
            "base_commit": base,
            "path": TARGET,
            "check_socket": str(verifier.path.resolve()),
            "check_sha256": verifier.digest,
        }
    )
    plan = read_repair(
        raw, repositories, os.get_exec_path(), label=label.model_dump_json()
    )
    key = repair_key(version, "checkout", base, TARGET, verifier.digest)
    return Delivery(
        intake, plan, label, label_delivery(key, label), key, directory, raw
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("team_harness", ["codex"])
async def test_only_one_signed_label_runs_even_after_default_changes(
    delivery: Delivery,
) -> None:
    intake, plan = delivery.intake, delivery.plan
    label = delivery.label
    expected = canonical_bytes(
        {"repair": delivery.manual_key, "label": label.model_dump(mode="json")}
    )
    async with intake.serve(plan) as site:
        child(intake.document, "graph")["overlap"] = "skip"
        deployed = await site.http.post(
            BASE + "/versions",
            headers=intake.operator,
            json={"graph": GRAPH, "ir": intake.document, "resources": []},
        )
        assert deployed.status_code == 201, deployed.text
        assert deployed.json()["graph_version_id"] != intake.version

        manual = await site.http.post(
            BASE + "/runs",
            headers=intake.operator | {"idempotency-key": delivery.manual_key},
            json={"graph_version": intake.version, "params": intake.params},
        )
        other = await delivery.send(site, route=HOOK.replace("incoming", "other"))
        wrong = await delivery.send(site, message="another")
        attempts = await asyncio.gather(delivery.send(site), delivery.send(site))
        changed = await delivery.send(site, params=intake.params | {"log": "changed"})
        async with intake.case.service.database.read_snapshot() as reader:
            saved = (
                await reader.execute(
                    select(run.c.graph_version_id, run.c.trigger, run.c.idempotency_key)
                )
            ).one()
            receipt = (
                await reader.execute(
                    select(inbound_event.c.auth_kind, inbound_event.c.id)
                )
            ).one()

    assert delivery.message == "repair-" + sha256(expected).hexdigest()
    assert plan.key == webhook_key(label.binding_id, delivery.message)
    assert manual.status_code == other.status_code == wrong.status_code == 403
    assert sorted(r.status_code for r in attempts) == [200, 201], [
        r.text for r in attempts
    ]
    assert attempts[0].json() == attempts[1].json()
    assert changed.status_code == 409
    assert saved.graph_version_id == plan.version_id
    assert saved.idempotency_key == plan.key
    assert saved.trigger == {
        "kind": "webhook",
        "binding_id": label.binding_id,
        "occurrence_key": receipt.id,
        "overlap": "queue",
    }
    assert receipt.auth_kind == "hmac"


async def claim_repair(site: Site, intake: Intake, run_id: str) -> DockerRun:
    case = intake.case
    assert intake.settings.worker_binding is not None
    config = intake.settings.worker_binding.docker
    assert config is not None
    worker = case.runner.worker
    query = WorkerClaimRequest(
        runtime="docker",
        incarnation_id=worker.incarnation_id,
        execution_domain_id=config.runtime.execution_domain_id,
        claim_id=case.service.identifiers.new(),
        max=1,
    )
    scheduler = site.apps.scheduler
    assert scheduler is not None
    await scheduler.recover()
    async with asyncio.timeout(30), asyncio.TaskGroup() as tasks:
        tasks.create_task(scheduler.run())
        try:
            while True:
                response = await site.worker.post(
                    f"/api/v1/workers/{worker.name}/claims",
                    json=query.model_dump(mode="json"),
                )
                assert response.status_code == 200, response.text
                claim = WorkerClaimResponse.model_validate_json(response.content).claim
                if claim is not None:
                    break
        finally:
            scheduler.stop()
    payload = prepare_docker_team_request(
        claim,
        config.installation,
        version=config.installation.harness.implementation_version,
        harness=case.service.harness,
    ).payload
    binding = WorkerAgentSealRequest(
        worker_id=worker.name,
        incarnation_id=worker.incarnation_id,
        execution_domain_id=config.runtime.execution_domain_id,
        dispatcher_id=claim.dispatcher_id,
        lease_epoch=claim.lease_epoch,
        request_digest=sha256(payload).hexdigest(),
    )
    return DockerRun(
        case,
        site.http,
        site.worker,
        intake.operator,
        intake.viewer,
        intake.graph_id,
        run_id,
        query,
        claim,
        payload,
        binding,
        intake.settings.worker_binding,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("team_harness", ["codex"])
async def test_request_and_initiator_are_bound_through_review(
    delivery: Delivery,
) -> None:
    intake = delivery.intake
    db = intake.case.service.database
    async with intake.serve(delivery.plan) as site:
        accepted = await delivery.send(site)
        assert accepted.status_code == 201, accepted.text
        attempt = await claim_repair(site, intake, accepted.json()["run_id"])
        review = await pending(attempt)
        item = review.item
        ref = item.target_ref
        assert ref is not None
        wrong_repo = ref.model_copy(update={"repo": "another"})
        wrong_base = ref.model_copy(update={"base_commit": "a" * 64})
        route = f"{PUBLIC}/{item.id}/respond"
        answer = {"decision": "approve", "revision": review.revision}
        async with db.read_snapshot() as reader:
            trigger = parse_json_object(await reader.scalar(select(run.c.trigger)))

        valid = repair_evidence_matches(item)
        unexpected = [
            repair_evidence_matches(item.model_copy(update={"target_ref": altered}))
            for altered in (wrong_repo, wrong_base)
        ]
        own = await site.http.post(route, headers=intake.operator, json=answer)
        async with db.transaction() as writer:
            await writer.execute(
                update(run).values(
                    trigger=trigger
                    | {"binding_id": intake.case.service.identifiers.new()}
                )
            )
        tampered = await site.http.post(route, headers=intake.viewer, json=answer)
        async with db.transaction() as writer:
            await writer.execute(
                update(run).values(trigger=trigger | {"overlap": "skip"})
            )
        mismatch = await site.http.post(route, headers=intake.viewer, json=answer)
        async with db.transaction() as writer:
            await writer.execute(update(run).values(trigger=trigger))
        approved = await site.http.post(route, headers=intake.viewer, json=answer)

    assert valid
    assert not any(unexpected)
    assert own.status_code == 403
    assert tampered.status_code == 409, tampered.text
    assert mismatch.status_code == 409, mismatch.text
    assert approved.status_code == 200, approved.text
    assert item.form["request"] == {
        key: str(value) for key, value in delivery.label.model_dump(mode="json").items()
    }
    assert (
        item.bound_digests["repair.form"]
        == sha256(canonical_json(item.form).encode()).hexdigest()
    )
    assert (
        item.bound_digests["repair.initiator"]
        == sha256(delivery.label.owner_id.encode()).hexdigest()
    )
    assert intake.case.runner.turns == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("team_harness", ["codex"])
async def test_rechecks_binding_and_operator_during_reproduction_and_replay(
    delivery: Delivery,
) -> None:
    intake = delivery.intake
    db = intake.case.service.database
    membership = update(team_membership).where(
        team_membership.c.namespace_id == intake.case.service.namespace_id
    )
    attempts = 0

    async def reproduce() -> bool:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return False
        if attempts == 2:
            async with db.transaction() as writer:
                await writer.execute(membership.values(operator=False))
        return await delivery.plan.reproduce()

    async with intake.serve(replace(delivery.plan, reproduce=reproduce)) as site:
        baseline = await delivery.send(site)
        revoked = await delivery.send(site)
        async with db.transaction() as writer:
            await writer.execute(membership.values(operator=True))
            assert await writer.scalar(select(inbound_event.c.id)) is None
        accepted = await delivery.send(site)
        paused = await site.http.post(MANAGE + "/pause", headers=intake.operator)
        hidden = await delivery.send(site)
        resumed = await site.http.post(MANAGE + "/resume", headers=intake.operator)
        rebound = await site.http.put(MANAGE, headers=intake.viewer)
        foreign = await delivery.send(site)
        restored = await site.http.put(MANAGE, headers=intake.operator)
        replay = await delivery.send(site)
        await intake.case.enable(intake.graph_id, False)
        disabled = await delivery.send(site)
        await intake.case.enable(intake.graph_id, True)
        async with db.transaction() as writer:
            await writer.execute(
                update(api_token)
                .where(api_token.c.id == intake.case.credential.principal.token_id)
                .values(runtime="local")
            )
        unavailable = await delivery.send(site)

    assert baseline.status_code == revoked.status_code == 403
    assert accepted.status_code == 201, accepted.text
    assert paused.status_code == resumed.status_code == 200
    assert rebound.status_code == restored.status_code == 200
    assert hidden.status_code == foreign.status_code == 403
    assert replay.status_code == 200
    assert replay.json() == accepted.json()
    assert disabled.status_code == unavailable.status_code == 403
    assert attempts == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("team_harness", ["codex"])
async def test_server_requires_label_dependencies_and_matching_repository(
    tmp_path: Path, case: TeamCase, verifier: Server, peer: Peer
) -> None:
    directory, base = checkout(tmp_path, verifier.original)
    tls = write_tls_material(tmp_path)
    config = docker_configuration(case)
    worker = tmp_path / "worker.json"
    worker.write_text(config.model_dump_json())
    hooks = tmp_path / "hooks"
    hooks.mkdir(mode=0o700)
    pin = {
        "graph_version": "gv_" + case.service.identifiers.new(),
        "repo": "checkout",
        "base_commit": base,
        "path": TARGET,
        "check_socket": str(verifier.path.resolve()),
        "check_sha256": verifier.digest,
    }
    destination = DESTINATION | {
        "mode": "github",
        "repository_id": LABEL["repository_id"],
    }
    environment = {
        "KORA_DATABASE_URL": f"sqlite+aiosqlite:///{tmp_path / 'team.sqlite'}",
        "KORA_TEAM_STORAGE_DIR": str(tmp_path / "staging"),
        "KORA_TEAM_HTTPS_ORIGIN": "https://127.0.0.1:8443",
        "KORA_TEAM_TLS_CERT_FILE": str(tls.cert_file),
        "KORA_TEAM_TLS_KEY_FILE": str(tls.key_file),
        "PATH": os.environ["PATH"],
        "KORA_TEAM_WORKER_ID": config.runtime.worker_id,
        "KORA_TEAM_WORKER_INCARNATION_ID": config.runtime.incarnation_id,
        "KORA_TEAM_WORKER_EXECUTION_DOMAIN_ID": config.runtime.execution_domain_id,
        "KORA_TEAM_WORKER_HARNESS": config.harness,
        "KORA_TEAM_WORKER_PORT": "8444",
        "KORA_TEAM_DOCKER_CONFIG": str(worker),
        "KORA_TEAM_REVIEW_REPOSITORIES": json.dumps({"checkout": str(directory)}),
        "KORA_TEAM_OIDC_ISSUER": "https://issuer.test",
        "KORA_TEAM_OIDC_CLIENT_ID": "test",
        "KORA_TEAM_OIDC_AUTH_ENDPOINT": "https://issuer.test/login",
        "KORA_TEAM_OIDC_TOKEN_ENDPOINT": "https://issuer.test/token",
        "KORA_TEAM_OIDC_PUBLIC_KEY_FILE": str(tls.cert_file),
        "KORA_TEAM_WEBHOOK_SECRETS": str(hooks),
        "KORA_TEAM_REPAIR": json.dumps(pin),
        "KORA_TEAM_REPAIR_LABEL": json.dumps(LABEL),
    }
    publication = json.dumps({"socket": str(peer.path), "target": destination})
    with_publisher = environment | {"KORA_TEAM_REPAIR_PUBLISHER": publication}
    invalid = [
        {key: value for key, value in environment.items() if key != omitted}
        for omitted in ("KORA_TEAM_REPAIR", "KORA_TEAM_WEBHOOK_SECRETS")
    ]
    invalid.extend(
        (
            environment
            | {"KORA_TEAM_REPAIR": json.dumps(pin | {"path": "tests/other.py"})},
            environment
            | {
                "KORA_TEAM_REPAIR": json.dumps(pin | {"repo": "other"}),
                "KORA_TEAM_REVIEW_REPOSITORIES": json.dumps({"other": str(directory)}),
            },
            environment
            | {"KORA_TEAM_REPAIR": json.dumps(pin | {"base_commit": "a" * 64})},
            environment
            | {"KORA_TEAM_REPAIR_LABEL": '{"attempt":1,' + json.dumps(LABEL)[1:]},
            with_publisher
            | {"KORA_TEAM_REPAIR_LABEL": json.dumps(LABEL | {"repository_id": 101})},
        )
    )

    plan = read_team_server_settings(with_publisher).repair
    for settings in invalid:
        with pytest.raises(TeamServerConfigError, match="invalid_repair_configuration"):
            read_team_server_settings(settings)

    assert plan is not None
    assert plan.label == RepairLabel.model_validate(LABEL)
    assert plan.publisher is not None
    with pytest.raises(BlockingIOError):
        peer.listener.accept()
