import asyncio
import ctypes
import faulthandler
import os
import re
import resource
import secrets
import socket
import sys
import uuid
from collections.abc import Callable, Sequence
from contextlib import AsyncExitStack, ExitStack
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from pydantic import ValidationError

from kora.observability import (
    CATALOG,
    ComponentLogger,
    EventSpec,
    FieldKind,
    Level,
    LoggingSettings,
    ProcessDiagnostics,
    configure_process,
)
from kora.plugins.runtime.local.agent import (
    AgentSession,
    AgentSources,
)
from kora.plugins.runtime.local.channel import workload_digest
from kora.plugins.runtime.local.command import CommandSession
from kora.plugins.runtime.local.conformance_control import (
    ConformanceControl,
    inherited_conformance_socket,
)
from kora.plugins.runtime.local.installation import (
    InstallationConfiguration,
    read_installation,
)
from kora.plugins.runtime.local.installation import RunnerRefused as RunnerRefused
from kora.plugins.runtime.local.pi_qualification import PiQualification
from kora.plugins.runtime.local.pi_read_session import (
    pi_read_session,
    pi_text_session,
    report_pi_read_complete,
)
from kora.plugins.runtime.local.pi_read_stage import (
    PI_READ_ATTEMPT,
    PI_READ_STAGE,
    PI_READ_STAGE_ENV,
    PI_SUITE_ATTEMPTS,
    PI_TEXT_ATTEMPTS,
    PiReadBootstrap,
    pi_read_workload,
)
from kora.plugins.runtime.local.pi_suite_exchange import (
    DIGEST,
    Frame,
    PiSuiteExchange,
    PiSuiteWire,
    accept_pi_fixture,
)
from kora.plugins.runtime.local.production import production_sources
from kora.plugins.runtime.local.reaper import AdoptedReaper
from kora.plugins.runtime.local.serving import (
    COMPONENT,
    BoundSocket,
    ControlServer,
    bound_socket,
    socket_entry,
    unlink_bound,
)
from kora.plugins.runtime.local.spawn import completion_frame
from kora.plugins.runtime.local.workload_session import WorkloadSession
from kora.protocols.errors import KoraProtocolError
from kora.protocols.identity import ProcessIdentity
from kora.protocols.secret_value import SecretScope
from kora.protocols.time import Clock, SystemClock
from kora.runner.channels import ChannelError, cancel_task
from kora.runner.filesystem import (
    DirectoryAnchor,
    DirectoryIdentity,
    FilesystemError,
    open_local_directory,
    open_private_directory,
    open_private_file,
)
from kora.runner.gate import READINESS_DESCRIPTOR
from kora.runner.identity import (
    IdentityState,
    NativeIdentityReader,
    complete_identity,
)
from kora.runner.peers import PeerRefused, kernel_source, same_process
from kora.runner.registry import (
    CONFORMANCE_REGISTRY_ENV,
    FIRST_GRANT_ARGUMENT,
    LOCK_DEADLINE_NS,
    LOCK_RETRY_NS,
    READY,
    SOCKET_NAME_LENGTH,
    AttemptKey,
    FirstGrantHead,
    LifecycleHead,
    LockOutcome,
    Registry,
    Running,
    Starting,
    model_bytes,
    original_submitter,
    read_domain,
    register_cell,
    registry_exists,
    socket_path,
)

PR_SET_DUMPABLE: Final[int] = 4
PR_SET_CHILD_SUBREAPER: Final[int] = 36
LISTEN_BACKLOG: Final[int] = 16
PI_BOOTSTRAP_TIMEOUT_NS: Final[int] = 30_000_000_000
EXIT_COMPLETED: Final[int] = 0
EXIT_REFUSED: Final[int] = 3
EXIT_FAILED: Final[int] = 1
TOKEN: Final[re.Pattern[str]] = re.compile(r"[\x21-\x7e]{1,256}")
NONCE: Final[re.Pattern[str]] = re.compile(r"[0-9a-f]{32}")
STARTED: Final[EventSpec] = CATALOG.register(
    EventSpec(
        "runtime.local.runner.started",
        COMPONENT,
        Level.INFO,
        "the attempt runner opened its state root",
        {},
    )
)
REGISTERED: Final[EventSpec] = CATALOG.register(
    EventSpec(
        "runtime.local.runner.registered",
        COMPONENT,
        Level.INFO,
        "the attempt runner registered and is listening",
        {},
    )
)
COMPLETED: Final[EventSpec] = CATALOG.register(
    EventSpec(
        "runtime.local.runner.completed",
        COMPONENT,
        Level.INFO,
        "the attempt runner exits after normal completion",
        {},
    )
)
REFUSED: Final[EventSpec] = CATALOG.register(
    EventSpec(
        "runtime.local.runner.refused",
        COMPONENT,
        Level.WARNING,
        "the attempt runner exited without registering",
        {"reason": FieldKind.STRING},
    )
)


@dataclass(frozen=True)
class RunnerArguments:
    state_root: Path
    attempt_id: str
    execution_domain_id: str
    nonce: str
    first_grant: bool = False
    request_digest: str | None = None
    registry_identity: DirectoryIdentity | None = None


def parsed_arguments(argv: Sequence[str]) -> RunnerArguments:
    first_grant = len(argv) == 5 and argv[0] == FIRST_GRANT_ARGUMENT
    if first_grant:
        argv = argv[1:]
    if len(argv) != 4:
        raise RunnerRefused("arguments")
    root, attempt, domain, nonce = argv
    if (
        not Path(root).is_absolute()
        or not TOKEN.fullmatch(attempt)
        or not TOKEN.fullmatch(domain)
        or not NONCE.fullmatch(nonce)
    ):
        raise RunnerRefused("arguments")
    return RunnerArguments(Path(root), attempt, domain, nonce, first_grant)


def harden() -> None:
    os.umask(0o077)
    os.chdir("/")
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    if sys.platform == "linux":
        library = ctypes.CDLL(None, use_errno=True)
        for option in (PR_SET_CHILD_SUBREAPER, PR_SET_DUMPABLE):
            value = 1 if option == PR_SET_CHILD_SUBREAPER else 0
            if library.prctl(option, value, 0, 0, 0) != 0:
                failure = ctypes.get_errno()
                raise OSError(failure, os.strerror(failure))


def own_identity(reader: NativeIdentityReader) -> ProcessIdentity:
    observation = reader.read(os.getpid())
    process = observation.process
    if (
        observation.state is not IdentityState.PRESENT
        or process is None
        or not complete_identity(process.identity)
    ):
        raise RunnerRefused("identity")
    return process.identity


def private_child(parent: DirectoryAnchor, name: str) -> DirectoryAnchor:
    try:
        os.mkdir(name, mode=0o700, dir_fd=parent.descriptor)
    except FileExistsError:
        pass
    return open_private_directory(parent, name)


def append_only(directory: DirectoryAnchor, name: str) -> int:
    return open_private_file(
        directory, name, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_CLOEXEC
    )


def bound_listener(directory: DirectoryAnchor, name: str) -> socket.socket:
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        os.fchdir(directory.descriptor)
        try:
            try:
                os.unlink(name)
            except FileNotFoundError:
                pass
            listener.bind(name)
        finally:
            os.chdir("/")
        listener.listen(LISTEN_BACKLOG)
        return listener
    except BaseException:
        listener.close()
        raise


async def register(
    registry: Registry,
    key: AttemptKey,
    nonce: str,
    identity: ProcessIdentity,
    path: str,
    clock: Clock,
    expected: bytes | None = None,
) -> None:
    def check(head: LifecycleHead | None) -> None:
        if expected is not None and (head is None or model_bytes(head) != expected):
            raise RunnerRefused("fenced")

    deadline = clock.monotonic_ns() + LOCK_DEADLINE_NS
    while True:
        applied = registry.try_transition(
            key, lambda entry: register_cell(entry, nonce, identity, path), check
        )
        if not isinstance(applied, LockOutcome):
            if applied.transition.refusal is not None:
                raise RunnerRefused("fenced")
            return
        if clock.monotonic_ns() >= deadline:
            raise RunnerRefused("lock")
        await clock.sleep_until(clock.monotonic_ns() + LOCK_RETRY_NS)


def signal_pipe(frame: bytes, *, close: bool = False) -> None:
    try:
        os.write(READINESS_DESCRIPTOR, frame)
    except BrokenPipeError:
        pass
    finally:
        if close:
            os.close(READINESS_DESCRIPTOR)


@dataclass
class PreparedRegistration:
    registry: Registry
    key: AttemptKey
    entry: Starting
    name: str
    bound: BoundSocket | None
    resources: ExitStack
    expected: bytes | None = None

    @property
    def path(self) -> str:
        return socket_path(self.entry.socket_directory, self.name)

    async def register(self, identity: ProcessIdentity, clock: Clock) -> None:
        bound = self.bound
        if bound is None:
            raise RunnerRefused("ownership")
        try:
            await register(
                self.registry,
                self.key,
                self.entry.nonce,
                identity,
                self.path,
                clock,
                self.expected,
            )
        except BaseException:
            bound.listener.close()
            os.unlink(self.name, dir_fd=bound.directory.descriptor)
            raise

    def server(
        self,
        clock: Clock,
        reader: NativeIdentityReader,
        identity: ProcessIdentity,
        log: ComponentLogger,
        session: WorkloadSession | None = None,
        agent: AgentSession | None = None,
        conformance: bool = False,
    ) -> ControlServer:
        bound = self.bound
        if bound is None:
            raise RunnerRefused("ownership")
        if agent is not None:
            agent.bind_launch_socket(Path(self.entry.socket_directory) / self.name)
        server = ControlServer(
            bound,
            Path(self.entry.socket_directory),
            self.name,
            clock,
            kernel_source(reader),
            log,
            self.registry,
            self.key,
            identity,
            reader,
            session=session,
            agent=agent,
            launches=None if agent is None else agent.launches,
            conformance=conformance,
        )
        self.bound = None
        return server

    def close(self) -> None:
        bound, self.bound = self.bound, None
        try:
            if bound is not None:
                bound.close()
        finally:
            self.resources.close()


def registration_head(
    registry: Registry, key: AttemptKey, arguments: RunnerArguments
) -> tuple[Starting, bytes | None]:
    head = registry.read(key)
    if head is None or not isinstance(head.entry, Starting):
        raise RunnerRefused("fenced")
    entry = head.entry
    if entry.nonce != arguments.nonce or entry.fence:
        raise RunnerRefused("fenced")
    if not arguments.first_grant:
        if arguments.request_digest not in (None, entry.request_digest):
            raise RunnerRefused("fenced")
        return entry, None if arguments.request_digest is None else model_bytes(head)
    if (
        not isinstance(head, FirstGrantHead)
        or head.first_grant.closure is not None
        or entry.runner_prefix[-2:] != (FIRST_GRANT_ARGUMENT, str(arguments.state_root))
    ):
        raise RunnerRefused("fenced")
    original = registry.linked_grant(key, head).grant
    if original.process is None or not original_submitter(original, entry.submitter):
        raise RunnerRefused("fenced")
    try:
        same_process(NativeIdentityReader(), original.process)
    except PeerRefused:
        raise RunnerRefused("fenced") from None
    return entry, model_bytes(head)


def prepare_registration(arguments: RunnerArguments) -> PreparedRegistration:
    with ExitStack() as resources:
        root = open_local_directory(arguments.state_root)
        resources.callback(root.close)
        domain = read_domain(root)
        if (
            domain is None
            or domain.execution_domain_id != arguments.execution_domain_id
        ):
            raise RunnerRefused("domain")
        directory = (
            open_private_directory(root, "registry")
            if arguments.registry_identity is None
            else root.open_child(arguments.registry_identity)
        )
        registry = Registry(
            directory,
            arguments.execution_domain_id,
            lambda: secrets.token_hex(16),
            first_grant=arguments.first_grant,
        )
        resources.callback(registry.directory.close)
        key = registry.key(arguments.attempt_id)
        entry, expected = registration_head(registry, key, arguments)
        name = key.name[:SOCKET_NAME_LENGTH]
        with ExitStack() as binding:
            directory = open_local_directory(Path(entry.socket_directory))
            binding.callback(directory.close)
            listener = bound_listener(directory, name)
            binding.callback(listener.close)
            try:
                bound = bound_socket(listener, directory, name)
            except BaseException:
                listener.close()
                os.unlink(name, dir_fd=directory.descriptor)
                raise
            prepared = PreparedRegistration(
                registry, key, entry, name, bound, resources.pop_all(), expected
            )
            binding.pop_all()
            return prepared


async def supervise(
    arguments: RunnerArguments,
    log: ComponentLogger,
    diagnostics: ProcessDiagnostics,
    sources: AgentSources,
    conformance_socket: socket.socket | None = None,
) -> None:
    clock = SystemClock()
    reader = NativeIdentityReader()
    identity = own_identity(reader)
    attempt = attempt_directory(arguments)
    server: ControlServer | None = None
    agent: AgentSession | None = None
    reaper = AdoptedReaper()
    control = (
        None
        if conformance_socket is None
        else ConformanceControl(conformance_socket, clock)
    )
    try:
        prepared = prepare_registration(arguments)
        try:
            await prepared.register(identity, clock)
            log.emit(REGISTERED)
            signal_pipe(READY, close=not arguments.first_grant)
            key = AttemptKey(arguments.execution_domain_id, arguments.attempt_id)
            candidate = str(arguments.state_root / "attempts" / key.name / "candidate")
            command = CommandSession(
                attempt,
                candidate,
                SecretScope(diagnostics),
                clock,
                diagnostics.logger(COMPONENT),
                reaper,
                conformance=control,
            )
            agent = (
                None
                if control is not None
                else AgentSession(
                    attempt,
                    candidate,
                    diagnostics,
                    clock,
                    reaper,
                    replace(sources, pi=None) if arguments.first_grant else sources,
                    reader,
                    registration=None if sources.scripts is None else (key, identity),
                )
            )
            if agent is not None and sources.qualification_owner is not None:
                agent.qualification = PiQualification(
                    sources.qualification_owner,
                    prepared.entry,
                    prepared.registry.directory.identity,
                    identity,
                )
            server = prepared.server(
                clock, reader, identity, log, command, agent, control is not None
            )
            try:
                server.start()
                if control is None:
                    await server.completed()
                else:
                    await conformance_completion(server, command, control)
            finally:
                try:
                    await server.close()
                finally:
                    if server.resources_settled:
                        await reaper.stop()
        finally:
            if server is None or server.resources_settled:
                if control is not None and prepared.bound is not None:
                    unlink_bound(prepared.bound, prepared.name)
                prepared.close()
    finally:
        if agent is not None:
            agent.retain_scope_for_process_exit()
        try:
            if control is not None:
                await control.close()
        finally:
            if server is None or server.resources_settled:
                attempt.close()
    if server is not None and server.resources_settled:
        head = server.completion_head
        if head is not None:
            signal_pipe(completion_frame(arguments.nonce, head), close=True)


def _require_pi_bootstrap(
    arguments: RunnerArguments, stage: PiReadBootstrap, start: Starting
) -> None:
    binding = stage.binding
    is_suite = arguments.attempt_id in PI_SUITE_ATTEMPTS
    if (
        arguments.attempt_id
        not in (PI_READ_ATTEMPT, *PI_TEXT_ATTEMPTS, *PI_SUITE_ATTEMPTS)
        or binding.attempt_id != arguments.attempt_id
        or binding.execution_domain_id != arguments.execution_domain_id
        or binding.launch_nonce != arguments.nonce
        or binding.request_digest != arguments.request_digest
        or binding.state_root_resource_id != arguments.state_root.name
        or stage.invocation != arguments.state_root.parent.name
        or stage.fixture != (start.submitter.process if is_suite else None)
        or start.gate_closed
        or start.deadline is not None
    ):
        raise RunnerRefused("fenced")


async def supervise_pi_read(
    arguments: RunnerArguments,
    identity: ProcessIdentity,
    diagnostics: ProcessDiagnostics,
    log: ComponentLogger,
    endpoint: socket.socket,
    clock: Clock,
) -> None:
    control = ConformanceControl(endpoint, clock, staged=True)
    reaper = AdoptedReaper()
    try:
        prepared = prepare_registration(arguments)
        endpoints = AsyncExitStack()
        endpoints.callback(prepared.close)
        exchange: PiSuiteExchange | None = None
        try:
            await prepared.register(identity, clock)
            log.emit(REGISTERED)
            signal_pipe(READY, close=True)
            stage = await control.bootstrap(
                clock.monotonic_ns() + PI_BOOTSTRAP_TIMEOUT_NS
            )
            start = prepared.entry
            running = prepared.registry.read(prepared.key)
            _require_pi_bootstrap(arguments, stage, start)
            if (
                running is None
                or not isinstance(running.entry, Running)
                or running.entry.runner != identity
                or running.entry.submitter != start.submitter
                or running.entry.request_digest != start.request_digest
                or running.entry.workload_digest != start.workload_digest
                or running.entry.socket_path != prepared.path
                or running.entry.gate_closed
                or prepared.bound is None
            ):
                raise RunnerRefused("fenced")
            input_digest: str | None = None
            if stage.fixture is not None:
                peer = await accept_pi_fixture(
                    prepared.bound.listener,
                    stage.fixture,
                    clock,
                    stage.cutoff_ns,
                    control.stopped,
                )
                endpoints.callback(peer.close)
                wire = PiSuiteWire(
                    peer,
                    clock,
                    stage.cutoff_ns,
                    lambda: (
                        not control.stopped.is_set()
                        and prepared.registry.read(prepared.key) == running
                    ),
                )
                await endpoints.enter_async_context(wire.stop_with(control.stopped))
                _, receipt = await wire.read(Frame.DIGEST)
                input_digest = DIGEST.validate_python(receipt.decode("ascii"))
                exchange = PiSuiteExchange(wire, input_digest)
            workload = pi_read_workload(
                arguments.state_root,
                arguments.execution_domain_id,
                start.submitter.process,
                arguments.attempt_id,
                input_digest,
            )
            if (
                stage.binding.request_digest != workload.execution_request_digest
                or start.workload_digest != workload_digest(workload)
                or start.submitter.dispatcher_id != workload.dispatcher_id
            ):
                raise RunnerRefused("fenced")
            reaper.start()
            try:
                if "read" in stage.roles:
                    complete = await pi_read_session(
                        arguments.state_root,
                        stage,
                        workload,
                        diagnostics,
                        control,
                        reaper,
                        clock,
                        exchange,
                    )
                else:
                    complete = await pi_text_session(
                        arguments.state_root,
                        stage,
                        diagnostics,
                        control,
                        reaper,
                        clock,
                        exchange,
                    )
            finally:
                await reaper.stop()
            if control.stopped.is_set() and not control.clean_stop:
                raise RunnerRefused("ownership")
            prepared.bound.listener.close()
            unlink_bound(prepared.bound, prepared.name)
            if socket_entry(prepared.bound.directory, prepared.name) is not None:
                raise RunnerRefused("ownership")
        finally:
            await endpoints.aclose()
        await control.channel.write_frame(
            b"closed", clock.monotonic_ns() + 1_000_000_000
        )
        endpoint.shutdown(socket.SHUT_WR)
        if exchange is not None and not (complete or control.stopped.is_set()):
            raise RunnerRefused("fenced")
        if complete and exchange is None:
            await report_pi_read_complete(
                stage, clock, wait_for_exit=arguments.attempt_id in PI_TEXT_ATTEMPTS
            )
    except (ChannelError, ValidationError, TimeoutError, ValueError):
        raise RunnerRefused("fenced") from None
    finally:
        await control.close()


async def conformance_completion(
    server: ControlServer, command: CommandSession, control: ConformanceControl
) -> None:
    completed = asyncio.create_task(server.completed())
    closed = asyncio.create_task(control.stopped.wait())
    try:
        await asyncio.wait((completed, closed), return_when=asyncio.FIRST_COMPLETED)
        if completed.done():
            completed.result()
        try:
            if server.close_control_socket():
                await control.channel.write_frame(
                    b"closed", control.clock.monotonic_ns() + 1_000_000_000
                )
        finally:
            if not completed.done():
                await command.stop_conformance_command()
    finally:
        await cancel_task(completed)
        await cancel_task(closed)


def attempt_directory(arguments: RunnerArguments) -> DirectoryAnchor:
    root = open_local_directory(arguments.state_root)
    try:
        attempts = private_child(root, "attempts")
        try:
            key = AttemptKey(arguments.execution_domain_id, arguments.attempt_id)
            return private_child(attempts, key.name)
        finally:
            attempts.close()
    finally:
        root.close()


def run(
    argv: Sequence[str],
    compose: Callable[[ProcessDiagnostics, InstallationConfiguration], AgentSources],
) -> int:
    harden()
    try:
        arguments = parsed_arguments(argv)
        conformance = inherited_conformance_socket()
        stage_marker = os.environ.pop(PI_READ_STAGE_ENV, None)
        if stage_marker != (
            PI_READ_STAGE if conformance is not None and conformance[2] else None
        ):
            raise RunnerRefused("fenced")
        if conformance is not None:
            registry = DirectoryIdentity.model_validate_json(
                os.environ.pop(CONFORMANCE_REGISTRY_ENV, "")
            )
            if registry.name != "registry":
                raise RunnerRefused("fenced")
            arguments = replace(
                arguments, request_digest=conformance[1], registry_identity=registry
            )
            os.set_inheritable(READINESS_DESCRIPTOR, False)
        if arguments.first_grant:
            os.set_inheritable(READINESS_DESCRIPTOR, False)
            os.set_blocking(READINESS_DESCRIPTOR, False)
        with ExitStack() as resources:
            root = open_local_directory(arguments.state_root)
            resources.callback(root.close)
            if arguments.first_grant or registry_exists(root):
                registry = Registry(
                    open_private_directory(root, "registry"),
                    arguments.execution_domain_id,
                    lambda: secrets.token_hex(16),
                    first_grant=arguments.first_grant,
                )
                resources.callback(registry.directory.close)
                key = registry.key(arguments.attempt_id)
                if arguments.first_grant:
                    domain = read_domain(root)
                    if (
                        domain is None
                        or domain.execution_domain_id != key.execution_domain_id
                    ):
                        raise RunnerRefused("domain")
                    registration_head(registry, key, arguments)
                else:
                    registry.read(key)
        attempt = attempt_directory(arguments)
        try:
            faulthandler.enable(append_only(attempt, "runner.crash"))
            log_descriptor = append_only(attempt, "runner.log")
        finally:
            attempt.close()
    except (RunnerRefused, OSError, FilesystemError, KoraProtocolError, ValueError):
        return EXIT_FAILED
    diagnostics = configure_process(
        COMPONENT,
        LoggingSettings(),
        uuid.uuid4().hex,
        lambda: datetime.now(UTC),
        descriptor=log_descriptor,
    )
    log = diagnostics.logger(COMPONENT).bind(attempt_id=arguments.attempt_id)
    log.emit(STARTED)
    try:
        if conformance is not None and conformance[2]:
            asyncio.run(
                supervise_pi_read(
                    arguments,
                    own_identity(NativeIdentityReader()),
                    diagnostics,
                    log,
                    conformance[0],
                    SystemClock(),
                )
            )
        else:
            root = open_local_directory(arguments.state_root)
            try:
                installation = read_installation(
                    root, diagnostics, arguments.state_root
                )
            finally:
                root.close()
            asyncio.run(
                supervise(
                    arguments,
                    log,
                    diagnostics,
                    compose(diagnostics, installation),
                    None if conformance is None else conformance[0],
                )
            )
        log.emit(COMPLETED)
    except RunnerRefused as refusal:
        log.emit(REFUSED, reason=str(refusal.args[0]))
        return EXIT_REFUSED
    except (KoraProtocolError, OSError, FilesystemError) as failure:
        reason = failure.code if isinstance(failure, KoraProtocolError) else "io"
        log.emit(REFUSED, reason=reason)
        return EXIT_FAILED
    finally:
        diagnostics.shutdown()
    return EXIT_COMPLETED


def main() -> None:
    sys.exit(run(sys.argv[1:], production_sources))


if __name__ == "__main__":
    main()
