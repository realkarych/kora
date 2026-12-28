import asyncio
import socket
import threading
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import cast

import pytest

from kora.conformance.capture import Capture
from kora.models.graphs import OpaqueObject
from kora.models.worker_claims import WorkerClaim
from kora.plugins.runtime.docker import BindingState, DockerRuntime, cgroup_paths
from kora.plugins.runtime.docker.spec import JsonObject
from kora.protocols.common import ProtocolContext
from kora.protocols.errors import KoraProtocolError
from kora.protocols.evidence import NormalCompletionQuiescence
from kora.protocols.identity import Handle
from kora.standalone.team_docker_worker import (
    DockerHost,
    DockerWorkerExecutor,
    open_docker_worker,
)
from kora.standalone.team_harness import TeamHarness
from kora.standalone.team_http_worker_loop import (
    WorkerExecutionRefused,
    read_http_worker_settings,
)
from tests.api.support import api_capture
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.runtime.docker.candidate import PI_PROMPT, PROMPT, SCHEMA
from tests.plugins.runtime.docker.claude_peer import claude_reply, claude_request
from tests.plugins.runtime.docker.engine_peers import UPGRADE, frame
from tests.plugins.runtime.docker.fake_engine import FakeEngineState, run_fake_engine
from tests.plugins.runtime.docker.test_runtime import IMAGE_DIGEST, IMAGE_REF
from tests.team_authorization.test_team_docker_worker import (
    docker_environment,
    docker_profile,
)
from tests.team_authorization.test_team_pi import stream

__all__ = ["api_capture"]


@dataclass
class NativePeer:
    host: DockerHost
    fault: str
    state: FakeEngineState = field(default_factory=FakeEngineState)
    harness: TeamHarness = "pi"
    received: bytearray = field(default_factory=bytearray)
    authorized: int = 0
    stop: asyncio.Event = field(default_factory=asyncio.Event)

    def __post_init__(self) -> None:
        self.state.images[IMAGE_REF] = {"Id": IMAGE_DIGEST, "Config": {}}
        self.state.on_inspect = self.inspect
        self.state.on_attach = self.attach

    def inspect(self, container_id: str, record: JsonObject) -> None:
        state = cast(JsonObject, record["State"])
        group = cgroup_paths(container_id, self.host.cgroup_root)[1]
        events = group / "cgroup.events"
        if state["Status"] == "running" and not events.exists():
            group.mkdir(parents=True)
            events.write_text("populated 1\n")
        if state["Status"] == "exited" and events.exists():
            events.unlink()
            group.rmdir()
        if self.fault == "exit_drift" and state["Status"] == "exited":
            state["ExitCode"] = int(state["ExitCode"] == 0)

    def attach(self, container_id: str, connection: socket.socket) -> None:
        if self.fault == "handshake":
            connection.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
            return
        connection.sendall(UPGRADE)
        while chunk := connection.recv(16384):
            self.received.extend(chunk)
        if not self.received:
            return
        response = claude_reply(self.fault) if self.harness == "claude" else stream("")
        if self.fault == "forged":
            response = b'{"summary":{"ok":true},"usage":[]}\n'
        if self.fault == "trailing":
            response += b"{}\n"
        with self.state.lock:
            record = self.state.containers[container_id]
            status = cast(JsonObject, record["State"])
            status.update(
                Status="exited",
                Pid=0,
                ExitCode=1 if self.fault in ("nonzero", "exit_drift") else 0,
                OOMKilled=self.fault == "oom",
                FinishedAt="2026-12-19T21:00:03Z",
            )
        connection.sendall(frame(2, b"private-stderr") + frame(1, response))

    async def authorize(self) -> None:
        self.authorized += 1
        with self.state.lock:
            (record,) = self.state.containers.values()
            assert cast(JsonObject, record["State"])["Status"] == "running"
            config = cast(JsonObject, record["Config"])
            host = cast(JsonObject, record["HostConfig"])
            if self.fault == "network":
                host["NetworkMode"] = "host"
            if self.fault == "memory":
                host["Memory"] = 4096
            if self.fault == "tty":
                config["Tty"] = True
            if self.fault == "env":
                config["Env"] = ["KORA_REQUEST_000=untrusted"]
            if self.fault == "entrypoint":
                config["Entrypoint"] = ["/different"]
        if self.fault == "stop":
            self.stop.set()
        if self.fault in ("revoked", "stop"):
            raise WorkerExecutionRefused()


def worker(
    root: Path,
    path: Path,
    state: FakeEngineState,
    capture: Capture,
    fault: str,
    harness: TeamHarness = "pi",
) -> tuple[NativePeer, DockerWorkerExecutor, WorkerClaim]:
    config, host, original = docker_profile(root, path, harness)
    peer = NativePeer(host, fault, state, harness)
    claim = original.model_copy(
        update={
            "params": OpaqueObject({"marker": "docker-session"}),
            "resolved_config": OpaqueObject(
                {
                    **original.resolved_config,
                    "prompt": "Kora Docker offline probe",
                    "output_schema": SCHEMA,
                }
            ),
        }
    )
    settings = read_http_worker_settings(docker_environment())
    file = root / "worker.json"
    file.write_text(config.model_dump_json())
    executor = open_docker_worker(
        file,
        settings,
        capture.diagnostics,
        AuthorityClock(),
        host=host,
        attach_stdio=True,
    )
    return peer, executor, claim


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    ["", "nonzero", "oom", "forged", "trailing", "stop"],
    ids=["valid", "nonzero", "oom", "forged", "trailing", "stop"],
)
@pytest.mark.parametrize("harness", ["pi", "claude"])
async def test_attached_worker_publishes_only_a_verified_native_turn(
    tmp_path: Path, api_capture: Capture, fault: str, harness: TeamHarness
) -> None:
    with run_fake_engine() as engine:
        peer, executor, claim = worker(
            tmp_path, engine.socket_path, engine.state, api_capture, fault, harness
        )
        payload = executor.prepare_request(claim)

        result = await executor.execute_authorized(
            claim,
            payload,
            deadline=asyncio.get_running_loop().time() + 10,
            stop=peer.stop,
            authorize=peer.authorize,
        )

    assert not peer.state.containers
    assert not peer.state.volumes
    (record,) = executor.runtime.registry.find_by_attempt(
        attempt_id=claim.attempt_id, execution_domain_id=claim.execution_domain_id
    )
    assert record.state == BindingState.CLEANED
    assert peer.authorized == 1
    expected = (
        claude_request(PROMPT, SCHEMA) if harness == "claude" else PI_PROMPT.encode()
    )
    assert peer.received == (b"" if fault == "stop" else expected)
    (creation,) = [
        r.body for r in peer.state.requests if r.path.endswith("/containers/create")
    ]
    assert creation is not None
    assert not creation.get("Env")
    assert "private-stderr" not in str(api_capture.finish())
    if fault == "stop":
        assert result.closure is None
        assert result.error_class == "timeout"
        return
    assert result.closure is not None
    assert result.closure.runtime is not None
    assert result.closure.runtime.container is not None
    assert result.closure.runtime.container.image_digest == IMAGE_DIGEST
    if not fault:
        assert result.result is not None
        assert result.result.summary == {"ok": True}
        assert [(row.input_tokens, row.output_tokens) for row in result.usage] == [
            (100, 10)
        ]
    else:
        assert result.result is None
        assert result.error_class == "harness_error"
        assert len(result.usage) == int(fault in ("nonzero", "oom"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    [
        "tamper",
        "handshake",
        "revoked",
        "tty",
        "entrypoint",
        "network",
        "env",
        "memory",
        "exit_drift",
    ],
)
@pytest.mark.parametrize("harness", ["pi", "claude"])
async def test_attached_worker_rechecks_before_releasing_input_and_result(
    tmp_path: Path, api_capture: Capture, fault: str, harness: TeamHarness
) -> None:
    with run_fake_engine() as engine:
        peer, executor, claim = worker(
            tmp_path, engine.socket_path, engine.state, api_capture, fault, harness
        )
        payload = executor.prepare_request(claim) + (b" " if fault == "tamper" else b"")

        with pytest.raises(WorkerExecutionRefused):
            await executor.execute_authorized(
                claim,
                payload,
                deadline=asyncio.get_running_loop().time() + 10,
                stop=peer.stop,
                authorize=peer.authorize,
            )

    assert peer.authorized == int(fault not in ("tamper", "handshake"))
    assert bool(peer.received) == (fault == "exit_drift")
    assert not peer.state.containers
    assert not peer.state.volumes
    assert not list((tmp_path / "registry" / "dispatchers").glob("*closure*"))


@pytest.mark.asyncio
async def test_private_logs_exist_only_between_proof_and_release(
    tmp_path: Path, api_capture: Capture
) -> None:
    captured: list[bytes] = []
    observed: list[tuple[Handle, ProtocolContext]] = []

    class LogReader(DockerRuntime):
        async def quiescence(
            self, handle: Handle, ctx: ProtocolContext
        ) -> NormalCompletionQuiescence:
            with pytest.raises(KoraProtocolError):
                await anext(self.read_log(handle, "stdout", 0, ctx))
            with pytest.raises(KoraProtocolError):
                await self.session_observation(handle, ctx)
            proof = await super().quiescence(handle, ctx)
            observed.append((handle, ctx))
            for name in ("stdout", "stderr"):
                captured.extend(
                    [chunk async for chunk in self.read_log(handle, name, 2, ctx)]
                )
            with pytest.raises(KoraProtocolError):
                await anext(self.transfer_out(handle, "result.json", ctx))
            return proof

    with run_fake_engine() as engine:
        peer, executor, claim = worker(
            tmp_path, engine.socket_path, engine.state, api_capture, ""
        )
        runtime = LogReader(
            executor.runtime.config, engine=executor.runtime.engine, attach_stdio=True
        )
        executor = replace(executor, runtime=runtime)

        result = await executor.execute_authorized(
            claim,
            executor.prepare_request(claim),
            deadline=asyncio.get_running_loop().time() + 10,
            stop=peer.stop,
            authorize=peer.authorize,
        )

        assert result.result is not None
        assert captured == [stream("")[2:], b"ivate-stderr"]
        ((handle, context),) = observed
        with pytest.raises(KoraProtocolError):
            await anext(runtime.read_log(handle, "stderr", 0, context))
        with pytest.raises(KoraProtocolError):
            await runtime.session_observation(handle, context)
        assert "private-stderr" not in str(api_capture.finish())


@pytest.mark.asyncio
@pytest.mark.parametrize("during_inspection", [False, True])
async def test_stop_before_start_aborts_the_attached_socket(
    tmp_path: Path, api_capture: Capture, during_inspection: bool
) -> None:
    loop = asyncio.get_running_loop()
    attached = threading.Event()
    received: list[bytes] = []

    with run_fake_engine() as engine:
        peer, executor, claim = worker(
            tmp_path, engine.socket_path, engine.state, api_capture, ""
        )

        async def stop() -> None:
            peer.stop.set()

        def inspect(container_id: str, record: JsonObject) -> None:
            if attached.is_set() and not peer.stop.is_set():
                asyncio.run_coroutine_threadsafe(stop(), loop).result(timeout=5)
            peer.inspect(container_id, record)

        def attach(container_id: str, connection: socket.socket) -> None:
            attached.set()
            if not during_inspection:
                asyncio.run_coroutine_threadsafe(stop(), loop).result(timeout=5)
            connection.sendall(UPGRADE)
            try:
                received.append(connection.recv(1))
            except TimeoutError:
                return

        peer.state.on_inspect = inspect
        peer.state.on_attach = attach
        payload = executor.prepare_request(claim)

        outcome = await executor.execute_authorized(
            claim,
            payload,
            deadline=loop.time() + 30,
            stop=peer.stop,
            authorize=peer.authorize,
        )

    assert received == [b""]
    assert peer.stop.is_set()
    assert peer.authorized == 0
    assert not any(r.path.endswith("/start") for r in peer.state.requests)
    assert not peer.state.containers
    assert not peer.state.volumes
    assert outcome.error_class == "timeout"
    assert outcome.closure is None


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["subscription", "extra_turn", "tool", "malformed"])
async def test_claude_refuses_invalid_native_session_and_releases_resources(
    tmp_path: Path, api_capture: Capture, fault: str
) -> None:
    with run_fake_engine() as engine:
        peer, executor, claim = worker(
            tmp_path, engine.socket_path, engine.state, api_capture, fault, "claude"
        )
        payload = executor.prepare_request(claim)

        result = await executor.execute_authorized(
            claim,
            payload,
            deadline=asyncio.get_running_loop().time() + 10,
            stop=peer.stop,
            authorize=peer.authorize,
        )

    assert result.result is None
    assert result.error_class == (
        "artifact_invalid" if fault == "malformed" else "harness_error"
    )
    assert len(result.usage) == int(fault in ("extra_turn", "malformed"))
    assert peer.authorized == 1
    assert not peer.state.containers
    assert not peer.state.volumes
