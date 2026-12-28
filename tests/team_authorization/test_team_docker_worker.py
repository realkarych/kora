import asyncio
import base64
import json
import signal
import threading
from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime, timedelta
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import cast

import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response
from starlette.routing import Route
from typer.testing import CliRunner

from kora.__main__ import compose_application
from kora.api.errors import definitive_error, lock_timeout_error
from kora.client import KoraClient
from kora.client.errors import ApiError, ClientError
from kora.conformance.capture import Capture
from kora.models.errors import ApiErrorCode
from kora.models.first_agent import prepare_team_request
from kora.models.graphs import OpaqueObject
from kora.models.worker_claims import WorkerClaim
from kora.plugins.harness.codex.launch_configuration import CODEX_VERSION
from kora.plugins.harness.pi.staged import PI_SUITE_VERSION
from kora.plugins.runtime.docker import (
    LABEL_REQUEST_DIGEST,
    LABEL_ROLE,
    BindingState,
    DockerRuntime,
    DockerRuntimeConfiguration,
    EngineError,
    cgroup_paths,
)
from kora.plugins.runtime.docker.spec import JsonObject
from kora.protocols.deadline_records import (
    DeadlineEnvelope,
    DeadlineValue,
    instant_text,
)
from kora.protocols.evidence import EvidenceScope
from kora.protocols.first_agent import FirstAgentMismatch
from kora.protocols.history import chain_step, record_bytes
from kora.protocols.worker_heartbeats import PublicationExpectation, WorkerHeartbeat
from kora.runner.registry import FirstClosureRecord
from kora.standalone.team_docker_worker import (
    DockerHost,
    DockerWorkerConfiguration,
    DockerWorkerExecutor,
    open_docker_worker,
)
from kora.standalone.team_harness import TEAM_HARNESS_VERSIONS, TeamHarness
from kora.standalone.team_http_worker_loop import (
    FORBIDDEN_WORKER_ENV,
    HttpWorkerConfigError,
    WorkerExecutionRefused,
    read_http_worker_settings,
    run_http_worker,
    run_worker_command,
)
from kora.standalone.worker_cancellation import check_grant
from tests.api.claim_support import BEARER
from tests.api.support import api_capture
from tests.engine.test_container_evidence import make_team_worker
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.runtime.docker.fake_engine import FakeEngineState, run_fake_engine
from tests.plugins.runtime.docker.memory_engine import InMemoryDockerEngine
from tests.plugins.runtime.docker.test_runtime import IMAGE_DIGEST, IMAGE_REF
from tests.support.https_fixture import create_authority
from tests.team_authorization.test_team_server_cli_and_worker import (
    running_tls_server,
)

__all__ = ["api_capture"]


def docker_environment() -> dict[str, str]:
    return {
        "KORA_URL": "https://127.0.0.1:8443",
        "KORA_WORKER_TOKEN": BEARER,
        "KORA_WORKER_ID": "team-worker",
        "KORA_WORKER_INCARNATION_ID": "inc-1",
        "KORA_WORKER_EXECUTION_DOMAIN_ID": "domain-1",
        "KORA_WORKER_RUNTIME": "docker",
    }


def docker_profile(
    root: Path, socket: Path, harness: TeamHarness = "codex"
) -> tuple[DockerWorkerConfiguration, DockerHost, WorkerClaim]:
    worker, claim, _ = make_team_worker("docker", EvidenceScope.CONTAINER_CGROUP_V2)
    process = worker.registration.process.model_copy(update={"pid_namespace": "pid-1"})
    grant = claim.current_grant.model_copy(update={"process": process})
    history = claim.grant_history
    context = claim.execution_context.model_copy(update={"runtime": "docker"})
    bound = claim.model_copy(
        update={
            "execution_context": context,
            "resolved_config": OpaqueObject(
                {**claim.resolved_config, "harness": harness}
            ),
            "current_grant": grant,
            "process": process,
            "grant_history": history.model_copy(
                update={"digest": chain_step(history.seed(), record_bytes(grant))}
            ),
            "execution_policy": OpaqueObject(
                {**claim.execution_policy, "namespace_revision": 1}
            ),
        }
    )
    selected = worker.installation.runtime.model_copy(
        update={"implementation_version": "1"}
    )
    provider = worker.installation.harness.model_copy(
        update={"implementation_version": TEAM_HARNESS_VERSIONS[harness]}
    )
    installation = worker.installation.model_copy(
        update={"runtime": selected, "harness": provider}
    )
    hierarchy = root / "cgroup"
    hierarchy.mkdir()
    (hierarchy / "cgroup.controllers").write_text("cpu pids memory\n")
    mountinfo = root / "mountinfo"
    mountinfo.write_text(f"20 1 0:29 / {hierarchy} rw - cgroup2 cgroup rw\n")
    config = DockerWorkerConfiguration(
        runtime=DockerRuntimeConfiguration(
            socket_path=str(socket),
            state_root=str(root.resolve() / "registry"),
            cgroup_root=str(hierarchy),
            execution_domain_id=grant.execution_domain_id,
            worker_id=grant.worker_id,
            incarnation_id=grant.incarnation_id,
            lease_epoch=grant.lease_epoch,
            image=IMAGE_REF,
            user="65534:65534",
            entrypoint=("/usr/bin/candidate",),
            pids_limit=16,
            memory_bytes=64 * 1024 * 1024,
        ),
        installation=installation,
        harness=harness,
    )
    return config, DockerHost(process, hierarchy, mountinfo), bound


@pytest.mark.parametrize(
    ("runtime", "content"),
    [
        ("local", "{}"),
        ("docker", None),
        ("docker", "{}"),
        ("docker", '{"runtime":{},"runtime":{}}'),
        ("docker", "x" * 65537),
        ("docker", "sensitive-invalid-json"),
        ("missing", "{}"),
    ],
    ids=["local", "no-file", "empty", "duplicates", "large", "invalid", "unknown"],
)
def test_cli_requires_explicit_runtime_and_valid_config(
    tmp_path: Path,
    api_capture: Capture,
    runtime: str,
    content: str | None,
    capfd: pytest.CaptureFixture[str],
) -> None:
    app = compose_application(docker_environment(), api_capture.diagnostics)
    options = ["worker", "--once", "--runtime", runtime]
    if content is not None:
        path = tmp_path / "private-config.json"
        path.write_text(content)
        options.extend(("--docker-config", str(path)))

    result = CliRunner().invoke(app, options)

    assert result.exit_code == 78
    assert result.output == ""
    assert (
        capfd.readouterr().err
        == "kora: worker startup refused (worker_runtime_unavailable)\n"
    )
    assert BEARER not in result.output
    assert "sensitive-invalid-json" not in str(api_capture.finish())


@pytest.mark.parametrize("key", sorted(FORBIDDEN_WORKER_ENV))
def test_cli_rejects_credentials_before_opening_the_engine(
    key: str, api_capture: Capture, capfd: pytest.CaptureFixture[str]
) -> None:
    environment = {**docker_environment(), key: "sensitive-marker"}
    app = compose_application(environment, api_capture.diagnostics)

    result = CliRunner().invoke(app, ["worker", "--docker-config", "missing"])

    assert result.exit_code == 78
    assert result.output == ""
    assert (
        capfd.readouterr().err
        == "kora: worker startup refused (forbidden_worker_credentials)\n"
    )
    assert "sensitive-marker" not in str(api_capture.finish())


def test_worker_refuses_malformed_ca(
    tmp_path: Path, api_capture: Capture, capfd: pytest.CaptureFixture[str]
) -> None:
    bundle = tmp_path / "untrusted.pem"
    bundle.write_text("sensitive-marker")
    app = compose_application(docker_environment(), api_capture.diagnostics)

    result = CliRunner().invoke(
        app, ["worker", "--ca-bundle", str(bundle), "--docker-config", "missing"]
    )

    assert result.exit_code == 78
    assert result.output == ""
    assert (
        capfd.readouterr().err == "kora: worker startup refused (invalid_ca_bundle)\n"
    )
    assert "sensitive-marker" not in str(api_capture.finish())


@pytest.mark.parametrize(
    "problem",
    [
        "incarnation",
        "missing_incarnation",
        "worker",
        "domain",
        "epoch",
        "image",
        "credentials",
        "request_override",
        "unloaded",
        "socket",
        "host",
        "mount",
        "controllers",
        "engine_v1",
        "registry",
        "version",
    ],
)
def test_invalid_docker_installation_cannot_register(
    tmp_path: Path, api_capture: Capture, problem: str
) -> None:
    image: JsonObject = {"Id": IMAGE_DIGEST, "Config": {"Env": []}}
    state = FakeEngineState(images={IMAGE_REF: image})
    environment = docker_environment()
    if problem == "missing_incarnation":
        del environment["KORA_WORKER_INCARNATION_ID"]
    settings = read_http_worker_settings(environment)
    with run_fake_engine(state) as engine:
        config, host, _ = docker_profile(tmp_path, engine.socket_path)
        path = tmp_path / "worker.json"
        raw = config.model_dump(mode="json")
        changes: dict[str, object] = {
            "incarnation": {"incarnation_id": "sensitive-marker"},
            "worker": {"worker_id": "other"},
            "domain": {"execution_domain_id": "other"},
            "epoch": {"lease_epoch": 2},
            "socket": {"socket_path": str(path)},
            "host": {"cgroup_root": str(tmp_path)},
        }
        if problem in changes:
            raw["runtime"].update(changes[problem])
        elif problem == "image":
            image["Id"] = "sha256:" + "1" * 64
        elif problem == "credentials":
            image["Config"] = {"Env": ["AWS_SECRET_ACCESS_KEY=sensitive-marker"]}
        elif problem == "request_override":
            image["Config"] = {"Env": ["KORA_REQUEST_999=sensitive-marker"]}
        elif problem == "unloaded":
            state.images.clear()
        elif problem == "mount":
            host.mountinfo.write_text("invalid")
        elif problem == "controllers":
            (host.cgroup_root / "cgroup.controllers").write_text("cpu")
        elif problem == "engine_v1":
            state.cgroup_version = "1"
        elif problem == "registry":
            Path(config.runtime.state_root).symlink_to(tmp_path)
        elif problem == "version":
            raw["installation"]["runtime"]["implementation_version"] = "other"
        path.write_text(json.dumps(raw))
        errors: list[str] = []
        code = None

        with pytest.raises(HttpWorkerConfigError) as refused:
            open_docker_worker(
                path, settings, api_capture.diagnostics, AuthorityClock(), host=host
            )
        if problem in ("incarnation", "missing_incarnation"):
            code = run_worker_command(
                environment,
                api_capture.diagnostics,
                errors.append,
                docker_config=str(path),
                docker_host=host,
            )
    records = api_capture.finish()

    assert refused.value.reason == "worker_runtime_unavailable"
    assert all(request.method == "GET" for request in state.requests)
    if problem in ("incarnation", "missing_incarnation"):
        assert code == 78
        assert errors == ["kora: worker startup refused (worker_runtime_unavailable)\n"]
        (refusal,) = [r for r in records if r["event"] == "team_worker_http.refused"]
        assert refusal["reason"] == "worker_runtime_unavailable"
        assert refusal["mismatch"] == "runtime.incarnation_id"
        assert not state.requests
    assert all(
        marker not in str(records)
        for marker in ("sensitive-marker", "inc-1", BEARER, str(path))
    )


@pytest.mark.parametrize(
    ("harness", "version"),
    [
        (None, PI_SUITE_VERSION),
        ("codex", PI_SUITE_VERSION),
        ("pi", CODEX_VERSION),
        ("codex", CODEX_VERSION + ".1"),
        ("pi", PI_SUITE_VERSION + ".1"),
        ("claude", CODEX_VERSION),
        ("unknown", CODEX_VERSION),
    ],
)
def test_wrong_harness_or_pin_is_refused_before_engine_or_registry_access(
    tmp_path: Path, api_capture: Capture, harness: str | None, version: str
) -> None:
    state = FakeEngineState(images={IMAGE_REF: {"Id": IMAGE_DIGEST, "Config": {}}})
    settings = read_http_worker_settings(docker_environment())
    with run_fake_engine(state) as engine:
        config, host, _ = docker_profile(tmp_path, engine.socket_path)
        raw = config.model_dump(mode="json", exclude={"harness"})
        if harness is not None:
            raw["harness"] = harness
        raw["installation"]["harness"]["implementation_version"] = version
        path = tmp_path / "worker.json"
        path.write_text(json.dumps(raw))

        with pytest.raises(HttpWorkerConfigError) as refused:
            open_docker_worker(
                path, settings, api_capture.diagnostics, AuthorityClock(), host=host
            )

    assert refused.value.reason == "worker_runtime_unavailable"
    assert not state.requests
    assert not Path(config.runtime.state_root).exists()


@pytest.mark.parametrize("harness", ["codex", "claude"])
def test_once_command_registers_and_claims_with_a_qualified_host(
    tmp_path: Path, api_capture: Capture, harness: TeamHarness
) -> None:
    authority = create_authority(tmp_path)
    state = FakeEngineState(images={IMAGE_REF: {"Id": IMAGE_DIGEST, "Config": {}}})
    requests: list[tuple[str, bool, JsonObject]] = []
    errors: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return

        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"]))
            authenticated = self.headers.get("Authorization") == "Bearer " + BEARER
            requests.append((self.path, authenticated, json.loads(body)))
            response = (
                b'{"worker_id":"team-worker","incarnation_id":"inc-1",'
                b'"registered_at":"2026-12-19T21:00:00Z"}'
                if self.path == "/api/v1/workers"
                else b'{"claim":null}'
            )
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)

    with (
        run_fake_engine(state) as engine,
        ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server,
    ):
        config, host, _ = docker_profile(tmp_path, engine.socket_path, harness)
        path = tmp_path / "worker.json"
        path.write_text(
            config.model_dump_json(exclude={"harness"} if harness == "codex" else None)
        )
        server.socket = authority.context.wrap_socket(server.socket, server_side=True)
        thread = threading.Thread(target=server.serve_forever, args=(0.05,))
        thread.start()

        try:
            code = run_worker_command(
                docker_environment(),
                api_capture.diagnostics,
                errors.append,
                url=f"https://127.0.0.1:{server.server_port}",
                ca_bundle=str(authority.bundle),
                docker_config=str(path),
                docker_host=host,
                claude=harness == "claude",
                once=True,
            )
        finally:
            server.shutdown()
            thread.join()

    assert code == 0
    assert not errors
    assert [path for path, _, _ in requests] == [
        "/api/v1/workers",
        "/api/v1/workers/team-worker/claims",
    ]
    assert all(authenticated for _, authenticated, _ in requests)
    assert all(body["runtime"] == "docker" for _, _, body in requests)
    assert BEARER not in str(requests)
    assert BEARER not in str(state.requests)
    assert BEARER not in str(api_capture.finish())


class ManualClock(AuthorityClock):
    elapsed: int = 0

    def now(self) -> datetime:
        return self.moment + timedelta(seconds=self.elapsed)

    def monotonic_ns(self) -> int:
        return self.elapsed * 1_000_000_000


class CandidateEngine(InMemoryDockerEngine):
    def __init__(self, host: DockerHost, mode: str) -> None:
        super().__init__(images={IMAGE_REF: {"Id": IMAGE_DIGEST}})
        self.host = host
        self.mode = mode
        self.running = threading.Event()
        self.reads = 0
        self.created_reads = 0
        self.gate = threading.Event()
        self.resume = threading.Event()
        self.stop_timeouts: list[int] = []
        self.stop_fault = ""
        self.shutdown_faults: dict[int, str] = {}
        self.shutdown_reads = 0
        self.clock = ManualClock()

    def pause(self) -> None:
        self.gate.set()
        if not self.resume.wait(5):
            raise TimeoutError

    def inspect_image(self, image_ref: str) -> JsonObject | None:
        image = super().inspect_image(image_ref)
        if self.mode == "reservation" and not self.gate.is_set():
            self.pause()
        return image

    def create_container(self, name: str, spec: Mapping[str, object]) -> JsonObject:
        created = super().create_container(name, spec)
        if self.mode == "creation":
            self.pause()
        return created

    def start_container(self, container_id: str) -> None:
        super().start_container(container_id)
        if self.mode != "unseen":
            path = cgroup_paths(container_id, self.host.cgroup_root)[0]
            path.mkdir(parents=True)
            (path / "cgroup.events").write_text("populated 1\n")

    def stop_container(self, container_id: str, *, timeout_seconds: int = 10) -> None:
        self.stop_timeouts.append(timeout_seconds)
        if self.stop_fault == "persistent":
            raise EngineError("timeout")
        if len(self.stop_timeouts) == 1 and self.stop_fault in (
            "before",
            "changed",
            "both",
        ):
            self.clock.elapsed += 7
            if self.stop_fault == "changed":
                state = cast(JsonObject, self.containers[container_id]["State"])
                state["StartedAt"] = "2026-12-19T21:00:04Z"
            raise EngineError("timeout")
        super().stop_container(container_id, timeout_seconds=timeout_seconds)
        if self.mode not in ("lingering", "unseen"):
            path = cgroup_paths(container_id, self.host.cgroup_root)[0]
            (path / "cgroup.events").unlink()
            path.rmdir()
        if self.stop_fault in ("after", "both"):
            raise EngineError("transport_error")

    def inspect_container(self, container_id_or_name: str) -> JsonObject | None:
        inspected = super().inspect_container(container_id_or_name)
        if inspected is None:
            return None
        if self.mode == "deadline" and self.reads >= 2:
            self.shutdown_reads += 1
            fault = self.shutdown_faults.get(self.shutdown_reads)
            if fault == "changed":
                cast(JsonObject, inspected["State"])["StartedAt"] = (
                    "2026-12-19T21:00:04Z"
                )
            elif fault is not None:
                self.clock.elapsed += 4
                raise EngineError(fault)
        status = cast(JsonObject, inspected["State"])["Status"]
        if status == "created":
            self.created_reads += 1
            if self.mode == "inspection" and self.created_reads == 2:
                self.pause()
        if status != "running":
            return inspected
        self.reads += 1
        if self.reads == 1:
            return inspected
        self.running.set()
        if self.mode == "deadline":
            if self.reads == 2:
                self.clock.elapsed = 5
            return inspected
        if self.mode == "wait":
            return inspected
        self.stop_exit_code = 0 if self.mode == "zero" else 1
        self.stop_container(container_id_or_name)
        if self.mode == "restart":
            self.containers[container_id_or_name]["RestartCount"] = 1
        return super().inspect_container(container_id_or_name)


def _candidate(
    tmp_path: Path,
    capture: Capture,
    mode: str,
    harness: TeamHarness = "codex",
) -> tuple[DockerWorkerExecutor, CandidateEngine, WorkerClaim]:
    config, host, claim = docker_profile(tmp_path, tmp_path / "engine.sock", harness)
    engine = CandidateEngine(host, mode)
    runtime = DockerRuntime(config.runtime, engine=engine)
    return (
        DockerWorkerExecutor(
            runtime,
            config.installation,
            host,
            capture.diagnostics,
            AuthorityClock(),
            harness=config.harness,
        ),
        engine,
        claim,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["zero", "failed"])
@pytest.mark.parametrize("harness", ["codex", "pi", "claude"])
async def test_candidate_releases_only_after_verified_exit_and_never_invents_a_result(
    tmp_path: Path, api_capture: Capture, mode: str, harness: TeamHarness
) -> None:
    executor, engine, claim = _candidate(tmp_path, api_capture, mode, harness)
    payload = executor.prepare_request(claim)
    digest = "sha256:" + sha256(payload).hexdigest()
    deadline = asyncio.get_running_loop().time() + 10

    outcome = await executor.execute(
        claim, payload, deadline=deadline, stop=asyncio.Event()
    )
    records = executor.runtime.registry.find_by_attempt(
        attempt_id=claim.attempt_id, execution_domain_id=claim.execution_domain_id
    )

    assert len(records) == 1
    assert records[0].state == BindingState.CLEANED
    assert not engine.containers
    assert not engine.volumes
    assert len(engine.create_payloads) == 1
    created = engine.create_payloads[0]
    labels = cast(JsonObject, created["Labels"])
    assert labels[LABEL_ROLE] == "candidate"
    assert labels[LABEL_REQUEST_DIGEST] == digest
    env = cast(list[str], created["Env"])
    assert all(item.startswith("KORA_REQUEST_") for item in env)
    assert base64.b64decode("".join(item.split("=", 1)[1] for item in env)) == payload
    assert BEARER not in str(created)
    sealed = json.loads(payload)
    assert sealed["providers"]["runtime"]["name"] == "docker"
    assert sealed["providers"]["harness"] == executor.installation.harness.record(
        harness
    )
    assert sealed["config"]["harness"] == harness
    assert sealed["config"]["tool_policy"] == {"deny": ["*"]}
    assert outcome.result is None
    assert outcome.error_class == (
        "artifact_invalid" if mode == "zero" else "harness_error"
    )
    closure = outcome.closure
    assert closure is not None
    assert closure.runtime is not None
    assert closure.runtime.scope == EvidenceScope.CONTAINER_CGROUP_V2
    assert closure.runtime.container is not None
    assert closure.runtime.container.container_id == records[0].container_id
    assert closure.runtime.container.labels.request_digest == digest
    (ack,) = closure.dispatchers
    filename = ack.quiescence.evidence_ref.removeprefix("registry:")
    leaf = executor.runtime.registry.root / "dispatchers" / filename
    assert FirstClosureRecord.model_validate_json(leaf.read_bytes()).closure == ack


def test_local_profile_rejects_a_docker_claim(
    tmp_path: Path, api_capture: Capture
) -> None:
    executor, engine, claim = _candidate(tmp_path, api_capture, "zero")

    with pytest.raises(FirstAgentMismatch):
        prepare_team_request(
            claim,
            executor.installation,
            version=executor.installation.harness.implementation_version,
        )

    assert not engine.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["lingering", "unseen", "restart"])
async def test_unverified_container_cannot_acknowledge_or_release(
    tmp_path: Path, api_capture: Capture, mode: str
) -> None:
    executor, engine, claim = _candidate(tmp_path, api_capture, mode)
    payload = executor.prepare_request(claim)
    deadline = asyncio.get_running_loop().time() + 10

    with pytest.raises(WorkerExecutionRefused):
        await executor.execute(claim, payload, deadline=deadline, stop=asyncio.Event())
    records = executor.runtime.registry.find_by_attempt(
        attempt_id=claim.attempt_id, execution_domain_id=claim.execution_domain_id
    )

    assert len(records) == 1
    assert records[0].termination is None
    assert engine.containers
    assert engine.volumes
    assert not list(executor.runtime.registry.root.rglob("*.first-closure.v1.json"))


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["stop", "cancel", "retry"])
async def test_worker_joins_and_cleans_a_running_candidate_on_interrupt(
    tmp_path: Path, api_capture: Capture, mode: str
) -> None:
    executor, engine, claim = _candidate(tmp_path, api_capture, "wait")
    if mode == "retry":
        engine.stop_fault = "before"
    payload = executor.prepare_request(claim)
    stop = asyncio.Event()
    deadline = asyncio.get_running_loop().time() + 10
    outcome = None

    task = asyncio.create_task(
        executor.execute(claim, payload, deadline=deadline, stop=stop)
    )
    started = await asyncio.to_thread(engine.running.wait, 5)
    if mode != "cancel":
        stop.set()
        outcome = await task
    else:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert started
    if mode != "cancel":
        assert outcome is not None
        assert outcome.closure is None
    assert engine.stop_timeouts == ([0, 0] if mode == "retry" else [0])
    assert not engine.containers
    assert not engine.volumes
    assert not list(executor.runtime.registry.root.rglob("*.first-closure.v1.json"))


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["creation", "inspection"])
@pytest.mark.parametrize("reason", ["cancel", "cutoff"])
async def test_interrupt_before_start_discards_only_verified_unstarted_resources(
    tmp_path: Path, api_capture: Capture, stage: str, reason: str
) -> None:
    executor, engine, claim = _candidate(tmp_path, api_capture, stage)
    executor = replace(executor, clock=engine.clock)
    payload = executor.prepare_request(claim)
    loop = asyncio.get_running_loop()
    outcome = None

    task = asyncio.create_task(
        executor.execute(
            claim, payload, deadline=loop.time() + 10, stop=asyncio.Event()
        )
    )
    gated = await asyncio.to_thread(engine.gate.wait, 5)
    if reason == "cancel":
        task.cancel()
        loop.call_soon(engine.resume.set)
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        engine.clock.elapsed = 11
        engine.resume.set()
        outcome = await task
    records = executor.runtime.registry.find_by_attempt(
        attempt_id=claim.attempt_id, execution_domain_id=claim.execution_domain_id
    )

    assert gated
    assert not any(op == "start_container" for op, _ in engine.calls)
    assert not engine.stop_timeouts
    assert not engine.containers
    assert not engine.volumes
    assert len(records) == 1
    assert records[0].started_at is None
    assert records[0].termination is None
    assert not list(executor.runtime.registry.root.rglob("*.first-closure.v1.json"))
    if reason == "cutoff":
        assert outcome is not None
        assert outcome.closure is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "conflict", ["start", "running", "cgroup", "volume", "identity"]
)
async def test_unproven_prestart_state_retains_the_binding_and_resources(
    tmp_path: Path, api_capture: Capture, conflict: str
) -> None:
    executor, engine, claim = _candidate(tmp_path, api_capture, "inspection")
    payload = executor.prepare_request(claim)
    loop = asyncio.get_running_loop()
    task = asyncio.create_task(
        executor.execute(
            claim, payload, deadline=loop.time() + 10, stop=asyncio.Event()
        )
    )
    gated = await asyncio.to_thread(engine.gate.wait, 5)
    (container_id,) = engine.containers
    record = engine.containers[container_id]
    if conflict == "start":
        cast(JsonObject, record["State"])["StartedAt"] = engine.started_at_value
    elif conflict == "running":
        cast(JsonObject, record["State"])["Running"] = True
    elif conflict == "cgroup":
        cgroup_paths(container_id, engine.host.cgroup_root)[0].mkdir(parents=True)
    elif conflict == "volume":
        next(iter(engine.volumes.values()))["Labels"] = {}
    else:
        record["Name"] = "/foreign"

    task.cancel()
    loop.call_soon(engine.resume.set)
    with pytest.raises(asyncio.CancelledError):
        await task
    records = executor.runtime.registry.find_by_attempt(
        attempt_id=claim.attempt_id, execution_domain_id=claim.execution_domain_id
    )

    assert gated
    assert not any(op == "start_container" for op, _ in engine.calls)
    assert engine.containers
    assert engine.volumes
    assert len(records) == 1
    assert records[0].termination is None
    assert not list(executor.runtime.registry.root.rglob("*.first-closure.v1.json"))


def _with_deadline(claim: WorkerClaim, clock: ManualClock) -> WorkerClaim:
    value = DeadlineValue(
        at=instant_text(clock.now() + timedelta(seconds=6)),
        scope_kind="attempt",
        scope_id=claim.attempt_id,
        clock_uncertainty_us="1000000",
        grace_seconds=30,
    )
    return claim.model_copy(
        update={"deadline": DeadlineEnvelope(version=1, value=value)}
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fault", "elapsed", "expected"),
    [
        ("", 5, [30]),
        ("before", 5, [30, 23]),
        ("after", 5, [30]),
        ("both", 5, [30, 23]),
        ("", 20, [15]),
        ("", 36, [0]),
    ],
)
async def test_deadline_stop_preserves_original_escalation_and_verifies_exit(
    tmp_path: Path, api_capture: Capture, fault: str, elapsed: int, expected: list[int]
) -> None:
    executor, engine, claim = _candidate(tmp_path, api_capture, "wait")
    executor = replace(executor, clock=engine.clock)
    engine.stop_fault = fault
    claim = _with_deadline(claim, engine.clock)
    payload = executor.prepare_request(claim)
    stop = asyncio.Event()
    deadline = asyncio.get_running_loop().time() + 60

    task = asyncio.create_task(
        executor.execute(claim, payload, deadline=deadline, stop=stop)
    )
    started = await asyncio.to_thread(engine.running.wait, 5)
    engine.clock.elapsed = elapsed
    outcome = await asyncio.wait_for(task, 5)
    records = executor.runtime.registry.find_by_attempt(
        attempt_id=claim.attempt_id, execution_domain_id=claim.execution_domain_id
    )

    assert started
    assert engine.stop_timeouts == expected
    assert len(records) == 1
    assert records[0].state == BindingState.CLEANED
    assert records[0].termination is not None
    assert records[0].termination.cgroup_absent
    assert not engine.containers
    assert not engine.volumes
    assert outcome.closure is None
    assert not list(executor.runtime.registry.root.rglob("*.first-closure.v1.json"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reads", "stop_fault", "timeouts"),
    [
        ({1: "timeout"}, "", [26]),
        ({1: "transport_error"}, "", [26]),
        ({2: "timeout"}, "", [30]),
        ({2: "transport_error"}, "", [30]),
        ({2: "timeout"}, "before", [30, 19]),
        ({2: "transport_error"}, "after", [30]),
        ({3: "timeout"}, "both", [30, 23]),
    ],
)
async def test_shutdown_retries_inspection_without_restarting_stop_grace(
    tmp_path: Path,
    api_capture: Capture,
    reads: dict[int, str],
    stop_fault: str,
    timeouts: list[int],
) -> None:
    executor, engine, claim = _candidate(tmp_path, api_capture, "deadline")
    executor = replace(executor, clock=engine.clock)
    engine.shutdown_faults = reads
    engine.stop_fault = stop_fault
    claim = _with_deadline(claim, engine.clock)
    payload = executor.prepare_request(claim)
    deadline = asyncio.get_running_loop().time() + 10

    outcome = await executor.execute(
        claim, payload, deadline=deadline, stop=asyncio.Event()
    )
    records = executor.runtime.registry.find_by_attempt(
        attempt_id=claim.attempt_id, execution_domain_id=claim.execution_domain_id
    )

    assert engine.shutdown_reads > max(reads)
    assert engine.stop_timeouts == timeouts
    assert len(records) == 1
    assert records[0].state == BindingState.CLEANED
    assert records[0].termination is not None
    assert records[0].termination.cgroup_absent
    assert not engine.containers
    assert not engine.volumes
    assert outcome.closure is None
    assert not list(executor.runtime.registry.root.rglob("*.first-closure.v1.json"))


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", [1, 2], ids=["before_stop", "confirmation"])
@pytest.mark.parametrize(
    "fault", ["timeout", "transport_error", "changed", "unexpected_status"]
)
async def test_shutdown_refuses_unresolved_or_conflicting_inspections(
    tmp_path: Path, api_capture: Capture, stage: int, fault: str
) -> None:
    executor, engine, claim = _candidate(tmp_path, api_capture, "deadline")
    executor = replace(executor, clock=engine.clock)
    engine.shutdown_faults = (
        {stage: fault}
        if fault == "unexpected_status"
        else {stage: "timeout", stage + 1: fault}
    )
    claim = _with_deadline(claim, engine.clock)
    payload = executor.prepare_request(claim)
    deadline = asyncio.get_running_loop().time() + 10

    with pytest.raises(WorkerExecutionRefused):
        await executor.execute(claim, payload, deadline=deadline, stop=asyncio.Event())
    records = executor.runtime.registry.find_by_attempt(
        attempt_id=claim.attempt_id, execution_domain_id=claim.execution_domain_id
    )

    assert engine.shutdown_reads == max(engine.shutdown_faults)
    assert engine.stop_timeouts == ([] if stage == 1 else [30])
    assert engine.containers
    assert engine.volumes
    assert len(records) == 1
    assert records[0].state == BindingState.RUNNING
    assert records[0].termination is None
    assert not list(executor.runtime.registry.root.rglob("*.first-closure.v1.json"))


@pytest.mark.asyncio
@pytest.mark.parametrize(("fault", "attempts"), [("changed", 1), ("persistent", 2)])
async def test_stop_conflict_or_exhausted_retries_cannot_release_or_acknowledge(
    tmp_path: Path, api_capture: Capture, fault: str, attempts: int
) -> None:
    executor, engine, claim = _candidate(tmp_path, api_capture, "wait")
    engine.stop_fault = fault
    payload = executor.prepare_request(claim)
    stop = asyncio.Event()
    deadline = asyncio.get_running_loop().time() + 10

    task = asyncio.create_task(
        executor.execute(claim, payload, deadline=deadline, stop=stop)
    )
    started = await asyncio.to_thread(engine.running.wait, 5)
    stop.set()
    with pytest.raises(WorkerExecutionRefused):
        await task
    records = executor.runtime.registry.find_by_attempt(
        attempt_id=claim.attempt_id, execution_domain_id=claim.execution_domain_id
    )

    assert started
    assert engine.stop_timeouts == [0] * attempts
    assert engine.containers
    assert engine.volumes
    assert len(records) == 1
    assert records[0].termination is None
    assert not list(executor.runtime.registry.root.rglob("*.first-closure.v1.json"))


@pytest.mark.asyncio
async def test_exact_grant_cannot_race_the_original_submission(
    tmp_path: Path, api_capture: Capture
) -> None:
    executor, engine, claim = _candidate(tmp_path, api_capture, "reservation")
    payload = executor.prepare_request(claim)
    stop = asyncio.Event()
    deadline = asyncio.get_running_loop().time() + 10

    original = asyncio.create_task(
        executor.execute(claim, payload, deadline=deadline, stop=stop)
    )
    gated = await asyncio.to_thread(engine.gate.wait, 5)
    try:
        with pytest.raises(WorkerExecutionRefused):
            await executor.execute(claim, payload, deadline=deadline, stop=stop)
    finally:
        engine.resume.set()
        outcome = await original

    assert gated
    assert outcome.closure is not None
    assert engine.calls.count(("inspect_image", IMAGE_REF)) == 1
    assert len(engine.create_payloads) == 1


@pytest.mark.asyncio
async def test_exact_grant_replays_only_before_reservation(
    tmp_path: Path, api_capture: Capture
) -> None:
    executor, engine, claim = _candidate(tmp_path, api_capture, "failed")
    payload = executor.prepare_request(claim)
    image = engine.images.pop(IMAGE_REF)
    stop = asyncio.Event()
    deadline = asyncio.get_running_loop().time() + 10

    with pytest.raises(WorkerExecutionRefused):
        await executor.execute(claim, payload, deadline=deadline, stop=stop)
    initial = executor.runtime.registry.find_by_attempt(
        attempt_id=claim.attempt_id, execution_domain_id=claim.execution_domain_id
    )
    engine.images[IMAGE_REF] = image
    outcome = await executor.execute(claim, payload, deadline=deadline, stop=stop)
    with pytest.raises(WorkerExecutionRefused):
        await executor.execute(claim, payload, deadline=deadline, stop=stop)

    assert not initial
    assert outcome.closure is not None
    assert len(engine.create_payloads) == 1
    assert not engine.containers
    assert not engine.volumes


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["conflict", "ambiguous"])
async def test_replay_rejects_changed_grants_and_ambiguous_creates(
    tmp_path: Path, api_capture: Capture, failure: str
) -> None:
    executor, engine, claim = _candidate(tmp_path, api_capture, "failed")
    payload = executor.prepare_request(claim)
    stop = asyncio.Event()
    deadline = asyncio.get_running_loop().time() + 10
    if failure == "ambiguous":
        engine.fail_create_after_commit = True
        replay = claim
    else:
        engine.images.clear()
        grant = claim.current_grant.model_copy(update={"dispatcher_id": "different"})
        history = claim.grant_history
        replay = claim.model_copy(
            update={
                "dispatcher_id": grant.dispatcher_id,
                "current_grant": grant,
                "grant_history": history.model_copy(
                    update={"digest": chain_step(history.seed(), record_bytes(grant))}
                ),
            }
        )
    replay_payload = executor.prepare_request(replay)

    with pytest.raises(WorkerExecutionRefused):
        await executor.execute(claim, payload, deadline=deadline, stop=stop)
    engine.images[IMAGE_REF] = {"Id": IMAGE_DIGEST}
    calls = list(engine.calls)
    (grant_path,) = executor.runtime.registry.root.rglob("*.first-grant.v1.json")
    original = grant_path.read_bytes()
    with pytest.raises(WorkerExecutionRefused):
        await executor.execute(replay, replay_payload, deadline=deadline, stop=stop)
    records = executor.runtime.registry.find_by_attempt(
        attempt_id=claim.attempt_id, execution_domain_id=claim.execution_domain_id
    )

    assert engine.calls == calls
    assert grant_path.read_bytes() == original
    assert not list(executor.runtime.registry.root.rglob("*.first-closure.v1.json"))
    if failure == "ambiguous":
        assert len(records) == 1
        assert records[0].state == BindingState.CREATING
        assert engine.containers
        assert engine.volumes
    else:
        assert not records


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", ["codex", "pi", "claude"])
@pytest.mark.parametrize("problem", ["claim", "pin", "tools"])
async def test_mismatched_harness_or_policy_cannot_seal_or_submit(
    tmp_path: Path,
    api_capture: Capture,
    harness: TeamHarness,
    problem: str,
) -> None:
    state = FakeEngineState(images={IMAGE_REF: {"Id": IMAGE_DIGEST, "Config": {}}})
    settings = read_http_worker_settings(docker_environment())
    with run_fake_engine(state) as engine:
        config, host, claim = docker_profile(tmp_path, engine.socket_path, harness)
        path = tmp_path / "worker.json"
        path.write_text(config.model_dump_json())
        executor = open_docker_worker(
            path, settings, api_capture.diagnostics, AuthorityClock(), host=host
        )
        startup_requests = list(state.requests)
        payload = executor.prepare_request(claim)
        if problem == "pin":
            installation = executor.installation
            version = CODEX_VERSION if harness == "pi" else PI_SUITE_VERSION
            provider = installation.harness.model_copy(
                update={"implementation_version": version}
            )
            executor = replace(
                executor,
                installation=installation.model_copy(update={"harness": provider}),
            )
        else:
            resolved = OpaqueObject(claim.resolved_config)
            if problem == "claim":
                resolved["harness"] = "codex" if harness == "pi" else "pi"
            else:
                resolved["tool_policy"] = {"deny": []}
            claim = claim.model_copy(update={"resolved_config": resolved})
        deadline = asyncio.get_running_loop().time() + 10

        with pytest.raises(WorkerExecutionRefused):
            executor.prepare_request(claim)
        with pytest.raises(WorkerExecutionRefused):
            await executor.execute(
                claim, payload, deadline=deadline, stop=asyncio.Event()
            )

    assert state.requests == startup_requests
    assert not (executor.runtime.registry.root / "dispatchers").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", ["codex", "pi", "claude"])
@pytest.mark.parametrize(
    "problem", ["digest", "history", "local", "credentials", "publish"]
)
async def test_refuses_foreign_or_unsupported_work_before_docker_submission(
    tmp_path: Path, api_capture: Capture, problem: str, harness: TeamHarness
) -> None:
    executor, engine, claim = _candidate(tmp_path, api_capture, "zero", harness)
    payload = executor.prepare_request(claim)
    if problem == "digest":
        payload += b" "
    elif problem == "history":
        history = claim.grant_history.model_copy(update={"digest": "0" * 64})
        claim = claim.model_copy(update={"grant_history": history})
    elif problem == "local":
        context = claim.execution_context.model_copy(update={"runtime": "local"})
        claim = claim.model_copy(update={"execution_context": context})
    elif problem == "credentials":
        claim = claim.model_copy(
            update={"secret_aliases": OpaqueObject({"a": "secret"})}
        )
    else:
        config = OpaqueObject({**claim.resolved_config, "publish": "git"})
        claim = claim.model_copy(update={"resolved_config": config})
    deadline = asyncio.get_running_loop().time() + 10

    with pytest.raises(WorkerExecutionRefused):
        await executor.execute(claim, payload, deadline=deadline, stop=asyncio.Event())

    assert not engine.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", ["codex", "pi", "claude"])
@pytest.mark.parametrize(
    "mode",
    [
        "idle",
        "claim",
        "redirect",
        "untrusted",
        "lingering",
        "history",
        "unverified",
        "initial_recovery",
        "initial_publication",
        "closing_recovery",
        "closing_publication",
        "busy_closure",
        "busy_unverified",
        "closure_conflict",
    ],
)
async def test_qualified_worker_uses_verified_https_and_reports_only_proven_closure(
    tmp_path: Path, api_capture: Capture, mode: str, harness: TeamHarness
) -> None:
    authority = create_authority(tmp_path)
    clock = AuthorityClock()
    diagnostics = api_capture.diagnostics
    calls: list[str] = []
    authenticated: list[bool] = []
    registrations: list[JsonObject] = []
    claims: list[JsonObject] = []
    heartbeats: list[WorkerHeartbeat] = []
    grant_engine_counts: list[int] = []
    poll_saw_running: list[bool] = []
    closures: list[WorkerHeartbeat] = []
    running = threading.Event()
    polled_twice = threading.Event()
    reported: list[JsonObject] = []
    state = FakeEngineState(images={IMAGE_REF: {"Id": IMAGE_DIGEST, "Config": {}}})
    before = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
    initial_refusal = mode in ("history", "initial_recovery", "initial_publication")
    busy = mode in ("busy_closure", "busy_unverified")
    require_polls = mode in ("closing_recovery", "busy_closure")
    closing_refusal = mode in (
        "unverified",
        "closing_recovery",
        "closing_publication",
        "busy_unverified",
    )
    publication = PublicationExpectation(
        binding="local",
        binding_revision=1,
        credential_mode="local_credential_free",
        operation_id="publish",
        prepared_digest="sha256:" + "a" * 64,
        destination_digest="sha256:" + "b" * 64,
    )
    code = None

    def inspect_candidate(container_id: str, container: JsonObject) -> None:
        status = cast(JsonObject, container["State"])
        if status["Status"] != "running":
            return
        group = cgroup_paths(container_id, host.cgroup_root)[1]
        events = group / "cgroup.events"
        if not events.exists():
            group.mkdir(parents=True)
            events.write_text("populated 1\n")
            running.set()
            return
        if require_polls and not polled_twice.is_set():
            return
        running.clear()
        status.update(
            Status="exited", Pid=0, ExitCode=1, FinishedAt="2026-12-19T21:00:03Z"
        )
        if mode != "lingering":
            events.unlink()
            group.rmdir()

    async def reply(request: Request) -> Response:
        path = request.url.path
        calls.append(path)
        authenticated.append(request.headers["authorization"] == "Bearer " + BEARER)
        body = cast(JsonObject, await request.json())
        if path == "/api/v1/workers":
            registrations.append(body)
            if mode == "redirect":
                return RedirectResponse("/redirected")
            return JSONResponse(
                {
                    "worker_id": body["name"],
                    "incarnation_id": body["incarnation_id"],
                    "registered_at": clock.now().isoformat(),
                }
            )
        if path == "/api/v1/workers/team-worker/claims":
            claims.append(body)
            return JSONResponse(
                {"claim": None if mode == "idle" else claim.model_dump(mode="json")}
            )
        if path == heartbeat_path:
            heartbeat = WorkerHeartbeat.model_validate(body)
            heartbeats.append(heartbeat)
            closing = heartbeat.evidence is not None
            if closing:
                closures.append(heartbeat)
                actions = ["report_result"]
            else:
                actions = (
                    ["observe", "retire"] if seal_path in calls else ["seal_request"]
                )
                if len(heartbeats) <= 2:
                    grant_engine_counts.append(len(state.requests))
                elif not closures:
                    poll_saw_running.append(running.is_set())
                    if poll_saw_running.count(True) == 2:
                        polled_twice.set()
            stage = "closing" if closing else "initial"
            history = claim.grant_history.model_dump(mode="json")
            if closing and len(closures) == 1 and (busy or mode == "closure_conflict"):
                error = (
                    lock_timeout_error(request_id="req_busy")
                    if busy
                    else definitive_error(
                        ApiErrorCode.CONFLICT, request_id="req_conflict"
                    )
                )
                return JSONResponse(error.model_dump(mode="json"), status_code=409)
            if mode == "history" or (
                mode in ("unverified", "busy_unverified") and closing
            ):
                history["digest"] = "0" * 64
            return JSONResponse(
                {
                    "desired_state": "run",
                    "lease_until": (clock.now() + timedelta(seconds=120)).isoformat(),
                    "mode": "recover" if mode == f"{stage}_recovery" else "execute",
                    "publication": publication.model_dump(mode="json")
                    if mode == f"{stage}_publication"
                    else None,
                    "permitted_actions": actions,
                    "grant_history": None if closing else history,
                    "grant_history_verified": history if closing else None,
                }
            )
        if path == seal_path:
            return JSONResponse(
                {
                    "accepted": "seal",
                    "attempt_id": claim.attempt_id,
                    "request_digest": body["request_digest"],
                }
            )
        reported.append(body)
        return JSONResponse(
            {
                "accepted": "complete",
                "outcome": "failed",
                "attempt_id": claim.attempt_id,
                "request_digest": body["request_digest"],
            }
        )

    app = Starlette(routes=[Route("/{path:path}", reply, methods=["POST"])])
    with run_fake_engine(state) as engine:
        config, host, claim = docker_profile(tmp_path, engine.socket_path, harness)
        heartbeat_path = f"/api/v1/attempts/{claim.attempt_id}/heartbeat"
        agent_path = f"/api/v1/worker-agent/attempts/{claim.attempt_id}"
        seal_path = f"{agent_path}/seal"
        grant_check = WorkerHeartbeat(
            lease_epoch=claim.lease_epoch, dispatcher_id=claim.dispatcher_id
        )
        state.on_inspect = inspect_candidate
        path = tmp_path / "worker.json"
        path.write_text(config.model_dump_json())
        async with running_tls_server(app, authority.context, 0, diagnostics) as url:
            settings = read_http_worker_settings(
                {**docker_environment(), "HTTPS_PROXY": "http://127.0.0.1:1"},
                url=url,
                ca_bundle=None if mode == "untrusted" else str(authority.bundle),
            )
            executor = open_docker_worker(path, settings, diagnostics, clock, host=host)
            operation = run_http_worker(
                settings,
                diagnostics,
                clock,
                executor=executor,
                prepare_request=executor.prepare_request,
                process=executor.process,
                version="1",
                once=True,
            )
            if mode in ("redirect", "untrusted"):
                with pytest.raises(ClientError):
                    await operation
            elif mode == "closure_conflict":
                with pytest.raises(ApiError) as refused:
                    await operation
                assert refused.value.code == ApiErrorCode.CONFLICT
            elif mode == "lingering" or initial_refusal or closing_refusal:
                with pytest.raises(WorkerExecutionRefused):
                    await operation
            else:
                code = await operation

    assert code == (0 if mode in ("idle", "claim", "busy_closure") else None)
    assert all(authenticated)
    assert {sig: signal.getsignal(sig) for sig in before} == before
    assert [request.method for request in state.requests[:2]] == ["GET", "GET"]
    if mode in ("idle", "redirect", "untrusted") or initial_refusal:
        assert len(state.requests) == 2
    assert BEARER not in str(state.requests)
    assert BEARER not in str(api_capture.finish())
    if mode == "untrusted":
        assert calls == []
    elif mode == "redirect":
        assert calls == ["/api/v1/workers"]
    else:
        assert registrations[0]["runtime"] == "docker"
        assert registrations[0]["process"] == host.process.model_dump(mode="json")
        assert claims[0]["runtime"] == "docker"
        assert calls[:2] == ["/api/v1/workers", "/api/v1/workers/team-worker/claims"]
        if mode == "idle":
            assert len(calls) == 2
        elif initial_refusal:
            assert calls[2:] == [heartbeat_path]
            assert heartbeats == [grant_check]
            assert not reported
        else:
            assert grant_engine_counts == [2, 2]
            assert heartbeats[:2] == [grant_check, grant_check]
            assert heartbeats[2:] == [grant_check] * len(poll_saw_running) + closures
            if require_polls:
                assert poll_saw_running.count(True) >= 2
            expected = [heartbeat_path, seal_path, heartbeat_path]
            expected.extend([heartbeat_path] * (len(poll_saw_running) + len(closures)))
            if mode in ("claim", "busy_closure"):
                expected.append(f"{agent_path}/complete")
            assert calls[2:] == expected
            if mode == "lingering":
                assert state.containers
                assert state.volumes
                assert not closures
                assert not reported
                return
            assert not state.containers
            assert not state.volumes
            assert len(closures) == (2 if busy else 1)
            if busy:
                assert closures[0] == closures[1]
                assert len(claims) == 1
            closure = closures[0].evidence
            assert closure is not None
            assert closures[0] == WorkerHeartbeat(
                lease_epoch=claim.lease_epoch,
                dispatcher_id=claim.dispatcher_id,
                evidence=closure,
                grant_history_complete=claim.grant_history,
            )
            assert closure.runtime is not None
            assert closure.runtime.kind == "normal_completion"
            assert closure.runtime.scope == EvidenceScope.CONTAINER_CGROUP_V2
            assert closure.runtime.container is not None
            if closing_refusal or mode == "closure_conflict":
                assert not reported
                return
            assert len(reported) == 1
            assert reported[0]["error_class"] == "harness_error"
            assert "result" not in reported[0]
            assert closure.runtime.container.labels.request_digest == (
                "sha256:" + str(reported[0]["request_digest"])
            )


def test_claude_selector_cannot_override_another_docker_binding(
    tmp_path: Path, api_capture: Capture
) -> None:
    with run_fake_engine() as engine:
        config, host, _ = docker_profile(tmp_path, engine.socket_path, "pi")
        path = tmp_path / "worker.json"
        path.write_text(config.model_dump_json())
        settings = read_http_worker_settings(docker_environment())

        with pytest.raises(HttpWorkerConfigError) as refused:
            open_docker_worker(
                path,
                settings,
                api_capture.diagnostics,
                AuthorityClock(),
                host=host,
                require_claude=True,
            )

    assert refused.value.reason == "invalid_harness"
    assert not engine.state.requests
    assert not Path(config.runtime.state_root).exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode", "expected_calls"),
    [("one_lock_timeout", 2), ("two_lock_timeouts", 2), ("definitive_conflict", 1)],
)
async def test_check_grant_retries_one_lock_timeout_and_refuses_definitive_conflict(
    tmp_path: Path, mode: str, expected_calls: int
) -> None:
    clock = AuthorityClock()
    seen: list[WorkerHeartbeat] = []
    with run_fake_engine() as engine:
        _, _, claim = docker_profile(tmp_path, engine.socket_path, "codex")
    expected_lease = clock.now() + timedelta(seconds=120)

    async def reply(request: Request) -> Response:
        seen.append(WorkerHeartbeat.model_validate(await request.json()))
        if (
            mode == "definitive_conflict"
            or (mode == "one_lock_timeout" and len(seen) == 1)
            or mode == "two_lock_timeouts"
        ):
            error = (
                definitive_error(ApiErrorCode.CONFLICT, request_id="req_conflict")
                if mode == "definitive_conflict"
                else lock_timeout_error(request_id=f"req_busy_{len(seen)}")
            )
            return JSONResponse(error.model_dump(mode="json"), status_code=409)
        return JSONResponse(
            {
                "desired_state": "run",
                "lease_until": expected_lease.isoformat(),
                "mode": "execute",
                "permitted_actions": ["seal_request"],
                "grant_history": claim.grant_history.model_dump(mode="json"),
                "grant_history_verified": None,
            }
        )

    app = Starlette(routes=[Route("/{path:path}", reply, methods=["POST"])])
    async with KoraClient("http://127.0.0.1", BEARER, asgi_app=app) as client:
        if mode == "one_lock_timeout":
            lease = await check_grant(client, claim)
            failed = None
        else:
            lease = None
            with pytest.raises(ApiError) as caught:
                await check_grant(client, claim)
            failed = caught.value

    assert len(seen) == expected_calls
    assert all(
        item
        == WorkerHeartbeat(
            lease_epoch=claim.lease_epoch, dispatcher_id=claim.dispatcher_id
        )
        for item in seen
    )
    if mode == "one_lock_timeout":
        assert lease is not None
        assert lease.desired_state == "run"
        assert lease.lease_until == expected_lease
    else:
        assert failed is not None
        assert failed.status == 409
        assert failed.code == ApiErrorCode.CONFLICT
