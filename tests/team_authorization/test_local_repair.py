import asyncio
import json
import os
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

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
from tests.cli.test_checkout_label import INTAKE, prepare
from tests.cli.test_flaky_learning import CHECK, PROPOSAL
from tests.cli.test_flaky_test_example import EXAMPLE, FAILURE
from tests.cli.test_flaky_verifier import SLEEP, WAIT, Server, cli, running, verifier
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.authentication.test_oidc import client, signer
from tests.plugins.vcs.git_support import git
from tests.standalone.repair_socket import Peer, encode, peer, receive
from tests.standalone.test_repair_publisher import TARGET as PUBLISH_TARGET
from tests.team_authorization.test_team_docker_admission import (
    DockerListener,
    DockerRun,
    docker_configuration,
    docker_listener,
    docker_scenario,
)
from tests.team_authorization.test_team_server_cli_and_worker import (
    write_tls_material,
)
from tests.team_authorization.test_team_worker import TeamCase, case

__all__ = [
    "api_capture",
    "case",
    "client",
    "peer",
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

    async def settle(self, *, stopped: Callable[[], bool] = lambda: False) -> str:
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
            stopped=stopped,
        )
        async with service.database.read_snapshot() as reader:
            status = await reader.scalar(
                select(runs.c.status).where(runs.c.id == run_id)
            )
        assert isinstance(status, str)
        return status


def checkout(home: Path, source: str, target: str = TARGET) -> tuple[Path, str]:
    work = home / "developer"
    (work / target).parent.mkdir(parents=True)
    (work / target).write_text(source)
    git(home, "init", "--initial-branch=main", cwd=work)
    git(home, "add", target, cwd=work)
    git(home, "commit", "-m", "Checkout at baseline", cwd=work)
    base = git(home, "rev-parse", "HEAD", cwd=work)
    directory = home / "private.git"
    git(home, "clone", "--bare", "--no-local", str(work), str(directory))
    git(home, "remote", "remove", "origin", cwd=directory)
    return directory, base


class BaselineRefused(Exception):
    pass


@asynccontextmanager
async def practice_flow(
    case: TeamCase,
    preparer: DeploymentPreparer,
    client: OidcClient,
    signer: RSAPrivateKey,
    storage_dir: Path,
    verifier: Server,
    tmp_path: Path,
    *,
    learning: bool = False,
    wrong_original: bool = False,
    labelled: bool = False,
    publisher: Callable[[Path, str, str], Awaitable[str]] | None = None,
) -> AsyncGenerator[Practice]:
    target = PROPOSAL["file"] if learning else TARGET
    name = "review_checkout_learning" if learning else GRAPH
    route = f"/api/v1/namespaces/default/graphs/{name}"
    args = ("--learning",) if learning else ()
    source = verifier.original + ("\n" if wrong_original else "")
    directory, base = checkout(tmp_path, source, target)
    config = docker_configuration(case)
    service = case.service
    compiled = cli(tmp_path, *args, script=EXAMPLE / "export_docker.py")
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
            route + "/versions",
            json={"graph": name, "ir": document, "resources": []},
            headers=initial.operator,
        )
        assert deployed.status_code == 201, deployed.text
        version = DeployResponse.model_validate_json(deployed.content).graph_version_id
        async with service.database.read_snapshot() as reader:
            graph_id = await reader.scalar(
                select(graph.c.id).where(graph.c.name == name)
            )
        assert isinstance(graph_id, str)
        await case.enable(graph_id, True)
    repositories = {"checkout": str(directory)}
    settings = json.dumps(
        {
            "graph_version": version,
            "repo": "checkout",
            "base_commit": base,
            "path": target,
            "check_socket": str(verifier.path.resolve()),
            "check_sha256": verifier.digest,
        }
    )
    heads = GitHeadReader.for_repositories(repositories, os.get_exec_path())
    publication = await publisher(directory, base, target) if publisher else None
    plan = read_repair(
        settings, repositories, os.get_exec_path(), publication=publication
    )
    params: JsonObject = {
        "job": "e2e-checkout",
        "snippet": verifier.original,
        "log": f"FAILED {TARGET}::test_order_ready_banner - {FAILURE}",
    }
    if learning:
        params = {"confirmed_case": "checkout_sleep_2"}
        case.runner.answer = parse_json_object(PROPOSAL)
    else:
        case.runner.answer = parse_json_object(json.loads(WAIT))
    case.runner.expected_params = params

    profiles: list[TeamExecution] = []

    async def start(site: DockerListener) -> tuple[str, str]:
        assert site.apps.deployment is not None
        assert site.apps.deployment.team_execution is not None
        profiles.append(site.apps.deployment.team_execution)
        body = {"params": params, "graph_version": version}
        headers = {**site.operator, "idempotency-key": plan.key}
        if labelled:
            request = prepare(
                tmp_path,
                (INTAKE / "github.json").read_bytes(),
                settings=parse_json_object(json.loads(settings)),
                confirmation={"head_sha": base},
            )
            assert request.returncode == 0, request.stderr
            trusted = parse_json_object(json.loads(request.stdout))
            assert trusted == {"body": body, "key": plan.key}
            body = parse_json_object(trusted["body"])
        response = await site.browser.post(route + "/runs", headers=headers, json=body)
        if wrong_original:
            assert response.status_code == 403, response.text
            async with service.database.read_snapshot() as reader:
                assert await reader.scalar(select(runs.c.id)) is None
            raise BaselineRefused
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
    async with practice_flow(
        case, preparer, client, signer, storage_dir, verifier, tmp_path
    ) as value:
        yield value


@pytest_asyncio.fixture
async def labelled_repair(
    case: TeamCase,
    preparer: DeploymentPreparer,
    client: OidcClient,
    signer: RSAPrivateKey,
    storage_dir: Path,
    verifier: Server,
    tmp_path: Path,
) -> AsyncGenerator[Practice]:
    async with practice_flow(
        case, preparer, client, signer, storage_dir, verifier, tmp_path, labelled=True
    ) as value:
        yield value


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
    labelled_repair: Practice, verifier: Server
) -> None:
    p = labelled_repair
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
        if action == "changed":
            (unavailable,) = (await queue(run)).items
            assert unavailable.form == {"kind": "unavailable"}
            fresh = await run.browser.post(
                path,
                headers=run.viewer,
                json={**answer, "revision": unavailable.revision()},
            )
            assert fresh.status_code == 409
            assert item.deadline is not None
            assert isinstance(service.clock, AuthorityClock)
            service.clock.moment = item.deadline
            assert await p.settle() == "failed"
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


def _repair_environment(
    tmp_path: Path, case: TeamCase, verifier: Server
) -> tuple[dict[str, str], dict[str, str], Path]:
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
        "KORA_TEAM_DOCKER_CONFIG": str(path),
        "KORA_TEAM_REVIEW_REPOSITORIES": json.dumps({"checkout": str(directory)}),
        "KORA_TEAM_OIDC_ISSUER": "https://issuer.test",
        "KORA_TEAM_OIDC_CLIENT_ID": "test",
        "KORA_TEAM_OIDC_AUTH_ENDPOINT": "https://issuer.test/login",
        "KORA_TEAM_OIDC_TOKEN_ENDPOINT": "https://issuer.test/token",
        "KORA_TEAM_OIDC_PUBLIC_KEY_FILE": str(tls.cert_file),
    }
    return environment, pin, directory


@pytest.mark.asyncio
@pytest.mark.parametrize("team_harness", ["codex"])
async def test_repair_is_an_explicit_server_binding(
    tmp_path: Path, case: TeamCase, verifier: Server
) -> None:
    environment, pin, directory = _repair_environment(tmp_path, case, verifier)
    version, base = pin["graph_version"], pin["base_commit"]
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
    assert plan.publisher is None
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
async def test_publisher_requires_a_separate_explicit_binding(
    tmp_path: Path, case: TeamCase, verifier: Server, peer: Peer
) -> None:
    environment, pin, _ = _repair_environment(tmp_path, case, verifier)
    enabled = {**environment, "KORA_TEAM_REPAIR": json.dumps(pin)}
    setting = "KORA_TEAM_REPAIR_PUBLISHER"
    socket = str(peer.path)
    binding = {"socket": socket, "target": PUBLISH_TARGET}

    for mode in ("simulation", "github"):
        target = {**PUBLISH_TARGET, "mode": mode}
        configured = json.dumps({**binding, "target": target})
        plan = read_team_server_settings({**enabled, setting: configured}).repair

        assert plan is not None
        assert plan.publisher is not None
        assert plan.publisher.destination == {k: str(v) for k, v in target.items()}
        assert plan.key == repair_key(
            pin["graph_version"],
            "checkout",
            pin["base_commit"],
            TARGET,
            verifier.digest,
        )

    for invalid in (
        "",
        json.dumps({"target": PUBLISH_TARGET}),
        json.dumps({"socket": socket}),
        json.dumps({**binding, "socket": pin["check_socket"]}),
        json.dumps({**binding, "socket": "relative"}),
        json.dumps({**binding, "socket": str(tmp_path / "worker.json")}),
        json.dumps({**binding, "url": "https://elsewhere.test"}),
        json.dumps(binding) + " " * 16384,
        '{"socket":"other",' + json.dumps(binding)[1:],
        *(
            json.dumps({**binding, "target": target})
            for target in (
                {k: v for k, v in PUBLISH_TARGET.items() if k != "mode"},
                {**PUBLISH_TARGET, "mode": "live"},
                {**PUBLISH_TARGET, "repository_id": True},
                {**PUBLISH_TARGET, "token": "unexpected"},
            )
        ),
    ):
        with pytest.raises(TeamServerConfigError, match="invalid_repair_configuration"):
            read_team_server_settings({**enabled, setting: invalid})
    for other in (
        environment,
        {
            **environment,
            "KORA_TEAM_REPAIR": json.dumps({**pin, "base_commit": "a" * 64}),
        },
    ):
        with pytest.raises(TeamServerConfigError, match="invalid_repair_configuration"):
            read_team_server_settings({**other, setting: json.dumps(binding)})
    with pytest.raises(BlockingIOError):
        peer.listener.accept()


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


@pytest.mark.asyncio
@pytest.mark.parametrize("team_harness", ["codex"])
async def test_no_run_or_agent_turn_without_the_confirmed_failure(
    case: TeamCase,
    preparer: DeploymentPreparer,
    client: OidcClient,
    signer: RSAPrivateKey,
    storage_dir: Path,
    verifier: Server,
    tmp_path: Path,
) -> None:
    workflow = practice_flow(
        case,
        preparer,
        client,
        signer,
        storage_dir,
        verifier,
        tmp_path,
        wrong_original=True,
    )

    with pytest.raises(BaselineRefused):
        async with workflow:
            pytest.fail("unexpected worker claim")

    assert case.runner.turns == 0
    assert (
        git(tmp_path, "branch", "--format=%(refname)", cwd=tmp_path / "private.git")
        == "refs/heads/main"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("team_harness", ["codex"])
async def test_separate_change_to_the_graph_reaches_review_without_a_release(
    case: TeamCase,
    preparer: DeploymentPreparer,
    client: OidcClient,
    signer: RSAPrivateKey,
    storage_dir: Path,
    tmp_path: Path,
) -> None:
    digest = cli(tmp_path, "--digest", script=CHECK).stdout.decode().strip()
    original = cli(tmp_path, "--original", script=CHECK).stdout.decode()
    with TemporaryDirectory() as temporary:
        path = Path(temporary).resolve() / "learning.sock"
        checker = Server(path, digest, original)
        with running(path, script=CHECK):
            async with practice_flow(
                case,
                preparer,
                client,
                signer,
                storage_dir,
                checker,
                tmp_path,
                learning=True,
            ) as p:
                run = p.run

                review = await pending(run)
                item = review.item
                response = await run.browser.post(
                    f"{PUBLIC}/{item.id}/respond",
                    headers=run.viewer,
                    json={"decision": "approve", "revision": review.revision},
                )

                assert response.status_code == 200, response.text
                assert await p.settle() == "succeeded"
                assert item.target_ref is not None
                assert item.target_ref.changed_paths == (PROPOSAL["file"],)
                assert item.bound_digests["repair.check"] == digest
                assert "sleep(2) blocked by schema" in str(item.form["verification"])
                assert "stale banner failed the original assertion" in str(
                    item.form["verification"]
                )
                assert '+    action: Literal["wait_for_update"]' in str(
                    item.form["diff"]
                )
                assert git(p.home, "rev-parse", "main", cwd=p.directory) == p.base
                assert (
                    tmp_path / "developer" / PROPOSAL["file"]
                ).read_text() == original


@pytest.mark.asyncio
@pytest.mark.parametrize("team_harness", ["codex"])
@pytest.mark.parametrize("interruption", ["cancel", "revoke", "unavailable"])
async def test_no_new_ref_while_authority_changes_or_verification_breaks(
    case: TeamCase,
    preparer: DeploymentPreparer,
    client: OidcClient,
    signer: RSAPrivateKey,
    storage_dir: Path,
    verifier: Server,
    tmp_path: Path,
    peer: Peer,
    interruption: str,
) -> None:
    loop = asyncio.get_running_loop()
    proxy = Server(peer.path, verifier.digest, verifier.original)

    async def forward_baseline() -> None:
        endpoint, _ = await loop.sock_accept(peer.listener)
        with endpoint:
            request = await receive(endpoint)
            assert request["proposal"] is None
            await loop.sock_sendall(endpoint, verifier.send(encode(request)))

    async with asyncio.timeout(60), asyncio.TaskGroup() as tasks:
        tasks.create_task(forward_baseline())
        async with practice_flow(
            case, preparer, client, signer, storage_dir, proxy, tmp_path
        ) as p:
            run = p.run
            assert (await run.seal()).status_code == 200
            result = await run.result()
            assert (await run.heartbeat(run.closure())).status_code == 200

            submission = tasks.create_task(run.complete(result=result))
            await forward_baseline()
            endpoint, _ = await loop.sock_accept(peer.listener)
            with endpoint:
                request = await receive(endpoint)
                assert isinstance(request["proposal"], str)
                if interruption == "cancel":
                    assert (await run.cancel()).status_code == 200
                elif interruption == "revoke":
                    await case.enable(run.graph_id, False)
                if interruption != "unavailable":
                    await loop.sock_sendall(endpoint, verifier.send(encode(request)))
            response = await submission
            async with case.service.database.read_snapshot() as reader:
                saved = await reader.scalar(select(approval_request.c.id))

            assert saved is None
            assert response.status_code == (409 if interruption == "cancel" else 200), (
                response.text
            )
            assert await p.settle() == (
                "cancelled" if interruption == "cancel" else "failed"
            )
            assert (
                git(tmp_path, "branch", "--format=%(refname)", cwd=p.directory)
                == "refs/heads/main"
            )
            assert case.runner.turns == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("team_harness", ["codex"])
async def test_conflicting_review_branch_never_replaces_another_commit(
    practice: Practice,
) -> None:
    p, run = practice, practice.run
    branch = "refs/heads/kora/review/" + run.run_id.removeprefix("run_")
    git(p.home, "update-ref", branch, p.base, cwd=p.directory)
    assert (await run.seal()).status_code == 200
    result = await run.result()
    assert (await run.heartbeat(run.closure())).status_code == 200

    completion = await run.complete(result=result)
    (item,) = (await queue(run)).items
    decision = await run.browser.post(
        f"{PUBLIC}/{item.id}/respond",
        headers=run.viewer,
        json={"decision": "approve", "revision": item.revision()},
    )

    assert completion.status_code == 409, completion.text
    assert git(p.home, "rev-parse", branch, cwd=p.directory) == p.base
    assert item.bound_commit_sha != p.base
    assert decision.status_code == 409
    assert await p.settle() == "failed"
    assert run.case.runner.turns == 1
