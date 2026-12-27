import asyncio
import multiprocessing
import os
import signal
import sys
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from datetime import timedelta
from multiprocessing.connection import Connection
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey

from kora.api.graph_deployment_worker import DeploymentPreparer
from kora.models.worker_claims import WorkerClaim
from kora.observability import LoggingSettings
from kora.plugins.authentication.oidc_identity import OidcClient
from kora.plugins.runtime.docker import (
    BindingRecord,
    BindingRegistry,
    BindingState,
    DockerRuntime,
    EngineClient,
    validate_image_ref,
)
from kora.plugins.runtime.docker.runtime import COMPONENT as RUNTIME_COMPONENT
from kora.protocols.activity import NoActivity
from kora.protocols.common import ProtocolContext
from kora.standalone.team_docker_worker import (
    DockerHost,
    DockerWorkerConfiguration,
    DockerWorkerExecutor,
)
from kora.standalone.team_harness import TeamHarness
from kora.standalone.team_http_worker_loop import WorkerExecutionOutcome
from tests.api.deployment_cases import preparer
from tests.api.support import COMPONENT, api_capture, captured, storage_dir
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.authentication.test_oidc import client, signer
from tests.plugins.runtime.docker.lifecycle import supervisor
from tests.support.databases import POSTGRES_DIGEST
from tests.support.https_fixture import create_authority
from tests.team_authorization.test_team_docker_admission import docker_listener
from tests.team_authorization.test_team_docker_path import (
    next_claim,
    probe_configuration,
    publish_probe,
    registered_worker,
    team_execution,
)
from tests.team_authorization.test_team_server_cli_and_worker import (
    running_tls_server,
)
from tests.team_authorization.test_team_worker import TeamCase, case

__all__ = ["api_capture", "case", "client", "preparer", "signer", "storage_dir"]


def other_containers(engine: EngineClient) -> tuple[str, ...]:
    existing = engine.list_containers_by_labels({})
    assert len(existing) <= 1
    assert all(item["ImageID"] == POSTGRES_DIGEST for item in existing)
    return tuple(str(item["Id"]) for item in existing)


def linux_target() -> tuple[Path, DockerHost, str, EngineClient, tuple[str, ...]]:
    socket = Path("/run/docker.sock")
    assert sys.platform == "linux"
    assert socket.is_socket()
    image, _ = validate_image_ref(os.environ["KORA_TEST_DOCKER_IMAGE"])
    assert image.startswith("kora-docker-probe-")
    host = DockerHost.current()
    host.verify_hierarchy()
    engine = EngineClient(str(socket))
    return socket, host, image, engine, other_containers(engine)


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", ["codex", "pi", "claude"])
async def test_linux_docker_team_execution(
    harness: TeamHarness,
    case: TeamCase,
    preparer: DeploymentPreparer,
    client: OidcClient,
    signer: RSAPrivateKey,
    storage_dir: Path,
) -> None:
    socket, host, image, engine, existing = linux_target()

    result = await team_execution(
        case,
        preparer,
        client,
        signer,
        storage_dir,
        socket=socket,
        host=host,
        image=image,
        harness=harness,
    )

    assert result.output == {"ok": True}
    assert [(row.input_tokens, row.output_tokens) for row in result.usage] == [
        (100, 10)
    ]
    assert other_containers(engine) == existing


def pause_worker(
    config: DockerWorkerConfiguration,
    root: Path,
    url: str,
    bundle: Path,
    token: str,
    ready: Connection,
) -> None:
    class Paused(DockerWorkerExecutor):
        async def execute_authorized(
            self,
            claim: WorkerClaim,
            request_payload: bytes,
            *,
            deadline: float,
            stop: asyncio.Event,
            authorize: Callable[[], Awaitable[None]],
        ) -> WorkerExecutionOutcome:
            async def checkpoint() -> None:
                await authorize()
                ready.send_bytes(claim.model_dump_json().encode())
                await asyncio.Event().wait()

            return await super().execute_authorized(
                claim,
                request_payload,
                deadline=deadline,
                stop=stop,
                authorize=checkpoint,
            )

    async def start() -> None:
        clock = AuthorityClock()
        with captured(
            COMPONENT, LoggingSettings(), "worker-probe", clock.now
        ) as capture:
            async with registered_worker(
                config,
                root,
                url,
                token,
                bundle,
                capture.diagnostics,
                clock,
                DockerHost.current(),
                executor_type=Paused,
            ) as (worker, _):
                ready.send_bytes(b"registered")
                completion = await worker.execute_claim(await next_claim(worker))
                assert completion is None

    os.setsid()
    asyncio.run(start())


async def receive(reader: Connection) -> bytes:
    assert await asyncio.to_thread(reader.poll, 30)
    return reader.recv_bytes(1 << 20)


async def release_interrupted_probe(
    case: TeamCase, config: DockerWorkerConfiguration, record: BindingRecord
) -> None:
    runtime = DockerRuntime(config.runtime, attach_stdio=True)
    current = runtime.registry.get(record.key)
    if current is None or current.state == BindingState.CLEANED:
        return
    assert current.container_id == record.container_id
    assert current.nonce == record.nonce
    service = case.service
    context = ProtocolContext(
        namespace_id=service.namespace_id,
        run_id=None,
        attempt_id=record.key.attempt_id,
        logger=service.diagnostics.logger(RUNTIME_COMPONENT),
        secrets=None,
        secret_admission=None,
        request_digest=record.key.request_digest,
        deadline=None,
        clock=service.clock,
        activity=NoActivity(),
    )
    await runtime.retire(record.key.attempt_id, timedelta(seconds=1), context)


@pytest.mark.asyncio
@pytest.mark.parametrize("team_harness", ["pi"])
@pytest.mark.parametrize("crash", [False, True], ids=["cancel", "recover"])
async def test_running_worker_interruption(
    case: TeamCase,
    preparer: DeploymentPreparer,
    client: OidcClient,
    signer: RSAPrivateKey,
    storage_dir: Path,
    crash: bool,
) -> None:
    socket, host, image, engine, existing = linux_target()
    service = case.service
    clock = service.clock
    assert isinstance(clock, AuthorityClock)
    config = probe_configuration(case, storage_dir, socket, host, image)
    authority = create_authority(storage_dir)
    token = case.credential.token
    registry = BindingRegistry(Path(config.runtime.state_root))
    async with AsyncExitStack() as cleanup:
        async with docker_listener(
            case, preparer, client, signer, storage_dir, config
        ) as site:
            app = site.apps.worker
            scheduler = site.apps.scheduler
            assert app is not None
            assert scheduler is not None
            async with running_tls_server(
                app, authority.context, 0, service.diagnostics
            ) as url:
                reader, writer = multiprocessing.Pipe(duplex=False)
                with (
                    reader,
                    writer,
                    supervisor(
                        pause_worker,
                        config,
                        storage_dir,
                        url,
                        authority.bundle,
                        token,
                        writer,
                    ) as process,
                ):
                    writer.close()
                    assert await receive(reader) == b"registered"
                    run = await publish_probe(case, site)
                    path = f"/api/v1/namespaces/default/runs/{run.run_id}"
                    await scheduler.recover()
                    async with asyncio.TaskGroup() as tasks:
                        tasks.create_task(scheduler.run())
                        try:
                            claim = WorkerClaim.model_validate_json(
                                await receive(reader)
                            )
                        finally:
                            scheduler.stop()
                    (record,) = registry.find_by_attempt(
                        attempt_id=claim.attempt_id,
                        execution_domain_id=claim.execution_domain_id,
                    )
                    cleanup.push_async_callback(
                        release_interrupted_probe, case, config, record
                    )
                    assert record.state == BindingState.RUNNING
                    assert record.container_id is not None
                    assert engine.inspect_container(record.container_id) is not None

                    if crash:
                        process.kill()
                    else:
                        page = await site.browser.get(
                            path + "/cancel-preview", headers=site.operator
                        )
                        cancelled = await site.browser.post(
                            path + "/cancel",
                            headers=site.operator,
                            json={"revision": page.json()["revision"]},
                        )
                        assert cancelled.status_code == 200, cancelled.text
                    await asyncio.to_thread(process.join, 30)

                    assert process.exitcode == (-signal.SIGKILL if crash else 0)
                    preview = await site.browser.get(
                        path + "/cancel-preview", headers=site.operator
                    )
                    assert preview.json()["outstanding_attempts"] == int(crash)
        if crash:
            clock.moment = claim.lease_until + timedelta(seconds=1)
            runtime = config.runtime.model_copy(
                update={"incarnation_id": service.identifiers.new()}
            )
            replacement = config.model_copy(update={"runtime": runtime})
            async with docker_listener(
                case, preparer, client, signer, storage_dir, replacement
            ) as fresh:
                app = fresh.apps.worker
                assert app is not None
                async with (
                    running_tls_server(
                        app, authority.context, 0, service.diagnostics
                    ) as url,
                    registered_worker(
                        replacement,
                        storage_dir,
                        url,
                        token,
                        authority.bundle,
                        service.diagnostics,
                        clock,
                        host,
                    ) as (worker, _),
                ):
                    recovery = await next_claim(worker)
                    assert recovery.mode == "recover"
                    assert recovery.attempt_id == claim.attempt_id
                    assert await worker.execute_claim(recovery) is None
                    assert await worker.execute_claim(recovery) is None
                    preview = await fresh.browser.get(
                        path + "/cancel-preview", headers=fresh.operator
                    )
                    assert preview.json()["outstanding_attempts"] == 1
        cleaned = registry.get(record.key)
        assert cleaned is not None
        assert cleaned.state == BindingState.CLEANED
        assert cleaned.container_id == record.container_id
        assert engine.inspect_container(record.container_id) is None
        assert engine.inspect_volume(record.volume_id) is None
        assert other_containers(engine) == existing
