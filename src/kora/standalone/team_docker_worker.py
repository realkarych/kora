import asyncio
import base64
import fcntl
import os
import stat
import threading
from collections.abc import Awaitable, Callable, Generator
from contextlib import AsyncExitStack, contextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Final, Literal, cast

from kora.client.team_http_worker import WORKER_AUTH_VARIABLE
from kora.ir.graph_json import ObjectReader
from kora.ir.json import JsonObjectField
from kora.models.first_agent import FirstAgentInstallation, prepare_docker_team_request
from kora.models.worker_claims import WorkerClaim
from kora.observability import ProcessDiagnostics
from kora.plugins.harness.codex.launch_configuration import CODEX_VERSION
from kora.plugins.harness.pi.staged import PI_SUITE_VERSION
from kora.plugins.runtime.docker import (
    DEFAULT_CGROUP_ROOT,
    DEFAULT_MAX_RESPONSE_BYTES,
    DEFAULT_TIMEOUT_SECONDS,
    BindingKey,
    BindingState,
    DockerRuntime,
    DockerRuntimeConfiguration,
    EngineClient,
    EngineError,
    RegistryError,
    cgroup_paths,
    validate_container_id,
    validate_image_ref,
)
from kora.plugins.runtime.docker.attach import AttachError, attach
from kora.plugins.runtime.docker.runtime import COMPONENT
from kora.plugins.runtime.docker.session import DockerSessionError
from kora.protocols.activity import NoActivity
from kora.protocols.boundary import BoundaryModel
from kora.protocols.common import ProtocolContext
from kora.protocols.deadlines import (
    NANOSECONDS_PER_SECOND,
    LocalThresholds,
    duration_ns,
    interruption_due,
    remaining_ns,
    thresholds,
    tighten,
)
from kora.protocols.errors import KoraProtocolError
from kora.protocols.evidence import (
    ClosureEvidence,
    DispatcherClosure,
    DispatcherQuiescence,
    NormalCompletionQuiescence,
)
from kora.protocols.history import record_bytes
from kora.protocols.identity import Handle, ProcessIdentity
from kora.protocols.lifetime import new_operation_id
from kora.protocols.loading import load_provider
from kora.protocols.metadata import ProtocolName
from kora.protocols.runtime import Workload
from kora.protocols.time import Clock
from kora.protocols.vcs import MAX_ARGUMENT_BYTES, CheckoutPlan, WorkspaceTarget
from kora.runner.filesystem import (
    FilesystemError,
    open_created_directory,
    open_local_directory,
    open_private_file,
    read_private_file,
)
from kora.runner.identity import NativeIdentityReader, complete_identity
from kora.runner.native_io import observed
from kora.runner.registry import (
    AttemptKey,
    FirstClosureRecord,
    FirstGrantRecord,
    synchronize,
    write_atomically,
)
from kora.standalone.team_docker_session import AttachedTurn, team_outcome
from kora.standalone.team_http_worker_loop import (
    FORBIDDEN_WORKER_ENV,
    HttpWorkerConfigError,
    HttpWorkerSettings,
    WorkerExecutionOutcome,
    WorkerExecutionRefused,
)

_CONFIG_LIMIT: Final = 65536
_UNAVAILABLE: Final = "worker_runtime_unavailable"


class DockerWorkerConfiguration(BoundaryModel):
    runtime: DockerRuntimeConfiguration
    installation: FirstAgentInstallation
    harness: Literal["codex", "pi"] = "codex"


def _harness_version(harness: str) -> str:
    if harness == "codex":
        return CODEX_VERSION
    if harness == "pi":
        return PI_SUITE_VERSION
    raise ValueError(_UNAVAILABLE)


def _read_config(path: Path) -> DockerWorkerConfiguration:
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= _CONFIG_LIMIT:
            raise HttpWorkerConfigError(_UNAVAILABLE)
        data = os.read(descriptor, info.st_size + 1)
    finally:
        os.close(descriptor)
    if len(data) != info.st_size:
        raise HttpWorkerConfigError(_UNAVAILABLE)
    raw = ObjectReader(data.decode("utf-8"), allow_whitespace=True).object()
    return DockerWorkerConfiguration.model_validate(raw)


@dataclass(frozen=True, slots=True)
class DockerHost:
    process: ProcessIdentity
    cgroup_root: Path
    mountinfo: Path

    @classmethod
    def current(cls) -> "DockerHost":
        snapshot = NativeIdentityReader().read(os.getpid()).process
        if snapshot is None or snapshot.dead:
            raise HttpWorkerConfigError(_UNAVAILABLE)
        return cls(snapshot.identity, DEFAULT_CGROUP_ROOT, Path("/proc/self/mountinfo"))

    def verify_hierarchy(self) -> None:
        root = self.cgroup_root
        fields = (line.split() for line in self.mountinfo.read_text().splitlines())
        mounts = [row for row in fields if len(row) >= 10 and row[4] == str(root)]
        if (
            len(mounts) != 1
            or mounts[0][3] != "/"
            or mounts[0][-3] != "cgroup2"
            or not stat.S_ISDIR(root.lstat().st_mode)
            or not {"pids", "memory"}
            <= set((root / "cgroup.controllers").read_text().split())
        ):
            raise WorkerExecutionRefused()

    def verify_running(self, handle: Handle) -> None:
        container = validate_container_id(handle.data.get("container_id"))
        for path in cgroup_paths(container, self.cgroup_root):
            try:
                if (
                    stat.S_ISDIR(path.lstat().st_mode)
                    and "populated 1"
                    in (path / "cgroup.events").read_text().splitlines()
                ):
                    return
            except FileNotFoundError:
                continue
        raise WorkerExecutionRefused()


def _verify_engine(engine: EngineClient, config: DockerRuntimeConfiguration) -> None:
    info = engine.info()
    if (
        info.get("OSType") != "linux"
        or info.get("CgroupVersion") != "2"
        or info.get("CgroupDriver") not in ("systemd", "cgroupfs")
    ):
        raise WorkerExecutionRefused()
    image = engine.inspect_image(config.image)
    if image is None or image.get("Id") != validate_image_ref(config.image)[1]:
        raise WorkerExecutionRefused()
    image_config = image.get("Config")
    if not isinstance(image_config, dict):
        raise WorkerExecutionRefused()
    env = cast(dict[str, object], image_config).get("Env")
    if env is not None:
        forbidden = FORBIDDEN_WORKER_ENV | {WORKER_AUTH_VARIABLE}
        if not isinstance(env, list) or any(
            not isinstance(entry, str)
            or entry.partition("=")[0] in forbidden
            or entry.startswith("KORA_REQUEST_")
            for entry in cast(list[object], env)
        ):
            raise WorkerExecutionRefused()


def open_docker_worker(
    path: Path,
    settings: HttpWorkerSettings,
    diagnostics: ProcessDiagnostics,
    clock: Clock,
    *,
    host: DockerHost | None = None,
    attach_stdio: bool = False,
) -> "DockerWorkerExecutor":
    try:
        config = _read_config(path)
        runtime = config.runtime
        installation = config.installation
        socket = Path(runtime.socket_path)
        state = Path(runtime.state_root)
        if settings.runtime != "docker" or settings.worker_id != runtime.worker_id:
            raise HttpWorkerConfigError(_UNAVAILABLE)
        if settings.incarnation_id != runtime.incarnation_id:
            raise HttpWorkerConfigError(_UNAVAILABLE, mismatch="runtime.incarnation_id")
        if (
            settings.execution_domain_id != runtime.execution_domain_id
            or installation.execution_domain_id != runtime.execution_domain_id
            or installation.harness.implementation_version
            != _harness_version(config.harness)
            or runtime.lease_epoch != 1
            or not socket.is_absolute()
            or not stat.S_ISSOCK(socket.lstat().st_mode)
            or not state.is_absolute()
            or not os.path.isabs(runtime.entrypoint[0])
            or runtime.timeout_seconds > DEFAULT_TIMEOUT_SECONDS
            or runtime.max_response_bytes > DEFAULT_MAX_RESPONSE_BYTES
        ):
            raise HttpWorkerConfigError(_UNAVAILABLE)
        metadata = load_provider(ProtocolName.RUNTIME, "docker", diagnostics)
        local = DockerHost.current() if host is None else host
        if (
            metadata.implementation is not DockerRuntime
            or metadata.version != installation.runtime.implementation_version
            or not complete_identity(local.process)
            or not local.process.leads_group
            or Path(runtime.cgroup_root) != local.cgroup_root
        ):
            raise HttpWorkerConfigError(_UNAVAILABLE)
        local.verify_hierarchy()
        engine = EngineClient.from_path(
            socket,
            timeout_seconds=runtime.timeout_seconds,
            max_response_bytes=runtime.max_response_bytes,
        )
        _verify_engine(engine, runtime)
        open_created_directory(state).close()
        return DockerWorkerExecutor(
            DockerRuntime(runtime, engine=engine, attach_stdio=attach_stdio),
            installation,
            local,
            diagnostics,
            clock,
            harness=config.harness,
        )
    except HttpWorkerConfigError:
        raise
    except (
        ValueError,
        OSError,
        OverflowError,
        FilesystemError,
        EngineError,
        RegistryError,
        KoraProtocolError,
    ):
        raise HttpWorkerConfigError(_UNAVAILABLE) from None


def _workload(claim: WorkerClaim, payload: bytes, *, interactive: bool) -> Workload:
    encoded = "" if interactive else base64.b64encode(payload).decode("ascii")
    parts = range(0, len(encoded), MAX_ARGUMENT_BYTES)
    deadline = claim.deadline.value
    return Workload(
        attempt_id=claim.attempt_id,
        execution_domain_id=claim.execution_domain_id,
        dispatcher_id=claim.dispatcher_id,
        execution_request=JsonObjectField(ObjectReader(payload.decode()).object()),
        execution_request_digest="sha256:" + sha256(payload).hexdigest(),
        kind="agent",
        resolved_config=JsonObjectField(claim.resolved_config),
        workspace=WorkspaceTarget(root="/work", host_path=None),
        checkout=CheckoutPlan(steps=(), required_tools=(), credentials={}, files=()),
        publish=None,
        plan_executor="worker_host",
        env={
            f"KORA_REQUEST_{index:03}": encoded[start : start + MAX_ARGUMENT_BYTES]
            for index, start in enumerate(parts)
        },
        secret_refs={},
        harness_credentials={},
        artifact_inputs={},
        resources=(),
        limits=JsonObjectField(claim.limits),
        deadline=None if deadline is None else deadline.deadline(),
        session_spec=None,
        dispatcher_process=claim.process,
    )


@contextmanager
def _locked_first_grant(
    directory: Path, name: str, grant: bytes
) -> Generator[None, None, None]:
    anchor = open_created_directory(directory)
    try:
        created = write_atomically(
            anchor, name, grant, new_operation_id(), replace=False
        )
        descriptor = open_private_file(anchor, name, os.O_RDONLY)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if (
                os.fstat(descriptor).st_size != len(grant)
                or os.read(descriptor, len(grant)) != grant
            ):
                raise WorkerExecutionRefused()
            if not created:
                synchronize(anchor.descriptor)
            yield
        finally:
            os.close(descriptor)
    finally:
        anchor.close()


@dataclass(frozen=True, slots=True, repr=False)
class DockerWorkerExecutor:
    runtime: DockerRuntime
    installation: FirstAgentInstallation
    host: DockerHost
    diagnostics: ProcessDiagnostics
    clock: Clock
    harness: Literal["codex", "pi"] = "codex"

    @property
    def process(self) -> ProcessIdentity:
        return self.host.process

    def prepare_request(self, claim: WorkerClaim) -> bytes:
        grant = claim.current_grant
        config = self.runtime.config
        key = AttemptKey(config.execution_domain_id, claim.attempt_id)
        if (
            grant.worker_id != config.worker_id
            or grant.incarnation_id != config.incarnation_id
            or grant.lease_epoch != config.lease_epoch
            or grant.process is None
            or grant.process.model_dump() != self.process.model_dump()
            or not key.matches_history(claim.grant_history, grant)
        ):
            raise WorkerExecutionRefused()
        try:
            prepared = prepare_docker_team_request(
                claim,
                self.installation,
                version=_harness_version(self.harness),
                harness=self.harness,
            )
            if len(prepared.payload) > config.max_response_bytes // 2:
                raise WorkerExecutionRefused()
            return prepared.payload
        except ValueError:
            raise WorkerExecutionRefused() from None

    async def execute(
        self,
        claim: WorkerClaim,
        request_payload: bytes,
        *,
        deadline: float,
        stop: asyncio.Event,
    ) -> WorkerExecutionOutcome:
        if self.runtime.attach_stdio:
            raise WorkerExecutionRefused()
        return await self._execute(
            claim, request_payload, deadline=deadline, stop=stop, turn=None
        )

    async def execute_authorized(
        self,
        claim: WorkerClaim,
        request_payload: bytes,
        *,
        deadline: float,
        stop: asyncio.Event,
        authorize: Callable[[], Awaitable[None]],
    ) -> WorkerExecutionOutcome:
        if not self.runtime.attach_stdio:
            return await self.execute(
                claim, request_payload, deadline=deadline, stop=stop
            )
        try:
            request = prepare_docker_team_request(
                claim,
                self.installation,
                version=_harness_version(self.harness),
                harness=self.harness,
            )
        except ValueError:
            raise WorkerExecutionRefused() from None
        if request.payload != request_payload:
            raise WorkerExecutionRefused()
        turn = AttachedTurn(
            self.harness, request, asyncio.get_running_loop(), authorize
        )
        return await self._execute(
            claim, request_payload, deadline=deadline, stop=stop, turn=turn
        )

    async def _execute(
        self,
        claim: WorkerClaim,
        request_payload: bytes,
        *,
        deadline: float,
        stop: asyncio.Event,
        turn: AttachedTurn | None,
    ) -> WorkerExecutionOutcome:
        sample = self.clock.sample()
        remaining = deadline - asyncio.get_running_loop().time()
        if stop.is_set() or remaining <= 0:
            return WorkerExecutionOutcome(error_class="timeout")
        cutoff = sample.monotonic_ns + int(remaining * NANOSECONDS_PER_SECOND)
        value = claim.deadline.value
        original = None if value is None else value.deadline()
        grace = 0 if original is None else duration_ns(original.grace)
        schedule = tighten(
            None if original is None else thresholds(original, sample),
            LocalThresholds(cutoff, cutoff + grace),
        )
        interrupt = threading.Event()

        def supervise() -> WorkerExecutionOutcome:
            try:
                if request_payload != self.prepare_request(claim):
                    raise WorkerExecutionRefused()
                workload = _workload(
                    claim, request_payload, interactive=turn is not None
                )
                return asyncio.run(
                    self._run(claim, workload, interrupt, schedule, stop, turn)
                )
            except (
                KoraProtocolError,
                EngineError,
                FilesystemError,
                RegistryError,
                OSError,
                ValueError,
            ):
                raise WorkerExecutionRefused() from None

        task = asyncio.create_task(asyncio.to_thread(supervise))
        stopping = asyncio.create_task(stop.wait())
        try:
            await asyncio.wait({task, stopping}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            interrupt.set()
            stopping.cancel()
            cancelled = await observed(task)
            if await observed(stopping) or cancelled:
                raise asyncio.CancelledError
        return task.result()

    async def _run(
        self,
        claim: WorkerClaim,
        workload: Workload,
        interrupt: threading.Event,
        schedule: LocalThresholds,
        stop: asyncio.Event,
        turn: AttachedTurn | None,
    ) -> WorkerExecutionOutcome:
        ctx = ProtocolContext(
            namespace_id=claim.namespace_id,
            run_id=claim.run_id,
            attempt_id=claim.attempt_id,
            logger=self.diagnostics.logger(COMPONENT),
            secrets=None,
            secret_admission=None,
            request_digest=workload.execution_request_digest,
            deadline=workload.deadline,
            clock=self.clock,
            activity=NoActivity(),
        )

        def allowed() -> bool:
            return (
                not stop.is_set()
                and not interrupt.is_set()
                and not interruption_due(schedule, self.clock.monotonic_ns())
            )

        self.host.verify_hierarchy()
        runtime = self.runtime
        directory = runtime.registry.root / "dispatchers"
        key = AttemptKey(claim.execution_domain_id, claim.attempt_id)
        grant = record_bytes(
            FirstGrantRecord(
                format="local-first-grant/1",
                snapshot=claim.grant_history,
                grant=claim.current_grant,
            )
        )
        grant_name = f"{key.name}.first-grant.v1.json"
        if not allowed():
            return WorkerExecutionOutcome(error_class="timeout")
        with _locked_first_grant(directory, grant_name, grant):
            if runtime.registry.find_by_attempt(
                attempt_id=key.attempt_id,
                execution_domain_id=key.execution_domain_id,
            ):
                raise WorkerExecutionRefused()
            if not allowed():
                return WorkerExecutionOutcome(error_class="timeout")
            handle = await runtime.submit(workload, ctx)
        observed_running = False
        unstarted = True
        evidence = None
        session = None
        exit_code = None
        started = self.clock.monotonic_ns()
        deadline = (
            asyncio.get_running_loop().time()
            + remaining_ns(schedule.interrupt_at_ns, started) / NANOSECONDS_PER_SECOND
        )
        try:
            async with AsyncExitStack() as stack:
                streams = None
                if turn is not None and allowed():
                    async with asyncio.timeout(runtime.config.timeout_seconds):
                        streams = await stack.enter_async_context(
                            attach(
                                runtime.config.socket_path,
                                validate_container_id(handle.data.get("container_id")),
                                deadline=deadline,
                            )
                        )
                if not allowed():
                    raise TimeoutError
                unstarted = False
                if not await runtime.start_if(handle, ctx, allowed=allowed):
                    unstarted = True
                    raise TimeoutError
                self.host.verify_running(handle)
                observed_running = True
                if turn is not None and streams is not None:
                    await turn.run(
                        runtime,
                        handle,
                        ctx,
                        streams,
                        deadline=deadline,
                        allowed=allowed,
                        verify_running=self.host.verify_running,
                    )
            while True:
                if not allowed():
                    return WorkerExecutionOutcome(error_class="timeout")
                status = await runtime.status(handle, ctx)
                if status.state == "exited":
                    exit_code = status.exit_code
                    break
                if status.state != "running":
                    raise WorkerExecutionRefused()
                remaining = remaining_ns(
                    schedule.interrupt_at_ns, self.clock.monotonic_ns()
                )
                interrupt.wait(min(remaining / NANOSECONDS_PER_SECOND, 0.2))
            self.host.verify_hierarchy()
            evidence = await runtime.quiescence(handle, ctx)
            if turn is not None:
                terminal = await runtime.status(handle, ctx)
                if terminal.state != "exited" or terminal.exit_code != exit_code:
                    raise WorkerExecutionRefused()
                observation = await runtime.session_observation(handle, ctx)
                if observation.kind != "result" or observation.cause is not None:
                    raise WorkerExecutionRefused()
                session = observation.result
        except TimeoutError:
            return WorkerExecutionOutcome(error_class="timeout")
        except WorkerExecutionRefused:
            if not allowed():
                return WorkerExecutionOutcome(error_class="timeout")
            raise
        except (DockerSessionError, AttachError):
            if not observed_running:
                raise WorkerExecutionRefused() from None
            if not allowed():
                return WorkerExecutionOutcome(error_class="timeout")
        finally:
            if unstarted:
                self.host.verify_hierarchy()
                runtime.discard_unstarted(handle, ctx)
            elif evidence is None:
                grace = 0 if ctx.deadline is None else duration_ns(ctx.deadline.grace)
                escalate_at = min(
                    schedule.escalate_at_ns, self.clock.monotonic_ns() + grace
                )
                await runtime.request_stop(handle, ctx, escalate_at_ns=escalate_at)
                if observed_running:
                    self.host.verify_hierarchy()
                    runtime.confirm_cancellation(handle, ctx)
                    evidence = await runtime.quiescence(handle, ctx)
            if observed_running:
                await runtime.release(handle, ctx)

        if evidence is None:
            raise WorkerExecutionRefused()
        if not allowed():
            return WorkerExecutionOutcome(error_class="timeout")
        closure = self._acknowledge(
            claim, workload, evidence, directory, grant_name, grant
        )
        if session is not None:
            return team_outcome(
                claim,
                session,
                closure,
                version=_harness_version(self.harness),
                duration_ms=(self.clock.monotonic_ns() - started) // 1_000_000,
                exit_code=exit_code,
            )
        return WorkerExecutionOutcome(
            error_class="artifact_invalid" if exit_code == 0 else "harness_error",
            closure=closure,
        )

    def _acknowledge(
        self,
        claim: WorkerClaim,
        workload: Workload,
        evidence: NormalCompletionQuiescence,
        directory: Path,
        grant_name: str,
        grant: bytes,
    ) -> ClosureEvidence:
        current = claim.current_grant
        binding = BindingKey(
            attempt_id=claim.attempt_id,
            execution_domain_id=current.execution_domain_id,
            worker_id=current.worker_id,
            incarnation_id=current.incarnation_id,
            lease_epoch=current.lease_epoch,
            dispatcher_id=current.dispatcher_id,
            request_digest=workload.execution_request_digest,
        )
        record = self.runtime.registry.get(binding)
        if (
            record is None
            or record.state != BindingState.CLEANED
            or record.role != "candidate"
            or record.termination is None
            or evidence.container is None
            or evidence.container.container_id != record.container_id
            or evidence.container.labels.nonce != record.nonce
            or evidence.container.labels.request_digest != binding.request_digest
            or evidence.container.image_digest != record.image_digest
        ):
            raise WorkerExecutionRefused()
        key = AttemptKey(current.execution_domain_id, claim.attempt_id)
        name = f"{key.name}.first-closure.v1.json"
        ack = DispatcherClosure(
            quiescence=DispatcherQuiescence(
                attempt_id=claim.attempt_id,
                execution_domain_id=current.execution_domain_id,
                dispatcher_id=current.dispatcher_id,
                worker_incarnation_id=current.incarnation_id,
                lease_generation=current.lease_epoch,
                closed_at=self.clock.now(),
                evidence_ref=f"registry:{name}",
            ),
            provenance="registry_acknowledgement",
            process=None,
        )
        saved = FirstClosureRecord(format="local-first-closure/1", closure=ack)
        anchor = open_local_directory(directory)
        try:
            if read_private_file(
                anchor, grant_name, len(grant)
            ) != grant or not write_atomically(
                anchor, name, record_bytes(saved), new_operation_id(), replace=False
            ):
                raise WorkerExecutionRefused()
        finally:
            anchor.close()
        return ClosureEvidence(runtime=evidence, dispatchers=(ack,), publication=None)
