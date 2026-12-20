import asyncio
import base64
import json
import signal
import threading
from datetime import timedelta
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
from kora.client.errors import ClientError
from kora.conformance.capture import Capture
from kora.models.first_agent import prepare_team_request
from kora.models.graphs import OpaqueObject
from kora.models.worker_claims import WorkerClaim
from kora.plugins.runtime.docker import (
    LABEL_REQUEST_DIGEST,
    LABEL_ROLE,
    BindingState,
    DockerRuntime,
    DockerRuntimeConfiguration,
    cgroup_paths,
)
from kora.plugins.runtime.docker.spec import JsonObject
from kora.protocols.evidence import EvidenceScope
from kora.protocols.first_agent import FirstAgentMismatch
from kora.protocols.history import chain_step, record_bytes
from kora.protocols.worker_heartbeats import WorkerHeartbeat
from kora.runner.registry import FirstClosureRecord
from kora.standalone.team_docker_worker import (
    DockerHost,
    DockerWorkerConfiguration,
    DockerWorkerExecutor,
    open_docker_worker,
)
from kora.standalone.team_http_worker_loop import (
    FORBIDDEN_WORKER_ENV,
    HttpWorkerConfigError,
    WorkerExecutionRefused,
    read_http_worker_settings,
    run_http_worker,
    run_worker_command,
)
from tests.api.claim_support import BEARER
from tests.api.support import api_capture
from tests.engine.test_container_evidence import make_team_worker
from tests.plugins.authentication.support import AuthorityClock
from tests.plugins.runtime.docker.fake_engine import FakeEngineState, run_fake_engine
from tests.plugins.runtime.docker.memory_engine import InMemoryDockerEngine
from tests.plugins.runtime.docker.test_runtime import IMAGE_DIGEST, IMAGE_REF
from tests.support.https_fixture import create_authority
from tests.team_authorization.test_team_server_cli_and_worker import (
    free_port,
    running_tls_server,
)

__all__ = ["api_capture"]


def _environment() -> dict[str, str]:
    return {
        "KORA_URL": "https://127.0.0.1:8443",
        "KORA_WORKER_TOKEN": BEARER,
        "KORA_WORKER_ID": "team-worker",
        "KORA_WORKER_INCARNATION_ID": "inc-1",
        "KORA_WORKER_EXECUTION_DOMAIN_ID": "domain-1",
        "KORA_WORKER_RUNTIME": "docker",
    }


def _profile(
    root: Path, socket: Path
) -> tuple[DockerWorkerConfiguration, DockerHost, WorkerClaim]:
    worker, claim, _ = make_team_worker("docker", EvidenceScope.CONTAINER_CGROUP_V2)
    process = worker.registration.process.model_copy(update={"pid_namespace": "pid-1"})
    grant = claim.current_grant.model_copy(update={"process": process})
    history = claim.grant_history
    context = claim.execution_context.model_copy(update={"runtime": "docker"})
    bound = claim.model_copy(
        update={
            "execution_context": context,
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
    installation = worker.installation.model_copy(update={"runtime": selected})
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
    app = compose_application(_environment(), api_capture.diagnostics)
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
    environment = {**_environment(), key: "sensitive-marker"}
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
    app = compose_application(_environment(), api_capture.diagnostics)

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
    settings = read_http_worker_settings(_environment())
    with run_fake_engine(state) as engine:
        config, host, _ = _profile(tmp_path, engine.socket_path)
        path = tmp_path / "worker.json"
        raw = config.model_dump(mode="json")
        changes: dict[str, object] = {
            "incarnation": {"incarnation_id": "other"},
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

        with pytest.raises(HttpWorkerConfigError) as refused:
            open_docker_worker(
                path, settings, api_capture.diagnostics, AuthorityClock(), host=host
            )

    assert refused.value.reason == "worker_runtime_unavailable"
    assert all(request.method == "GET" for request in state.requests)
    assert "sensitive-marker" not in str(api_capture.finish())


def test_once_command_registers_and_claims_with_a_qualified_host(
    tmp_path: Path, api_capture: Capture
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
        config, host, _ = _profile(tmp_path, engine.socket_path)
        path = tmp_path / "worker.json"
        path.write_text(config.model_dump_json())
        server.socket = authority.context.wrap_socket(server.socket, server_side=True)
        thread = threading.Thread(target=server.serve_forever, args=(0.05,))
        thread.start()

        try:
            code = run_worker_command(
                _environment(),
                api_capture.diagnostics,
                errors.append,
                url=f"https://127.0.0.1:{server.server_port}",
                ca_bundle=str(authority.bundle),
                docker_config=str(path),
                docker_host=host,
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


class CandidateEngine(InMemoryDockerEngine):
    def __init__(self, host: DockerHost, mode: str) -> None:
        super().__init__(images={IMAGE_REF: {"Id": IMAGE_DIGEST}})
        self.host = host
        self.mode = mode
        self.running = threading.Event()
        self.reads = 0

    def start_container(self, container_id: str) -> None:
        super().start_container(container_id)
        if self.mode != "unseen":
            path = cgroup_paths(container_id, self.host.cgroup_root)[0]
            path.mkdir(parents=True)
            (path / "cgroup.events").write_text("populated 1\n")

    def stop_container(self, container_id: str, *, timeout_seconds: int = 10) -> None:
        super().stop_container(container_id, timeout_seconds=timeout_seconds)
        if self.mode not in ("lingering", "unseen"):
            path = cgroup_paths(container_id, self.host.cgroup_root)[0]
            (path / "cgroup.events").unlink()
            path.rmdir()

    def inspect_container(self, container_id_or_name: str) -> JsonObject | None:
        inspected = super().inspect_container(container_id_or_name)
        if (
            inspected is None
            or cast(JsonObject, inspected["State"])["Status"] != "running"
        ):
            return inspected
        self.reads += 1
        if self.reads == 1:
            return inspected
        self.running.set()
        if self.mode == "wait":
            return inspected
        self.stop_exit_code = 0 if self.mode == "zero" else 1
        self.stop_container(container_id_or_name)
        if self.mode == "restart":
            self.containers[container_id_or_name]["RestartCount"] = 1
        return super().inspect_container(container_id_or_name)


def _candidate(
    tmp_path: Path, capture: Capture, mode: str
) -> tuple[DockerWorkerExecutor, CandidateEngine, WorkerClaim]:
    config, host, claim = _profile(tmp_path, tmp_path / "engine.sock")
    engine = CandidateEngine(host, mode)
    runtime = DockerRuntime(config.runtime, engine=engine)
    return (
        DockerWorkerExecutor(
            runtime, config.installation, host, capture.diagnostics, AuthorityClock()
        ),
        engine,
        claim,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["zero", "failed"])
async def test_candidate_releases_only_after_verified_exit_and_never_invents_a_result(
    tmp_path: Path, api_capture: Capture, mode: str
) -> None:
    executor, engine, claim = _candidate(tmp_path, api_capture, mode)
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
    assert json.loads(payload)["providers"]["runtime"]["name"] == "docker"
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
    with pytest.raises(FirstAgentMismatch):
        prepare_team_request(
            claim,
            executor.installation,
            version=executor.installation.harness.implementation_version,
        )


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
@pytest.mark.parametrize("mode", ["stop", "cancel"])
async def test_worker_joins_and_cleans_a_running_candidate_on_interrupt(
    tmp_path: Path, api_capture: Capture, mode: str
) -> None:
    executor, engine, claim = _candidate(tmp_path, api_capture, "wait")
    payload = executor.prepare_request(claim)
    stop = asyncio.Event()
    deadline = asyncio.get_running_loop().time() + 10

    task = asyncio.create_task(
        executor.execute(claim, payload, deadline=deadline, stop=stop)
    )
    started = await asyncio.to_thread(engine.running.wait, 5)
    if mode == "stop":
        stop.set()
        outcome = await task
        assert outcome.closure is None
    else:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert started
    assert not engine.containers
    assert not engine.volumes
    assert not list(executor.runtime.registry.root.rglob("*.first-closure.v1.json"))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "problem", ["digest", "history", "local", "credentials", "publish"]
)
async def test_refuses_foreign_or_unsupported_work_before_docker_submission(
    tmp_path: Path, api_capture: Capture, problem: str
) -> None:
    executor, engine, claim = _candidate(tmp_path, api_capture, "zero")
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
@pytest.mark.parametrize(
    "mode",
    ["idle", "claim", "redirect", "untrusted", "lingering", "history", "unverified"],
)
async def test_qualified_worker_uses_verified_https_and_reports_only_proven_closure(
    tmp_path: Path, api_capture: Capture, mode: str
) -> None:
    authority = create_authority(tmp_path)
    port = free_port()
    clock = AuthorityClock()
    diagnostics = api_capture.diagnostics
    calls: list[str] = []
    heartbeats: list[WorkerHeartbeat] = []
    reported: list[JsonObject] = []
    state = FakeEngineState(images={IMAGE_REF: {"Id": IMAGE_DIGEST, "Config": {}}})
    before = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}

    def inspect_candidate(container_id: str, container: JsonObject) -> None:
        status = cast(JsonObject, container["State"])
        if status["Status"] != "running":
            return
        group = cgroup_paths(container_id, host.cgroup_root)[1]
        events = group / "cgroup.events"
        if not events.exists():
            group.mkdir(parents=True)
            events.write_text("populated 1\n")
            return
        status.update(
            Status="exited", Pid=0, ExitCode=1, FinishedAt="2026-12-19T21:00:03Z"
        )
        if mode != "lingering":
            events.unlink()
            group.rmdir()

    async def reply(request: Request) -> Response:
        path = request.url.path
        calls.append(path)
        assert request.headers["authorization"] == "Bearer " + BEARER
        body = cast(JsonObject, await request.json())
        if path == "/api/v1/workers":
            if mode == "redirect":
                return RedirectResponse("/redirected")
            assert body["runtime"] == "docker"
            assert body["process"] == host.process.model_dump(mode="json")
            return JSONResponse(
                {
                    "worker_id": body["name"],
                    "incarnation_id": body["incarnation_id"],
                    "registered_at": clock.now().isoformat(),
                }
            )
        if path.endswith("/claims"):
            assert body["runtime"] == "docker"
            return JSONResponse(
                {"claim": None if mode == "idle" else claim.model_dump(mode="json")}
            )
        if path.endswith("/heartbeat"):
            heartbeat = WorkerHeartbeat.model_validate(body)
            heartbeats.append(heartbeat)
            closing = heartbeat.evidence is not None
            history = claim.grant_history.model_dump(mode="json")
            if mode == "history" or (mode == "unverified" and closing):
                history["digest"] = "0" * 64
            return JSONResponse(
                {
                    "desired_state": "run",
                    "lease_until": (clock.now() + timedelta(seconds=120)).isoformat(),
                    "mode": "execute",
                    "permitted_actions": [
                        "report_result" if closing else "seal_request"
                    ],
                    "grant_history": None if closing else history,
                    "grant_history_verified": history if closing else None,
                }
            )
        if path.endswith("/seal"):
            return JSONResponse(
                {
                    "accepted": "seal",
                    "attempt_id": claim.attempt_id,
                    "request_digest": body["request_digest"],
                }
            )
        assert path.endswith("/complete")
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
        config, host, claim = _profile(tmp_path, engine.socket_path)
        state.on_inspect = inspect_candidate
        path = tmp_path / "worker.json"
        path.write_text(config.model_dump_json())
        settings = read_http_worker_settings(
            {**_environment(), "HTTPS_PROXY": "http://127.0.0.1:1"},
            url=f"https://127.0.0.1:{port}",
            ca_bundle=None if mode == "untrusted" else str(authority.bundle),
        )
        executor = open_docker_worker(path, settings, diagnostics, clock, host=host)

        async with running_tls_server(app, authority.context, port, diagnostics):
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
            elif mode in ("lingering", "history", "unverified"):
                with pytest.raises(WorkerExecutionRefused):
                    await operation
            else:
                assert await operation == 0

    assert {sig: signal.getsignal(sig) for sig in before} == before
    assert [request.method for request in state.requests[:2]] == ["GET", "GET"]
    if mode in ("idle", "redirect", "untrusted", "history"):
        assert len(state.requests) == 2
    assert BEARER not in str(state.requests)
    assert BEARER not in str(api_capture.finish())
    if mode == "untrusted":
        assert calls == []
    elif mode == "redirect":
        assert calls == ["/api/v1/workers"]
    else:
        assert calls[:2] == ["/api/v1/workers", "/api/v1/workers/team-worker/claims"]
        if mode == "idle":
            assert len(calls) == 2
        elif mode == "history":
            assert len(calls) == 3
            assert calls[-1].endswith("/heartbeat")
            assert not reported
        elif mode == "unverified":
            assert len(heartbeats) == 2
            assert heartbeats[-1].evidence is not None
            assert not reported
        elif mode == "lingering":
            assert state.containers
            assert state.volumes
            assert len(heartbeats) == 1
            assert heartbeats[0].evidence is None
            assert not reported
        else:
            assert not state.containers
            assert not state.volumes
            assert len(heartbeats) == 2
            closure = heartbeats[1].evidence
            assert closure is not None
            assert closure.runtime is not None
            assert closure.runtime.scope == EvidenceScope.CONTAINER_CGROUP_V2
            assert closure.runtime.container is not None
            assert len(reported) == 1
            assert reported[0]["error_class"] == "harness_error"
            assert "result" not in reported[0]
            assert closure.runtime.container.labels.request_digest == (
                "sha256:" + str(reported[0]["request_digest"])
            )
