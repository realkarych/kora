import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.client import KoraClient
from kora.client.team_http_worker import TeamHttpWorkerClient
from kora.db.identifiers import IdentifierGenerator
from kora.models.run_result import RunResult
from kora.models.runs import AcceptedRun
from kora.models.worker_claims import WorkerClaim
from kora.observability import ProcessDiagnostics
from kora.plugins.authentication.oidc_identity import OidcClient
from kora.plugins.runtime.docker import BindingState
from kora.protocols.time import Clock
from kora.standalone.team_docker_worker import (
    DockerHost,
    DockerWorkerConfiguration,
    DockerWorkerExecutor,
    open_docker_worker,
)
from kora.standalone.team_harness import TeamHarness
from kora.standalone.team_http_worker_loop import (
    TeamHttpWorkerLoop,
    read_http_worker_settings,
)
from tests.api.deployment_cases import preparer
from tests.api.support import api_capture, storage_dir
from tests.engine.graph_output_cases import child
from tests.plugins.authentication.test_oidc import client, signer
from tests.plugins.runtime.docker.candidate import PI_PROMPT, PROMPT, SCHEMA
from tests.plugins.runtime.docker.claude_peer import claude_request
from tests.plugins.runtime.docker.fake_engine import run_fake_engine
from tests.plugins.runtime.docker.test_runtime import IMAGE_REF
from tests.support.https_fixture import create_authority
from tests.team_authorization.test_team_docker_admission import (
    DockerListener,
    docker_configuration,
    docker_listener,
)
from tests.team_authorization.test_team_docker_attach import NativePeer
from tests.team_authorization.test_team_docker_worker import docker_profile
from tests.team_authorization.test_team_server_cli_and_worker import (
    running_tls_server,
)
from tests.team_authorization.test_team_worker import BASE, TeamCase, case

__all__ = ["api_capture", "case", "client", "preparer", "signer", "storage_dir"]


def probe_configuration(
    case: TeamCase,
    storage_dir: Path,
    socket: Path,
    host: DockerHost,
    image: str,
    harness: TeamHarness | None = None,
) -> DockerWorkerConfiguration:
    base = docker_configuration(case, harness)
    runtime = base.runtime.model_copy(
        update={
            "socket_path": str(socket),
            "state_root": str(storage_dir / "docker-state"),
            "cgroup_root": str(host.cgroup_root),
            "image": image,
            "entrypoint": (
                "/usr/local/bin/python3.11",
                "-I",
                "/opt/kora/candidate.py",
                base.harness,
            ),
            "pids_limit": 128,
            "memory_bytes": 1 << 30,
        }
    )
    return base.model_copy(update={"runtime": runtime})


@asynccontextmanager
async def registered_worker(
    config: DockerWorkerConfiguration,
    directory: Path,
    url: str,
    token: str,
    bundle: Path,
    diagnostics: ProcessDiagnostics,
    clock: Clock,
    host: DockerHost,
    *,
    executor_type: type[DockerWorkerExecutor] | None = None,
) -> AsyncGenerator[tuple[TeamHttpWorkerLoop, DockerWorkerExecutor]]:
    runtime = config.runtime
    worker_file = directory / "worker.json"
    worker_file.write_text(config.model_dump_json())
    settings = read_http_worker_settings(
        {"KORA_WORKER_TOKEN": token},
        url=url,
        runtime="docker",
        worker_id=runtime.worker_id,
        incarnation_id=runtime.incarnation_id,
        execution_domain_id=runtime.execution_domain_id,
        ca_bundle=str(bundle),
    )
    executor = open_docker_worker(
        worker_file,
        settings,
        diagnostics,
        clock,
        host=host,
        attach_stdio=True,
    )
    if executor_type is not None:
        executor = executor_type(
            executor.runtime,
            executor.installation,
            host,
            diagnostics,
            clock,
            harness=config.harness,
        )
    async with (
        KoraClient(url, token, ca_bundle=bundle, diagnostics=diagnostics) as control,
        TeamHttpWorkerClient(url, token, ca_bundle=bundle) as reporting,
    ):
        loop = TeamHttpWorkerLoop(
            worker_id=runtime.worker_id,
            incarnation_id=runtime.incarnation_id,
            execution_domain_id=runtime.execution_domain_id,
            runtime="docker",
            version="1",
            process=executor.process,
            control=control,
            worker_http=reporting,
            executor=executor,
            prepare_request=executor.prepare_request,
            clock=clock,
            identifiers=IdentifierGenerator(clock.now),
        )
        await loop.register()
        yield loop, executor


async def publish_probe(case: TeamCase, site: DockerListener) -> AcceptedRun:
    child(case.ir, "graph")["params"] = {
        "type": "object",
        "properties": {"marker": {"type": "string"}},
        "required": ["marker"],
        "additionalProperties": False,
    }
    node = child(case.ir, "graph", "nodes", "triage", "config")
    node["harness"] = site.binding.harness
    node["prompt"] = "Kora Docker offline probe"
    node["output_schema"] = SCHEMA
    _, version = await case.publish(site.browser, site.operator)
    started = await site.browser.post(
        BASE + "/runs",
        headers=site.operator | {"idempotency-key": "docker-probe"},
        json={"params": {"marker": "docker-session"}, "graph_version": version},
    )
    assert started.status_code == 201, started.text
    return AcceptedRun.model_validate_json(started.content)


async def next_claim(loop: TeamHttpWorkerLoop) -> WorkerClaim:
    async with asyncio.timeout(30):
        claim = await loop.claim()
        while claim is None:
            claim = await loop.claim()
        return claim


async def team_execution(
    case: TeamCase,
    preparer: DeploymentPreparer,
    client: OidcClient,
    signer: RSAPrivateKey,
    storage_dir: Path,
    *,
    socket: Path,
    host: DockerHost,
    image: str,
    harness: TeamHarness,
) -> RunResult:
    service = case.service
    config = probe_configuration(case, storage_dir, socket, host, image, harness)
    authority = create_authority(storage_dir)
    async with docker_listener(
        case, preparer, client, signer, storage_dir, config
    ) as site:
        app = site.apps.worker
        scheduler = site.apps.scheduler
        assert app is not None
        assert scheduler is not None
        async with (
            running_tls_server(app, authority.context, 0, service.diagnostics) as url,
            registered_worker(
                config,
                storage_dir,
                url,
                case.credential.token,
                authority.bundle,
                service.diagnostics,
                service.clock,
                host,
            ) as (loop, executor),
        ):
            run = await publish_probe(case, site)
            await scheduler.recover()
            async with asyncio.TaskGroup() as tasks:
                tasks.create_task(scheduler.run())
                try:
                    claim = await next_claim(loop)
                finally:
                    scheduler.stop()
            completed = await loop.execute_claim(claim)
            assert completed is not None
            assert completed.outcome == "succeeded"
            (record,) = executor.runtime.registry.find_by_attempt(
                attempt_id=claim.attempt_id,
                execution_domain_id=claim.execution_domain_id,
            )
            assert record.state == BindingState.CLEANED
            assert record.image_digest == image.split("@")[1]
            assert record.container_id is not None
            assert (
                executor.runtime.engine.inspect_container(record.container_id) is None
            )
            assert executor.runtime.engine.inspect_volume(record.volume_id) is None
            saved = await site.browser.get(
                f"/api/v1/namespaces/default/runs/{run.run_id}/result",
                headers=site.viewer,
            )
            assert saved.status_code == 200, saved.text
            trace_path = (
                f"/api/v1/namespaces/default/runs/{run.run_id}"
                f"/attempts/att_{claim.attempt_id}/trace"
            )
            raw = await site.browser.get(
                trace_path, params={"view": "raw_output"}, headers=site.viewer
            )
            turns = await site.browser.get(
                trace_path, params={"view": "turns"}, headers=site.viewer
            )
            assert raw.status_code == turns.status_code == 200
            assert raw.json()["content_chunk"] == '{"ok":true}'
            assert turns.json()["turns"][-1]["text"] == raw.json()["content_chunk"]
            assert "private-stderr" not in turns.text
            return RunResult.model_validate_json(saved.content)


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", ["pi", "claude"])
async def test_registered_docker_worker_delivers_the_verified_answer_to_a_teammate(
    case: TeamCase,
    preparer: DeploymentPreparer,
    client: OidcClient,
    signer: RSAPrivateKey,
    storage_dir: Path,
    harness: TeamHarness,
) -> None:
    with run_fake_engine() as engine:
        _, host, _ = docker_profile(storage_dir, engine.socket_path, harness)
        peer = NativePeer(host, "", engine.state, harness)

        result = await team_execution(
            case,
            preparer,
            client,
            signer,
            storage_dir,
            socket=engine.socket_path,
            host=host,
            image=IMAGE_REF,
            harness=harness,
        )

    expected = (
        claude_request(PROMPT, SCHEMA) if harness == "claude" else PI_PROMPT.encode()
    )
    assert peer.received == expected
    assert result.usage[0].model == (
        "claude-sonnet-5-5" if harness == "claude" else "gpt-5.4"
    )
    assert result.usage[0].billing_class == "api_key"
    assert result.output == {"ok": True}
    assert [(row.input_tokens, row.output_tokens) for row in result.usage] == [
        (100, 10)
    ]
    assert not peer.state.containers
    assert not peer.state.volumes
