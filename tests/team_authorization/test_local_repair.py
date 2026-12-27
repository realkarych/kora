import asyncio
import json
import os
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

import pytest
import pytest_asyncio
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey
from sqlalchemy import select, update

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.db.tables import approval_request, graph, team_membership
from kora.db.tables import run as runs
from kora.engine.repair_plan import RepairPlan
from kora.engine.staging_maintenance import StagingMaintenance
from kora.engine.team_execution import TeamExecution
from kora.ir.json import JsonObject, parse_json_object
from kora.models.graphs import DeployResponse
from kora.models.inbox import BoundInboxPage, BoundInboxReview
from kora.models.runs import AcceptedRun
from kora.plugins.authentication.oidc_identity import OidcClient
from kora.plugins.vcs.git import GitHeadReader
from kora.standalone.local_repair import read_repair, repair_key
from kora.standalone.team_server import TeamServerConfigError, read_team_server_settings
from tests.api.deployment_cases import preparer
from tests.api.support import api_capture, storage_dir
from tests.api.test_console_bound_inbox import PUBLIC
from tests.cli.test_flaky_test_example import EXAMPLE, FAILURE
from tests.cli.test_flaky_verifier import SLEEP, WAIT, Server, cli, verifier
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.authentication.test_oidc import client, signer
from tests.plugins.vcs.git_support import git
from tests.team_authorization.test_team_docker_admission import (
    DockerListener,
    DockerRun,
    docker_configuration,
    docker_listener,
    docker_scenario,
)
from tests.team_authorization.test_team_server_cli_and_worker import (
    _base_server_env,
    write_tls_material,
)
from tests.team_authorization.test_team_worker import TeamCase, case

__all__ = [
    "api_capture",
    "case",
    "client",
    "preparer",
    "signer",
    "storage_dir",
    "verifier",
]

GRAPH = "review_checkout_repair"
BASE = f"/api/v1/namespaces/default/graphs/{GRAPH}"
TARGET = "tests/test_checkout.py"


@dataclass(frozen=True)
class Practice:
    home: Path
    directory: Path
    base: str
    params: JsonObject
    plan: RepairPlan
    run: DockerRun
    team: TeamExecution

    async def settle(self) -> str:
        run_id = self.run.run_id.removeprefix("run_")
        service = self.run.case.service
        limits = service.profile.limits
        maintenance = StagingMaintenance(
            service.database,
            limits.expiry,
            limits.snapshot.sources.attempt_row,
            service.clock.now,
            service.identifiers,
            "docker",
            team=self.team,
            team_agent=True,
        )
        await maintenance.settle_marked(
            run_id,
            deadline=asyncio.get_running_loop().time() + 5,
            stopped=lambda: False,
        )
        async with service.database.read_snapshot() as reader:
            status = await reader.scalar(
                select(runs.c.status).where(runs.c.id == run_id)
            )
        assert isinstance(status, str)
        return status


def checkout(home: Path, source: str) -> tuple[Path, str]:
    work = home / "developer"
    (work / "tests").mkdir(parents=True)
    (work / TARGET).write_text(source)
    git(home, "init", "--initial-branch=main", cwd=work)
    git(home, "add", TARGET, cwd=work)
    git(home, "commit", "-m", "Checkout at baseline", cwd=work)
    base = git(home, "rev-parse", "HEAD", cwd=work)
    directory = home / "private.git"
    git(home, "clone", "--bare", "--no-local", str(work), str(directory))
    git(home, "remote", "remove", "origin", cwd=directory)
    return directory, base


@pytest_asyncio.fixture
async def practice(
    case: TeamCase,
    preparer: DeploymentPreparer,
    client: OidcClient,
    signer: RSAPrivateKey,
    storage_dir: Path,
    verifier: Server,
    tmp_path: Path,
) -> AsyncGenerator[Practice]:
    directory, base = checkout(tmp_path, verifier.original)
    config = docker_configuration(case)
    service = case.service
    compiled = cli(tmp_path, script=EXAMPLE / "export_docker.py")
    assert compiled.returncode == 0, compiled.stderr
    document = parse_json_object(json.loads(compiled.stdout))
    async with service.database.transaction() as writer:
        await writer.execute(
            update(team_membership)
            .where(team_membership.c.namespace_id == service.namespace_id)
            .values(approve=True, transcripts=True)
        )
    async with docker_listener(
        case, preparer, client, signer, storage_dir, config
    ) as initial:
        deployed = await initial.browser.post(
            BASE + "/versions",
            json={"graph": GRAPH, "ir": document, "resources": []},
            headers=initial.operator,
        )
        assert deployed.status_code == 201, deployed.text
        version = DeployResponse.model_validate_json(deployed.content).graph_version_id
        async with service.database.read_snapshot() as reader:
            graph_id = await reader.scalar(
                select(graph.c.id).where(graph.c.name == GRAPH)
            )
        assert isinstance(graph_id, str)
        await case.enable(graph_id, True)
    repositories = {"checkout": str(directory)}
    settings = json.dumps(
        {
            "graph_version": version,
            "repo": "checkout",
            "base_commit": base,
            "path": TARGET,
            "check_socket": str(verifier.path.resolve()),
            "check_sha256": verifier.digest,
        }
    )
    heads = GitHeadReader.for_repositories(repositories, os.get_exec_path())
    plan = read_repair(settings, repositories, os.get_exec_path())
    params: JsonObject = {
        "job": "e2e-checkout",
        "snippet": verifier.original,
        "log": f"FAILED {TARGET}::test_order_ready_banner - {FAILURE}",
    }
    case.runner.expected_params = params
    case.runner.answer = parse_json_object(json.loads(WAIT))

    profiles: list[TeamExecution] = []

    async def start(site: DockerListener) -> tuple[str, str]:
        assert site.apps.deployment is not None
        assert site.apps.deployment.team_execution is not None
        profiles.append(site.apps.deployment.team_execution)
        body = {"params": params, "graph_version": version}
        headers = {**site.operator, "idempotency-key": plan.key}
        response = await site.browser.post(BASE + "/runs", headers=headers, json=body)
        assert response.status_code == 201, response.text
        return graph_id, AcceptedRun.model_validate_json(response.content).run_id

    async with docker_scenario(
        case,
        preparer,
        client,
        signer,
        storage_dir,
        config,
        heads=heads,
        repair=plan,
        start=start,
    ) as run:
        yield Practice(tmp_path, directory, base, params, plan, run, profiles[0])


async def complete(run: DockerRun) -> None:
    seal = await run.seal()
    assert seal.status_code == 200, seal.text
    result = await run.result()
    stopped = await run.heartbeat(run.closure())
    assert stopped.status_code == 200, stopped.text
    response = await run.complete(result=result)
    assert response.status_code == 200, response.text


async def queue(run: DockerRun) -> BoundInboxPage:
    page = await run.browser.get(PUBLIC, headers=run.viewer)
    assert page.status_code == 200, page.text
    return BoundInboxPage.model_validate_json(page.content)


async def pending(run: DockerRun) -> BoundInboxReview:
    await complete(run)
    (item,) = (await queue(run)).items
    detail = await run.browser.get(f"{PUBLIC}/{item.id}", headers=run.viewer)
    assert detail.status_code == 200, detail.text
    return BoundInboxReview.model_validate_json(detail.content)


@pytest.mark.asyncio
@pytest.mark.parametrize("team_harness", ["codex"])
async def test_review_a_verified_local_commit(
    practice: Practice, verifier: Server
) -> None:
    p = practice
    run = p.run
    review = await pending(run)
    item = review.item
    path = f"{PUBLIC}/{item.id}/respond"
    answer = {"decision": "approve", "revision": review.revision}

    visible = await run.browser.get(f"{PUBLIC}/{item.id}", headers=run.operator)
    own = await run.browser.post(path, headers=run.operator, json=answer)
    external = await run.browser.post(path, headers=run.viewer, json=answer)
    replay = await run.browser.post(path, headers=run.viewer, json=answer)

    assert visible.status_code == 200
    assert own.status_code == 403, own.text
    assert external.status_code == 200, external.text
    assert replay.status_code == 409
    assert external.json()["status"] == "approved"
    assert await p.settle() == "succeeded"
    assert external.json()["bound_commit_sha"] == item.bound_commit_sha
    assert item.run_id == run.run_id
    assert item.target_ref is not None
    assert item.target_ref.changed_paths == (TARGET,)
    assert item.target_ref.pushed_by.kind == "local_service"
    assert item.target_ref.base_commit == p.base
    assert item.bound_digests["repair.check"] == verifier.digest
    diff = item.form["diff"]
    assert isinstance(diff, str)
    assert "+    order.wait_for_update(timeout=4)" in diff
    assert sha256(diff.encode()).hexdigest() == item.bound_digests["repair.diff"]
    assert (
        git(p.home, "rev-parse", item.target_ref.branch, cwd=p.directory)
        == item.bound_commit_sha
    )
    assert git(p.home, "rev-parse", "main", cwd=p.directory) == p.base
    assert git(p.home, "rev-parse", "HEAD", cwd=p.home / "developer") == p.base
    assert (p.home / "developer" / TARGET).read_text() == verifier.original
    assert await queue(run) == BoundInboxPage(items=(), next_cursor=None)
    assert run.case.runner.turns == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("team_harness", ["codex"])
async def test_rejected_sleep_never_writes_a_commit_or_opens_an_approval(
    practice: Practice,
) -> None:
    p = practice
    run = p.run
    run.case.runner.answer = parse_json_object(json.loads(SLEEP))

    await complete(run)
    page = await queue(run)

    assert not page.items
    assert await p.settle() == "failed"
    assert (
        git(p.home, "branch", "--format=%(refname)", cwd=p.directory)
        == "refs/heads/main"
    )
    assert run.case.runner.turns == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("team_harness", ["codex"])
@pytest.mark.parametrize(
    "action", ["reject", "expire", "moved", "deleted", "revoked", "changed", "cancel"]
)
async def test_failed_decisions_never_approve_the_local_change(
    practice: Practice, action: str
) -> None:
    p, run = practice, practice.run
    service = run.case.service
    review = await pending(run)
    item = review.item
    assert item.target_ref is not None
    path = f"{PUBLIC}/{item.id}/respond"
    answer = {
        "decision": "reject" if action == "reject" else "approve",
        "revision": review.revision,
    }
    if action == "expire":
        assert item.deadline is not None
        assert isinstance(service.clock, AuthorityClock)
        service.clock.moment = item.deadline
    elif action in ("moved", "deleted"):
        ref = "refs/heads/" + item.target_ref.branch
        args = ("-d", ref) if action == "deleted" else (ref, p.base)
        git(p.home, "update-ref", *args, cwd=p.directory)
    elif action == "revoked":
        async with service.database.transaction() as writer:
            await writer.execute(
                update(team_membership)
                .where(team_membership.c.owner_id == run.case.colleague)
                .values(approve=False)
            )
    elif action == "changed":
        async with service.database.transaction() as writer:
            await writer.execute(
                update(approval_request)
                .where(approval_request.c.id == item.id)
                .values(form={**item.form, "diff": "altered"})
            )
    elif action == "cancel":
        cancelled = await run.cancel()
        assert cancelled.status_code == 200, cancelled.text

    if action == "expire":
        assert await p.settle() == "failed"
    response = await run.browser.post(path, headers=run.viewer, json=answer)
    async with service.database.read_snapshot() as reader:
        status = await reader.scalar(
            select(approval_request.c.status).where(approval_request.c.id == item.id)
        )

    assert status != "approved"
    if action == "reject":
        assert response.status_code == 200
        assert status == "rejected"
        assert await p.settle() == "failed"
    elif action in ("moved", "deleted"):
        assert response.status_code == 409, response.text
        assert status == "invalidated"
        assert await p.settle() == "failed"
    elif action == "expire":
        assert status == "expired"
        assert response.status_code == 409, response.text
    elif action == "cancel":
        assert response.status_code == 409
        assert status == "invalidated"
        assert await p.settle() == "cancelled"
    else:
        assert response.status_code == (403 if action == "revoked" else 409)
        assert status == "pending"
    assert git(p.home, "rev-parse", "main", cwd=p.directory) == p.base


@pytest.mark.asyncio
@pytest.mark.parametrize("team_harness", ["codex"])
async def test_version_and_request_key_bind_one_attempt_and_replay(
    practice: Practice,
) -> None:
    p, run = practice, practice.run
    version = "gv_" + p.plan.version_id
    params = {"params": p.params, "graph_version": version}
    headers = {**run.operator, "idempotency-key": p.plan.key}
    await complete(run)

    repeated = await run.browser.post(BASE + "/runs", headers=headers, json=params)
    changed = await run.browser.post(
        BASE + "/runs",
        headers=headers,
        json={**params, "params": {**p.params, "log": "another failure"}},
    )
    fresh = await run.browser.post(
        BASE + "/runs", headers={**headers, "idempotency-key": "another"}, json=params
    )
    default = await run.browser.post(
        BASE + "/runs", headers=run.operator, json={"params": p.params}
    )

    assert repeated.status_code == 200
    assert repeated.json()["run_id"] == run.run_id
    assert changed.status_code == 409
    assert fresh.status_code == default.status_code == 403
    assert run.case.runner.turns == 1
    assert len((await queue(run)).items) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("team_harness", ["codex"])
async def test_repair_is_an_explicit_server_binding(
    tmp_path: Path, case: TeamCase, verifier: Server
) -> None:
    directory, base = checkout(tmp_path, verifier.original)
    tls = write_tls_material(tmp_path)
    config = docker_configuration(case)
    path = tmp_path / "worker.json"
    path.write_text(config.model_dump_json())
    version = "gv_" + case.service.identifiers.new()
    pin = {
        "graph_version": version,
        "repo": "checkout",
        "base_commit": base,
        "path": TARGET,
        "check_socket": str(verifier.path.resolve()),
        "check_sha256": verifier.digest,
    }
    environment = {
        **_base_server_env(tmp_path, tls, 8443),
        "PATH": os.environ["PATH"],
        "KORA_TEAM_WORKER_ID": config.runtime.worker_id,
        "KORA_TEAM_WORKER_INCARNATION_ID": config.runtime.incarnation_id,
        "KORA_TEAM_WORKER_EXECUTION_DOMAIN_ID": config.runtime.execution_domain_id,
        "KORA_TEAM_WORKER_HARNESS": config.harness,
        "KORA_TEAM_WORKER_PORT": "8444",
        "KORA_TEAM_DOCKER_CONFIG": str(path),
        "KORA_TEAM_REVIEW_REPOSITORIES": json.dumps({"checkout": str(directory)}),
        "KORA_TEAM_OIDC_ISSUER": "https://issuer.test",
        "KORA_TEAM_OIDC_CLIENT_ID": "test",
        "KORA_TEAM_OIDC_AUTH_ENDPOINT": "https://issuer.test/login",
        "KORA_TEAM_OIDC_TOKEN_ENDPOINT": "https://issuer.test/token",
        "KORA_TEAM_OIDC_PUBLIC_KEY_FILE": str(tls.cert_file),
    }
    setting = "KORA_TEAM_REPAIR"
    enabled = {**environment, setting: json.dumps(pin)}

    default = read_team_server_settings(environment)
    plan = read_team_server_settings(enabled).repair
    mismatch = read_team_server_settings(
        {**enabled, setting: json.dumps({**pin, "check_sha256": "0" * 64})}
    ).repair

    assert default.review_heads is not None
    assert default.repair is None
    assert plan is not None
    assert await plan.reproduce()
    assert plan.key == repair_key(version, "checkout", base, TARGET, verifier.digest)
    assert mismatch is not None
    assert not await mismatch.reproduce()
    assert mismatch.key != plan.key
    for changes in (
        {"repo": "unregistered"},
        {"path": "../other"},
        {"base_commit": "HEAD"},
        {"graph_version": "latest"},
        {"check_socket": "relative"},
        {"check_sha256": "no"},
        {"shell": True},
    ):
        with pytest.raises(TeamServerConfigError, match="invalid_repair_configuration"):
            read_team_server_settings(
                {**environment, setting: json.dumps({**pin, **changes})}
            )
    for excluded in ("KORA_TEAM_DOCKER_CONFIG", "KORA_TEAM_REVIEW_REPOSITORIES"):
        with pytest.raises(TeamServerConfigError, match="invalid_repair_configuration"):
            read_team_server_settings(
                {k: v for k, v in enabled.items() if k != excluded}
            )
    with pytest.raises(TeamServerConfigError, match="review_requires_oidc"):
        read_team_server_settings(
            {k: v for k, v in enabled.items() if not k.startswith("KORA_TEAM_OIDC_")}
        )
    assert (
        git(tmp_path, "branch", "--format=%(refname)", cwd=directory)
        == "refs/heads/main"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("team_harness", ["codex"])
async def test_competing_completions_do_not_fail_the_verifying_attempt(
    practice: Practice,
) -> None:
    run = practice.run
    assert (await run.seal()).status_code == 200
    result = await run.result()
    assert (await run.heartbeat(run.closure())).status_code == 200

    first, second = await asyncio.gather(
        run.complete(result=result), run.complete(result=result)
    )
    page = await queue(run)

    assert sorted((first.status_code, second.status_code)) == [200, 409]
    assert len(page.items) == 1
    assert run.case.runner.turns == 1
