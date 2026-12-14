import asyncio
import errno
import hashlib
import os
import secrets
import socket
import stat
import sys
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from functools import partial
from pathlib import Path
from typing import Final, Generic, TypeVar

from pydantic import ValidationError

from kora.ir.vcs_ref_json import JsonRefusal, decode_strict_json
from kora.observability import CATALOG, ComponentLogger, EventSpec, FieldKind, Level
from kora.plugins.runtime.local.accepted_socket import accept_socket
from kora.plugins.runtime.local.capture import OpenedLog, read_log_frame
from kora.plugins.runtime.local.channel import (
    ACCEPT_WORKLOAD,
    ENVELOPE_ERRORS,
    FRAME_PROGRESS_NS,
    MESSAGE_PROGRESS_NS,
    PRE_ATTACH_BYTES,
    SECTION_FRAME_BYTES,
    AttachRequest,
    DispatcherQuiescenceRequest,
    FrameType,
    LaunchSpecRequest,
    LogRequest,
    OutputRequest,
    StatusValue,
    TransferRequest,
    decode_section,
    delivery_envelope,
    delivery_error,
    error_envelope,
    observation_envelope,
    operation_unknown,
    output_envelope,
    output_trailer,
    parse_header,
    quiescence_envelope,
    read_dispatcher_quiescence,
    read_log_request,
    read_output,
    read_request,
    read_transfer,
    read_transfer_bytes,
    receive_section,
    session_finalization_envelope,
    session_result_envelope,
    status_envelope,
    transfer_cutoff,
    workload_digest,
    write_transfer_bytes,
)
from kora.plugins.runtime.local.command import CommandSession
from kora.plugins.runtime.local.launch import LocalLaunches
from kora.plugins.runtime.local.spawn import open_socket_directory
from kora.plugins.runtime.local.workload_session import (
    Completion,
    Incoming,
    OpenedOutput,
    WorkloadSession,
)
from kora.protocols.errors import KoraProtocolError
from kora.protocols.evidence import (
    DispatcherClosure,
    EvidenceScope,
    NormalCompletionQuiescence,
)
from kora.protocols.identity import ProcessIdentity
from kora.protocols.runtime import (
    CommandObservation,
    RuntimeStatus,
    TransferItem,
    Workload,
)
from kora.protocols.time import Clock
from kora.runner.channels import (
    BoundedChannel,
    ChannelError,
    ChannelFailure,
    cancel_task,
)
from kora.runner.filesystem import DirectoryAnchor, FilesystemError
from kora.runner.identity import IdentityReader, IdentityState
from kora.runner.journal import space_error
from kora.runner.native_io import (
    NativeIONotInvoked,
    NativeIOSubmissionUncertain,
    NativeIOUnresolved,
    observed,
)
from kora.runner.peers import PeerRefused, PeerSource, same_process, unchanged
from kora.runner.registry import (
    AttemptKey,
    Completed,
    CompletedResult,
    ControlFileRef,
    FirstClosureRecord,
    FirstGrantHead,
    FirstGrantLinks,
    JournalRecordRef,
    LifecycleHead,
    LockOutcome,
    Registry,
    RetainedReference,
    Running,
    Submitter,
    TransitionExecutor,
    completed_cell,
    model_bytes,
    original_submitter,
    refusal,
    takeover_cell,
)
from kora.runner.session_result import FinalizationReferences

Result = TypeVar("Result")

UNATTACHED: Final[int] = 8
CONNECTIONS: Final[int] = 16
FIRST_FRAME_NS: Final[int] = 5_000_000_000
REVERIFY_NS: Final[int] = 60_000_000_000
LISTEN_BACKLOG: Final[int] = 16
EXECUTOR_WORKERS: Final[int] = 2
EXECUTOR_JOBS: Final[int] = 18
LINGER_NS: Final[int] = 60_000_000_000
COMPONENT: Final[str] = CATALOG.register_component("runtime.local.runner")
QUIESCENCE: Final[EventSpec] = CATALOG.register(
    EventSpec(
        "runtime.local.quiescence",
        COMPONENT,
        Level.INFO,
        "the attempt runner handled normal completion",
        {"outcome": FieldKind.STRING, "waited_ms": FieldKind.INTEGER},
    )
)
COMPLETION_SCOPE: Final[EvidenceScope] = (
    EvidenceScope.SUBREAPER_LEADER_GROUP_ENV_SWEEP
    if sys.platform == "linux"
    else EvidenceScope.LEADER_GROUP_ENV_SWEEP
)
AUTH_REFUSED: Final[EventSpec] = CATALOG.register(
    EventSpec(
        "runtime.local.runner.auth_refused",
        COMPONENT,
        Level.WARNING,
        "the attempt runner refused control connections",
        {"reason": FieldKind.STRING, "count": FieldKind.INTEGER},
    )
)
SOCKET_RECHECKED: Final[EventSpec] = CATALOG.register(
    EventSpec(
        "runtime.local.runner.socket_rechecked",
        COMPONENT,
        Level.WARNING,
        "the attempt runner found its socket missing or replaced",
        {"outcome": FieldKind.STRING},
    )
)


class Refusal(StrEnum):
    BEFORE_ATTACH = "before_attach"
    MALFORMED = "malformed"
    HANDSHAKE_TIMEOUT = "handshake_timeout"
    NOT_SUBMITTER = "not_submitter"
    HEAD_CHANGED = "head_changed"


class AuthenticationRefused(Exception):
    def __init__(self, reason: Refusal) -> None:
        self.reason = reason
        super().__init__(reason)


class Rebind(StrEnum):
    REBOUND = "rebound"
    REFUSED = "refused"


FRAME_REFUSALS: Final[dict[ChannelFailure, Refusal]] = {
    ChannelFailure.DEADLINE: Refusal.HANDSHAKE_TIMEOUT,
    ChannelFailure.MALFORMED: Refusal.MALFORMED,
    ChannelFailure.CAPACITY: Refusal.MALFORMED,
}


@dataclass(frozen=True)
class BoundSocket:
    listener: socket.socket
    directory: DirectoryAnchor
    entry: tuple[int, int]

    def close(self) -> None:
        try:
            self.listener.close()
        finally:
            self.directory.close()


def socket_entry(directory: DirectoryAnchor, name: str) -> os.stat_result | None:
    try:
        return os.stat(name, dir_fd=directory.descriptor, follow_symlinks=False)
    except FileNotFoundError:
        return None


def unlink_bound(bound: BoundSocket, name: str) -> None:
    entry = socket_entry(bound.directory, name)
    if entry is None or (entry.st_dev, entry.st_ino) != bound.entry:
        return
    try:
        os.unlink(name, dir_fd=bound.directory.descriptor)
    except FileNotFoundError:
        return


def bound_socket(
    listener: socket.socket, directory: DirectoryAnchor, name: str
) -> BoundSocket:
    entry = socket_entry(directory, name)
    if entry is None or not stat.S_ISSOCK(entry.st_mode):
        raise FilesystemError("socket_entry_missing")
    listener.setblocking(False)
    return BoundSocket(listener, directory, (entry.st_dev, entry.st_ino))


def unchanged_entry(bound: BoundSocket, path: Path, name: str) -> bool:
    try:
        directory = open_socket_directory(path)
        try:
            current = os.fstat(directory.descriptor)
            previous = os.fstat(bound.directory.descriptor)
            if (current.st_dev, current.st_ino) != (previous.st_dev, previous.st_ino):
                return False
            entry = socket_entry(directory, name)
        finally:
            directory.close()
    except (OSError, FilesystemError):
        return False
    return entry is not None and (entry.st_dev, entry.st_ino) == bound.entry


def rebound(path: Path, name: str) -> BoundSocket:
    directory = open_socket_directory(path)
    try:
        existing = socket_entry(directory, name)
        if existing is not None:
            if not stat.S_ISSOCK(existing.st_mode) or existing.st_uid != os.getuid():
                raise FilesystemError("socket_entry_foreign")
            os.unlink(name, dir_fd=directory.descriptor)
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            listener.bind(str(path / name))
            listener.listen(LISTEN_BACKLOG)
            return bound_socket(listener, directory, name)
        except BaseException:
            listener.close()
            raise
    except BaseException:
        directory.close()
        raise


@dataclass(frozen=True)
class Answer(Generic[Result]):
    missing: str
    read: Callable[[WorkloadSession, Submitter], Result]
    envelope: Callable[[str, Result], bytes]


def command_read(session: WorkloadSession, submitter: Submitter) -> CommandObservation:
    return session.command_observation(submitter)


def session_read(session: WorkloadSession, submitter: Submitter) -> ControlFileRef:
    return session.session_observation(submitter)


def finalization_read(
    session: WorkloadSession, submitter: Submitter
) -> FinalizationReferences:
    return session.session_finalization(submitter)


finalization_answer: Final[Answer[FinalizationReferences]] = Answer(
    "session_unobserved", finalization_read, session_finalization_envelope
)


command_answer: Final[Answer[CommandObservation]] = Answer(
    "command_unobserved", command_read, observation_envelope
)
session_answer: Final[Answer[ControlFileRef]] = Answer(
    "session_unobserved", session_read, session_result_envelope
)


async def stopped(sessions: tuple[WorkloadSession, ...]) -> None:
    if not sessions:
        return
    try:
        await sessions[0].stop()
    finally:
        await stopped(sessions[1:])


def decoded_workload(section: bytearray) -> Workload:
    return decode_section(section, ACCEPT_WORKLOAD.sections[0], Workload)


def recorded_absent(reader: IdentityReader, recorded: ProcessIdentity) -> bool:
    if (
        recorded.host_id is None
        or recorded.boot_id is None
        or recorded.pid_namespace is None
    ):
        return False
    try:
        observation = reader.read(recorded.pid)
    except OSError:
        return False
    if observation.state is IdentityState.ABSENT:
        return True
    process = observation.process
    if observation.state is not IdentityState.PRESENT or process is None:
        return False
    identity = process.identity
    if (
        identity.host_id != recorded.host_id
        or identity.boot_id != recorded.boot_id
        or identity.pid_namespace != recorded.pid_namespace
    ):
        return False
    return process.dead or identity.start_time != recorded.start_time


class ControlServer:
    def __init__(
        self,
        bound: BoundSocket,
        path: Path,
        name: str,
        clock: Clock,
        source: PeerSource,
        log: ComponentLogger,
        registry: Registry,
        key: AttemptKey,
        identity: ProcessIdentity,
        identities: IdentityReader,
        *,
        binder: Callable[[Path, str], BoundSocket] = rebound,
        decoder: Callable[[bytearray], Workload] = decoded_workload,
        session: WorkloadSession | None = None,
        agent: WorkloadSession | None = None,
        launches: Callable[[], LocalLaunches | None] | None = None,
        conformance: bool = False,
    ) -> None:
        bound.listener.setblocking(False)
        self._bound = bound
        self._path = path
        self._name = name
        self._clock = clock
        self._source = source
        self._log = log
        self._binder = binder
        self._decoder = decoder
        self._session = session
        self._launches = launches
        self._agent = agent
        self._conformance = conformance
        self._sessions = tuple(item for item in (session, agent) if item is not None)
        self._deadline_closed = False
        self._registry = registry
        self._key = key
        self._identity = identity
        self._identities = identities
        self._observers = 0
        self._admitted = False
        self._workload: Workload | None = None
        self._workload_sha256: str | None = None
        self._executor = TransitionExecutor(EXECUTOR_WORKERS, EXECUTOR_JOBS)
        self._connections: set[asyncio.Task[None]] = set()
        self._unresolved_disposal: Callable[[], None] | None = None
        self._transfer_native_settled = False
        self._resources_settled = False
        self._refusals: Counter[str] = Counter()
        self._accepting: asyncio.Task[None] | None = None
        self._ticking: asyncio.Task[None] | None = None
        self._closing: asyncio.Task[None] | None = None
        self._completed = asyncio.Event()
        self._completing = asyncio.Lock()
        self._first_intent: RetainedReference | None = None
        self._first_head_digest: str | None = None
        self._first_confirmed = False
        self._record: NormalCompletionQuiescence | None = None
        self.completion_head: FirstGrantHead | None = None
        self._completed_at = 0

    @property
    def connections(self) -> int:
        return len(self._connections)

    def tracked_connections(self) -> tuple[asyncio.Task[None], ...]:
        return tuple(self._connections)

    @property
    def resources_settled(self) -> bool:
        return self._resources_settled

    def start(self) -> None:
        self._accepting = asyncio.create_task(self._accept(self._bound.listener))
        self._ticking = asyncio.create_task(self._tick())

    async def _accept(self, listener: socket.socket) -> None:
        while True:
            owned = await accept_socket(listener, self._source.stamp)
            try:
                if len(self._connections) >= CONNECTIONS:
                    owned.close()
                    continue
                deadline = self._clock.monotonic_ns() + FIRST_FRAME_NS
                task = owned.start(partial(self._serve, deadline=deadline))
                self._connections.add(task)
                task.add_done_callback(self._connections.discard)
            except BaseException:
                owned.close()
                raise

    def _refused(self, reason: str) -> None:
        self._refusals[reason] += 1

    def _flush(self) -> None:
        for reason, count in sorted(self._refusals.items()):
            self._log.emit(AUTH_REFUSED, reason=reason, count=count)
        self._refusals.clear()

    async def _expire(self, endpoint: socket.socket, deadline: int) -> None:
        await self._clock.sleep_until(deadline)
        try:
            endpoint.shutdown(socket.SHUT_RDWR)
        except OSError as error:
            if error.errno != errno.ENOTCONN:
                raise

    async def _serve(self, endpoint: socket.socket, stamp: int, deadline: int) -> None:
        source = self._source
        expiration = asyncio.create_task(self._expire(endpoint, deadline))
        observer = False
        try:
            peer = await self._executor.run(lambda: source.attest(endpoint, stamp))
            entry = await self._executor.run(lambda: self._registry.entry(self._key))
            candidate = (
                isinstance(entry, Running)
                and entry.runner == self._identity
                and entry.submitter.process == peer
            )
            if not candidate:
                if self._observers >= UNATTACHED:
                    return
                self._observers += 1
                observer = True
            channel = BoundedChannel(endpoint, self._clock)
            reservations = {FrameType.JSON.value: PRE_ATTACH_BYTES}
            _, payload = await channel.read_typed_frame(deadline, reservations)
            decoded = decode_strict_json(payload, PRE_ATTACH_BYTES, 1)
            if isinstance(decoded, JsonRefusal):
                self._refused(Refusal.MALFORMED)
                return
            try:
                launch_request = LaunchSpecRequest.model_validate(decoded)
            except ValidationError:
                launch_request = None
            if launch_request is not None:
                launches = None if self._launches is None else self._launches()
                if launches is None:
                    self._refused("capability_refused")
                    return
                await cancel_task(expiration)
                if observer:
                    self._observers -= 1
                    observer = False
                try:
                    await launches.serve(launch_request, peer, channel)
                except KoraProtocolError:
                    self._refused("capability_refused")
                return
            request = read_request(payload)
            if request is None:
                self._refused(Refusal.MALFORMED)
                return
            if isinstance(request, AttachRequest):
                submitter = Submitter(dispatcher_id=request.dispatcher_id, process=peer)
                head = await self._executor.run(self._running)
                observational = False
                if head.submitter != submitter:
                    recorded = head.submitter.process
                    gone = await self._executor.run(
                        lambda: recorded_absent(self._identities, recorded)
                    )
                    if not gone:
                        raise AuthenticationRefused(Refusal.NOT_SUBMITTER)
                    observational = True
                else:
                    await self._executor.run(lambda: unchanged(self._identities, peer))
                if observer:
                    self._observers -= 1
                    observer = False
                await channel.write_typed_frame(
                    FrameType.JSON,
                    delivery_envelope(request.request_id, "attached"),
                    deadline,
                )
                await cancel_task(expiration)
                await self._attached(channel, submitter, observational)
                return
            if request.op != "status":
                self._refused(Refusal.BEFORE_ATTACH)
                return
            await cancel_task(expiration)
            if not observer:
                if self._observers >= UNATTACHED:
                    return
                self._observers += 1
                observer = True
            answer = status_envelope(request.request_id, self._observed())
            await channel.write_typed_frame(
                FrameType.JSON, answer, self._clock.monotonic_ns() + FRAME_PROGRESS_NS
            )
        except PeerRefused as refused:
            self._refused(refused.reason)
        except AuthenticationRefused as refused:
            self._refused(refused.reason)
        except ChannelError as error:
            refusal = FRAME_REFUSALS.get(error.reason)
            if refusal is not None:
                self._refused(refusal)
        except KoraProtocolError:
            pass
        finally:
            try:
                await cancel_task(expiration)
            finally:
                if observer:
                    self._observers -= 1

    def _running(self) -> Running:
        entry = self._registry.entry(self._key)
        if not isinstance(entry, Running) or entry.runner != self._identity:
            raise AuthenticationRefused(Refusal.HEAD_CHANGED)
        return entry

    def _authorized(self, submitter: Submitter, cutoff: int | None = None) -> Running:
        entry = self._running()
        if entry.submitter != submitter:
            raise delivery_error("submitter_superseded")
        unchanged(self._identities, submitter.process)
        deadline = entry.deadline
        if entry.gate_closed:
            self._deadline_closed = True
            raise delivery_error("deadline_expired")
        if (
            self._deadline_closed
            or (cutoff is not None and self._clock.monotonic_ns() >= cutoff)
            or (
                deadline is not None
                and self._clock.now() >= deadline.at - deadline.clock_uncertainty
            )
        ):
            self._deadline_closed = True
            applied = self._registry.try_transition(
                self._key,
                lambda current: takeover_cell(current, entry, submitter, True),
            )
            if isinstance(applied, LockOutcome):
                raise refusal("registry_busy")
            raise delivery_error("deadline_expired")
        if self._first_intent is not None:
            raise delivery_error("workload_conflict")
        return entry

    async def _answer(self, channel: BoundedChannel, payload: bytes) -> None:
        await channel.write_typed_frame(
            FrameType.JSON, payload, self._clock.monotonic_ns() + FRAME_PROGRESS_NS
        )

    async def _attached(
        self,
        channel: BoundedChannel,
        submitter: Submitter,
        observational: bool,
    ) -> None:
        while True:
            started = self._clock.monotonic_ns()
            _, payload = await channel.read_typed_frame(
                started + FRAME_PROGRESS_NS, {FrameType.JSON.value: PRE_ATTACH_BYTES}
            )
            request = read_request(payload)
            if request is not None:
                if request.op == "status":
                    answer = status_envelope(request.request_id, self._observed())
                elif request.op == "start":
                    answer = await self._start(
                        submitter, request.request_id, observational
                    )
                elif request.op == "quiescence":
                    await self._answer(
                        channel,
                        await self._quiesce(
                            submitter, observational, request.request_id
                        ),
                    )
                    return
                elif request.op == "observe":
                    await self._send_answer(
                        channel,
                        submitter,
                        observational,
                        request.request_id,
                        command_answer,
                    )
                    return
                elif request.op == "session_observation":
                    await self._send_answer(
                        channel,
                        submitter,
                        observational,
                        request.request_id,
                        session_answer,
                    )
                    return
                elif request.op == "session_finalization":
                    await self._send_answer(
                        channel,
                        submitter,
                        observational,
                        request.request_id,
                        finalization_answer,
                    )
                    return
                else:
                    answer = error_envelope(request.request_id, operation_unknown())
                await self._answer(channel, answer)
                continue
            if self._registry.first_grant:
                closure = read_dispatcher_quiescence(payload)
                if closure is not None:
                    answer = await self._record_first_closure(
                        closure, submitter, observational
                    )
                    await self._answer(channel, answer)
                    return
            transfer = read_transfer(payload)
            if transfer is not None:
                await self._receive_transfer(
                    channel, submitter, observational, transfer, started
                )
                continue
            output = read_output(payload)
            if output is not None:
                await self._send_output(channel, submitter, observational, output)
                return
            log = read_log_request(payload)
            if log is not None:
                await self._send_log(channel, submitter, observational, log)
                return
            header = parse_header(payload, ACCEPT_WORKLOAD)
            declaration = header.sections[0]
            refusal: KoraProtocolError | None = None
            try:
                await self._executor.run(lambda: self._authorized(submitter))
            except KoraProtocolError as error:
                if error.code not in {
                    "submitter_superseded",
                    "deadline_expired",
                    "workload_conflict",
                }:
                    raise
                refusal = error
            repeated = declaration.sha256 == self._workload_sha256
            if refusal is None and self._admitted and not repeated:
                refusal = delivery_error("workload_busy")
            sink = refusal is not None or repeated
            if not sink:
                self._admitted = True
            prelaunch: dict[int, int] | None = None
            try:
                section = await receive_section(
                    channel,
                    declaration,
                    self._clock,
                    started + MESSAGE_PROGRESS_NS,
                    sink=sink,
                )
                if refusal is not None:
                    await self._answer(
                        channel, error_envelope(header.request_id, refusal)
                    )
                    continue
                decoded = (
                    None
                    if repeated
                    else await self._executor.run(partial(self._decoder, section))
                )
                section = bytearray()
                try:
                    entry = await self._executor.run(
                        lambda: self._authorized(submitter)
                    )
                    if decoded is not None:
                        digest = await self._executor.run(
                            partial(workload_digest, decoded)
                        )
                        entry = await self._executor.run(
                            lambda: self._authorized(submitter)
                        )
                        if (
                            decoded.dispatcher_id != submitter.dispatcher_id
                            or decoded.dispatcher_process != submitter.process
                            or digest != entry.workload_digest
                        ):
                            raise delivery_error("workload_conflict")
                        if self._workload is None:
                            if self._conformance and (
                                decoded.kind != "command"
                                or decoded.checkout_request is not None
                                or decoded.publish is not None
                            ):
                                raise delivery_error("workload_kind_unavailable")
                            if decoded.kind == "agent" and self._agent is not None:
                                self._session = self._agent
                            command = self._session
                            if (
                                sys.platform == "darwin"
                                and command is not None
                                and decoded.kind == "command"
                            ):
                                prelaunch = {}
                                await self._executor.run(
                                    partial(
                                        command.capture_prelaunch,
                                        prelaunch,
                                        decoded,
                                        started + MESSAGE_PROGRESS_NS,
                                    )
                                )
                                await self._executor.run(
                                    lambda: self._authorized(submitter)
                                )
                            if command is not None:
                                command.accept(submitter, prelaunch, decoded)
                            self._workload = decoded
                            self._workload_sha256 = declaration.sha256
                    answer = delivery_envelope(header.request_id, "accepted")
                except KoraProtocolError as error:
                    if error.code not in ENVELOPE_ERRORS:
                        raise
                    answer = error_envelope(header.request_id, error)
                prelaunch = None
                await self._answer(channel, answer)
            finally:
                prelaunch = None
                section = bytearray()
                decoded = None
                if not sink:
                    self._admitted = False

    def _transfer_answer(self, request_id: str, error: KoraProtocolError) -> bytes:
        if error.code not in ENVELOPE_ERRORS:
            raise error
        return error_envelope(request_id, error)

    async def _receive_transfer(
        self,
        channel: BoundedChannel,
        submitter: Submitter,
        observational: bool,
        request: TransferRequest,
        started: int,
    ) -> None:
        item = request.item
        command = self._session
        cutoff: int | None = None
        deadline = started + MESSAGE_PROGRESS_NS
        claimed = False

        def authorize() -> None:
            if self._closing is not None:
                raise delivery_error("transfer_refused")
            self._authorized(submitter, cutoff)
            if self._clock.monotonic_ns() >= deadline:
                raise ChannelError(ChannelFailure.DEADLINE)

        try:
            try:
                if command is None:
                    raise delivery_error("transfer_refused")
                if observational:
                    raise delivery_error("execution_unauthorized")
                entry = await self._transfer_native(lambda: self._authorized(submitter))
                cutoff = transfer_cutoff(self._clock, entry.deadline)
                if cutoff is not None:
                    deadline = min(deadline, cutoff)
                decision = command.decide_transfer(submitter, observational, item)
                claimed = True
            except KoraProtocolError as error:
                if error.code == "deadline_expired" or self._deadline_closed:
                    try:
                        await self._answer(
                            channel, self._transfer_answer(request.request_id, error)
                        )
                    finally:
                        channel.close()
                    return
                await read_transfer_bytes(channel, self._clock, item.size, deadline)
                await self._answer(
                    channel, self._transfer_answer(request.request_id, error)
                )
                return
            try:
                if decision == "write":
                    await self._store_transfer(
                        channel, command, item, deadline, authorize
                    )
                else:
                    digest = await read_transfer_bytes(
                        channel, self._clock, item.size, deadline
                    )

                    def complete() -> None:
                        authorize()
                        command.complete_seen(decision, item, digest)

                    await self._transfer_native(complete)
                await self._transfer_native(authorize)
            except KoraProtocolError as error:
                await self._answer(
                    channel, self._transfer_answer(request.request_id, error)
                )
                return
            await channel.write_typed_frame(
                FrameType.JSON,
                delivery_envelope(request.request_id, "transferred"),
                min(deadline, self._clock.monotonic_ns() + FRAME_PROGRESS_NS),
            )
        except NativeIONotInvoked:
            channel.close()
        except NativeIOUnresolved:
            claimed = False
            channel.close()
        except ChannelError:
            if cutoff is not None and self._clock.monotonic_ns() >= cutoff:
                await self._transfer_native(lambda: self._authorized(submitter, cutoff))
            raise
        finally:
            if command is not None and claimed:
                command.end_transfer()

    async def _send_output(
        self,
        channel: BoundedChannel,
        submitter: Submitter,
        observational: bool,
        request: OutputRequest,
    ) -> None:
        started_ns = self._clock.monotonic_ns()
        command = self._session
        opened: OpenedOutput | None = None
        outcome: str | None = None
        owned = True

        def dispose() -> None:
            nonlocal opened
            if opened is not None:
                current, opened = opened, None
                os.close(current.descriptor)

        try:
            try:
                if command is None:
                    raise delivery_error("transfer_refused")
                if observational:
                    raise delivery_error("execution_unauthorized")
                session = command
                deadline = started_ns + MESSAGE_PROGRESS_NS
                cutoff: int | None = None
                captured = False

                def active() -> None:
                    if self._closing is not None:
                        raise delivery_error("transfer_refused")
                    if self._clock.monotonic_ns() >= deadline:
                        raise ChannelError(ChannelFailure.DEADLINE)

                def authorize() -> None:
                    nonlocal cutoff, captured
                    if not captured:
                        entry = self._running()
                        cutoff = transfer_cutoff(self._clock, entry.deadline)
                        captured = True
                    self._authorized(submitter, cutoff)
                    active()

                def open_file() -> OpenedOutput:
                    nonlocal opened
                    authorize()
                    opened = session.open_output(submitter, request.name)
                    return opened

                current = await self._transfer_native(open_file, dispose)
                await self._transfer_native(
                    lambda: session.confirm_output(current, active),
                    dispose,
                )
                await self._transfer_native(authorize, dispose)
                await channel.write_typed_frame(
                    FrameType.JSON,
                    output_envelope(request.request_id, current.size, current.sha256),
                    min(deadline, self._clock.monotonic_ns() + FRAME_PROGRESS_NS),
                )
                offset = 0
                while offset < current.size:
                    length = min(SECTION_FRAME_BYTES, current.size - offset)
                    position = offset

                    def read(position: int = position, length: int = length) -> bytes:
                        authorize()
                        piece = session.read_output(current, position, length)
                        authorize()
                        return piece

                    chunk = await self._transfer_native(read, dispose)
                    await channel.write_typed_frame(
                        FrameType.BYTES,
                        chunk,
                        min(deadline, self._clock.monotonic_ns() + FRAME_PROGRESS_NS),
                    )
                    offset += len(chunk)

                def finish() -> None:
                    authorize()
                    session.read_output(current, current.size, 0)
                    dispose()

                await self._transfer_native(finish, dispose)
                await channel.write_typed_frame(
                    FrameType.JSON,
                    output_trailer(request.request_id, current.sha256),
                    min(deadline, self._clock.monotonic_ns() + FRAME_PROGRESS_NS),
                )
                outcome = "transferred"
            except KoraProtocolError as error:
                if error.code == "registry_busy":
                    error = delivery_error("workload_busy")
                outcome = "integrity" if error.code == "integrity_error" else "refused"
                await self._answer(
                    channel, self._transfer_answer(request.request_id, error)
                )
        except NativeIOSubmissionUncertain:
            owned = False
            channel.close()
        except NativeIOUnresolved:
            channel.close()
        finally:
            if owned:
                dispose()
            if command is not None and outcome is not None:
                command.note_output(outcome, started_ns)

    async def _send_answer(
        self,
        channel: BoundedChannel,
        submitter: Submitter,
        observational: bool,
        request_id: str,
        answer: Answer[Result],
    ) -> None:
        session = self._session

        def observe() -> Result:
            if self._closing is not None:
                raise delivery_error("transfer_refused")
            if session is None:
                raise delivery_error(answer.missing)
            self._current_submitter(submitter)
            return answer.read(session, submitter)

        try:
            if observational:
                raise delivery_error("execution_unauthorized")
            value = await self._transfer_native(observe)
        except KoraProtocolError as error:
            if error.code == "registry_busy":
                error = delivery_error("workload_busy")
            await self._answer(channel, self._transfer_answer(request_id, error))
        except (NativeIOSubmissionUncertain, NativeIOUnresolved):
            channel.close()
        else:
            await self._answer(channel, answer.envelope(request_id, value))

    def _current_submitter(self, submitter: Submitter) -> None:
        if self._running().submitter != submitter:
            raise delivery_error("submitter_superseded")
        same_process(self._identities, submitter.process)

    async def _record_first_closure(
        self,
        request: DispatcherQuiescenceRequest,
        submitter: Submitter,
        observational: bool,
    ) -> bytes:
        def write() -> None:
            registry, key = self._registry, self._key
            self._current_submitter(submitter)
            head = registry.read(key)
            if not isinstance(head, FirstGrantHead) or not isinstance(
                head.entry, Running
            ):
                raise delivery_error("submitter_superseded")
            grant = registry.linked_grant(key, head).grant
            if not original_submitter(grant, submitter):
                raise delivery_error("submitter_superseded")
            ack = request.acknowledgement
            same_grant = model_bytes(request.grant) == model_bytes(grant)
            if not same_grant or not key.matches_closure(ack, grant):
                raise delivery_error("workload_conflict")
            closure = DispatcherClosure(
                quiescence=ack, provenance="registry_acknowledgement", process=None
            )
            leaf = FirstClosureRecord(format="local-first-closure/1", closure=closure)
            record = model_bytes(leaf)
            ref = RetainedReference.describe(record)
            saved = registry.linked_closure(key, head, grant)
            if self._first_confirmed and saved is None:
                raise delivery_error("lineage_unavailable")
            if self._first_intent not in (None, ref) or (
                saved is not None
                and (self._first_intent is None or model_bytes(saved) != record)
            ):
                raise delivery_error("workload_conflict")
            if not self._first_confirmed:
                if (
                    not isinstance(self._session, CommandSession)
                    or self._admitted
                    or self._closing is not None
                ):
                    raise delivery_error("workload_busy")
                self._session.first_closure_ready()
                links = FirstGrantLinks(grant=head.first_grant.grant, closure=ref)
                head = FirstGrantHead.model_validate(
                    {**head.model_dump(), "first_grant": links}
                )
                head_digest = hashlib.sha256(model_bytes(head)).hexdigest()
                if self._first_head_digest not in (None, head_digest):
                    raise delivery_error("lineage_unavailable")
                if saved is None:
                    self._first_intent, self._first_head_digest = ref, head_digest
                    registry.put_evidence(key, head, "first-closure", record)
                else:
                    registry.synchronize_evidence(key, "first-closure")
                self._first_confirmed = True

        try:
            if observational:
                raise delivery_error("execution_unauthorized")
            async with self._completing:
                applied = await self._executor.run(
                    lambda: self._registry.under_lock(self._key, write)
                )
                if isinstance(applied, LockOutcome):
                    raise delivery_error("workload_busy")
        except (AuthenticationRefused, PeerRefused, KoraProtocolError) as error:
            return self._transfer_answer(
                request.request_id, self._first_operation_error(error)
            )
        return delivery_envelope(request.request_id, "dispatcher_quiescence_recorded")

    def _first_operation_error(
        self, error: KoraProtocolError | PeerRefused | AuthenticationRefused
    ) -> KoraProtocolError:
        if not isinstance(error, KoraProtocolError):
            return delivery_error("submitter_superseded")
        cause, session = error.__cause__, self._session
        if (
            self._registry.first_grant
            and isinstance(session, CommandSession)
            and isinstance(cause, OSError)
            and space_error(cause)
        ):
            session.fence_transfer()
            return delivery_error("journal_unavailable")
        return error

    def check_first_completion(self, head: LifecycleHead | None) -> None:
        if self._registry.first_grant and (
            not isinstance(head, FirstGrantHead)
            or head.first_grant.closure != self._first_intent
        ):
            raise delivery_error("workload_busy")

    async def _quiesce(
        self, submitter: Submitter, observational: bool, request_id: str
    ) -> bytes:
        started = self._clock.monotonic_ns()
        session = self._session
        current = partial(self._current_submitter, submitter)
        try:
            if observational:
                raise delivery_error("execution_unauthorized")
            await self._executor.run(current)
            if session is None or self._closing is not None:
                raise delivery_error("workload_busy")
            async with self._completing:
                record = self._record
                if record is None:
                    if self._registry.first_grant and not self._first_confirmed:
                        if isinstance(session, CommandSession):
                            session.first_closure_ready(retry=True)
                        raise delivery_error("workload_busy")
                    if self._registry.first_grant:
                        await self._executor.run(current)
                    if session.completion() is not Completion.COMPLETE:
                        raise delivery_error("workload_busy")
                    record = await self._complete(session, submitter)
                    self._record = record
        except (KoraProtocolError, PeerRefused) as refused:
            error = self._first_operation_error(refused)
            if error.code == "registry_busy":
                error = delivery_error("workload_busy")
            if error.code != "workload_busy":
                self._emit_quiescence("refused", started)
            return self._transfer_answer(request_id, error)
        if not self._completed.is_set():
            self._completed_at = self._clock.monotonic_ns()
            self._completed.set()
        self._emit_quiescence("completed", started)
        return quiescence_envelope(request_id, record)

    async def _complete(
        self, session: WorkloadSession, submitter: Submitter
    ) -> NormalCompletionQuiescence:
        exit_code = session.status()[2]
        reference = session.result_reference()
        result = (
            None
            if reference is None
            else CompletedResult(kind="agent", ref=reference)
            if isinstance(reference, ControlFileRef)
            else CompletedResult(
                kind="command",
                ref=JournalRecordRef(
                    offset=reference.offset,
                    length=reference.length,
                    digest=reference.digest,
                ),
            )
        )
        record = NormalCompletionQuiescence(
            kind="normal_completion",
            attempt_id=self._key.attempt_id,
            execution_domain_id=self._key.execution_domain_id,
            record_ref=f"registry:{self._key.name}",
            observed_at=self._clock.now(),
            scope=COMPLETION_SCOPE,
        )
        data = record.model_dump(mode="json")
        if not await self._executor.run(lambda: session.record_completion(data)):
            raise delivery_error("journal_unavailable")
        retirement = secrets.token_hex(16)
        applied = await self._executor.run(
            lambda: self._registry.try_transition(
                self._key,
                lambda entry: completed_cell(
                    entry,
                    self._identity,
                    submitter,
                    record,
                    result,
                    exit_code,
                    retirement,
                ),
                self.check_first_completion,
            )
        )
        if isinstance(applied, LockOutcome):
            raise delivery_error("workload_busy")
        if applied.transition.refusal is not None or applied.head is None:
            raise delivery_error("submitter_superseded")
        entry = applied.head.entry
        if not isinstance(entry, Completed):
            raise delivery_error("submitter_superseded")
        if isinstance(applied.head, FirstGrantHead):
            if applied.transition.entry is None:
                raise delivery_error("submitter_superseded")
            self.completion_head = applied.head
        return entry.quiescence

    def _emit_quiescence(self, outcome: str, started: int) -> None:
        waited = max(0, (self._clock.monotonic_ns() - started) // 1_000_000)
        level = Level.INFO if outcome == "completed" else Level.WARNING
        self._log.emit_at(level, QUIESCENCE, outcome=outcome, waited_ms=waited)

    async def completed(self) -> None:
        await self._completed.wait()
        if self._accepting is not None:
            await cancel_task(self._accepting)
        self._bound.listener.close()
        try:
            await self._linger()
        finally:
            unlink_bound(self._bound, self._name)

    def close_control_socket(self) -> bool:
        self._bound.listener.close()
        unlink_bound(self._bound, self._name)
        return socket_entry(self._bound.directory, self._name) is None

    async def _linger(self) -> None:
        deadline = self._completed_at + LINGER_NS
        while True:
            current = asyncio.current_task()
            others = {task for task in self._connections if task is not current}
            if not others or self._clock.monotonic_ns() >= deadline:
                return
            sleeper = asyncio.ensure_future(self._clock.sleep_until(deadline))
            try:
                await asyncio.wait(
                    {*others, sleeper}, return_when=asyncio.FIRST_COMPLETED
                )
            finally:
                await cancel_task(sleeper)

    async def _send_log(
        self,
        channel: BoundedChannel,
        submitter: Submitter,
        observational: bool,
        request: LogRequest,
    ) -> None:
        deadline = self._clock.monotonic_ns() + MESSAGE_PROGRESS_NS
        command = self._session
        opened: OpenedLog | None = None
        owned = True
        digest = hashlib.sha256()

        def dispose() -> None:
            nonlocal opened
            if opened is not None:
                current, opened = opened, None
                os.close(current.descriptor)

        def authorize() -> None:
            if self._closing is not None:
                raise delivery_error("transfer_refused")
            self._current_submitter(submitter)
            if self._clock.monotonic_ns() >= deadline:
                raise ChannelError(ChannelFailure.DEADLINE)

        def progress() -> int:
            return min(deadline, self._clock.monotonic_ns() + FRAME_PROGRESS_NS)

        try:
            try:
                if command is None:
                    raise delivery_error("transfer_refused")
                if observational:
                    raise delivery_error("execution_unauthorized")
                session = command

                def open_file() -> OpenedLog:
                    nonlocal opened
                    authorize()
                    opened = session.open_log(
                        submitter, request.which, request.from_offset
                    )
                    return opened

                current = await self._transfer_native(open_file, dispose)
                declared = current.size - current.offset
                await channel.write_typed_frame(
                    FrameType.JSON,
                    output_envelope(request.request_id, declared, current.sha256),
                    progress(),
                )
                for position in range(0, current.size, SECTION_FRAME_BYTES):

                    def read(start: int = position) -> bytes:
                        authorize()
                        length = min(SECTION_FRAME_BYTES, current.size - start)
                        piece = read_log_frame(current, start, length)
                        digest.update(piece)
                        return piece[max(0, current.offset - start) :]

                    chunk = await self._transfer_native(read, dispose)
                    if chunk:
                        await channel.write_typed_frame(
                            FrameType.BYTES, chunk, progress()
                        )

                def finish() -> None:
                    authorize()
                    dispose()
                    if "sha256:" + digest.hexdigest() != current.sha256:
                        raise delivery_error("integrity_error")

                await self._transfer_native(finish, dispose)
                await channel.write_typed_frame(
                    FrameType.JSON,
                    output_trailer(request.request_id, current.sha256),
                    progress(),
                )
            except KoraProtocolError as error:
                if error.code == "registry_busy":
                    error = delivery_error("workload_busy")
                await self._answer(
                    channel, self._transfer_answer(request.request_id, error)
                )
        except NativeIOSubmissionUncertain:
            owned = False
            channel.close()
        except NativeIOUnresolved:
            channel.close()
        finally:
            if owned:
                dispose()

    async def _transfer_native(
        self,
        operation: Callable[[], Result],
        dispose: Callable[[], None] | None = None,
    ) -> Result:
        def settled() -> None:
            self._transfer_native_settled = True
            if dispose is not None:
                dispose()

        return await self._executor.run(operation, after_uncertain_submission=settled)

    def _transfer_io(
        self, command: WorkloadSession, operation: Callable[[], Result]
    ) -> Result:
        try:
            return operation()
        except FilesystemError:
            raise delivery_error("transfer_refused") from None
        except OSError as error:
            if space_error(error):
                command.fence_transfer()
                raise delivery_error("journal_unavailable") from None
            if error.errno in {errno.ELOOP, errno.ENOTDIR}:
                raise delivery_error("transfer_refused") from None
            raise

    async def _store_transfer(
        self,
        channel: BoundedChannel,
        command: WorkloadSession,
        item: TransferItem,
        deadline: int,
        authorize: Callable[[], None],
    ) -> None:
        incoming: Incoming | None = None
        caller_owned = True

        def open_incoming() -> None:
            nonlocal incoming
            authorize()
            incoming = self._transfer_io(command, command.open_incoming)

        def dispose() -> None:
            nonlocal incoming
            if incoming is not None:
                owned, incoming = incoming, None
                self._transfer_io(command, lambda: command.discard_incoming(owned))

        async def run(operation: Callable[[], None]) -> None:
            await self._transfer_native(operation, dispose)

        try:
            try:
                await run(open_incoming)
            except KoraProtocolError:
                await read_transfer_bytes(channel, self._clock, item.size, deadline)
                raise
            opened = incoming
            if opened is None:
                raise RuntimeError("missing incoming descriptor")

            async def write(piece: memoryview) -> None:
                def write_piece() -> None:
                    if self._clock.monotonic_ns() >= deadline:
                        raise ChannelError(ChannelFailure.DEADLINE)
                    write_transfer_bytes(opened.descriptor, piece)

                await run(partial(self._transfer_io, command, write_piece))

            digest = await read_transfer_bytes(
                channel, self._clock, item.size, deadline, write
            )
            await run(
                lambda: self._transfer_io(
                    command,
                    lambda: command.finish_incoming(opened, item, digest, authorize),
                )
            )
        except NativeIOSubmissionUncertain:
            caller_owned = False
            raise
        finally:
            if caller_owned and incoming is not None:
                try:
                    await run(dispose)
                except (NativeIONotInvoked, KoraProtocolError) as error:
                    if incoming is None or (
                        isinstance(error, KoraProtocolError)
                        and error.code not in {"registry_busy", "runtime_closed"}
                    ):
                        raise
                    try:
                        cleanup = asyncio.get_running_loop().run_in_executor(
                            None, dispose
                        )
                    except (RuntimeError, MemoryError):
                        self._unresolved_disposal = dispose
                        raise NativeIOUnresolved from None
                    cancelled = await observed(cleanup)
                    cleanup.result()
                    if cancelled:
                        raise asyncio.CancelledError from None

    async def _start(
        self, submitter: Submitter, request_id: str, observational: bool
    ) -> bytes:
        command = self._session
        if command is None:
            return error_envelope(
                request_id, delivery_error("workload_kind_unavailable")
            )
        try:
            await self._executor.run(
                lambda: command.supervise(
                    submitter,
                    observational,
                    self._workload,
                    lambda: self._authorized(submitter),
                )
            )
        except KoraProtocolError as error:
            if error.code not in ENVELOPE_ERRORS:
                raise
            return error_envelope(request_id, error)
        finally:
            command.attach_drains()
        return delivery_envelope(request_id, "started")

    def _observed(self) -> StatusValue:
        command = self._session
        if command is None:
            state, phase, code = "starting", "preparation", None
        else:
            state, phase, code = command.status()
        status = RuntimeStatus(
            state=state,
            exit_code=code,
            phase=phase,
            observed_at=self._clock.now(),
        )
        return StatusValue(status=status, holds_workload=self._workload is not None)

    async def _tick(self) -> None:
        while True:
            await self._clock.sleep_until(self._clock.monotonic_ns() + REVERIFY_NS)
            self._flush()
            await self._reverify()

    async def _reverify(self) -> None:
        if self._conformance or self._completed.is_set():
            return
        bound = self._bound
        name = self._name
        path = self._path
        if await self._executor.run(lambda: unchanged_entry(bound, path, name)):
            return
        try:
            fresh = await self._executor.run(
                lambda: self._binder(path, name), BoundSocket.close
            )
        except (OSError, FilesystemError):
            self._log.emit(SOCKET_RECHECKED, outcome=Rebind.REFUSED.value)
            return
        if self._closing is not None or self._completed.is_set():
            try:
                unlink_bound(fresh, name)
            finally:
                fresh.close()
            return
        await self._swap(fresh)
        self._log.emit(SOCKET_RECHECKED, outcome=Rebind.REBOUND.value)

    async def _swap(self, fresh: BoundSocket) -> None:
        accepting = self._accepting
        old = self._bound
        self._bound = fresh
        self._accepting = asyncio.create_task(self._accept(fresh.listener))
        try:
            if accepting is not None:
                await asyncio.shield(cancel_task(accepting))
        finally:
            old.close()

    async def close(self) -> None:
        if self._closing is None:
            self._closing = asyncio.create_task(self._release())
        cancelled = False
        while not self._closing.done():
            try:
                await asyncio.shield(self._closing)
            except asyncio.CancelledError:
                if self._closing.cancelled():
                    raise
                cancelled = True
        self._closing.result()
        if cancelled:
            raise asyncio.CancelledError

    async def _release(self) -> None:
        self._bound.listener.close()
        for session in self._sessions:
            session.fence()
            session.close_journal()
        launches = None if self._launches is None else self._launches()
        tasks = [*self._connections]
        if self._accepting is not None:
            tasks.append(self._accepting)
        if self._ticking is not None:
            tasks.append(self._ticking)
        try:
            try:
                if launches is not None:
                    await launches.close()
            finally:
                for task in tasks:
                    task.cancel()
                outcomes = await asyncio.gather(*tasks, return_exceptions=True)
                for outcome in outcomes:
                    if isinstance(outcome, BaseException) and not isinstance(
                        outcome, asyncio.CancelledError
                    ):
                        raise outcome
        finally:
            settled = False
            workers_joined = False
            try:
                await self._executor.close()
            except NativeIOUnresolved:
                workers_joined = True
                raise
            else:
                settled = True
                workers_joined = True
            finally:
                try:
                    if workers_joined or self._transfer_native_settled:
                        await stopped(self._sessions)
                finally:
                    if (
                        (settled or self._transfer_native_settled)
                        and self._unresolved_disposal is None
                        and all(
                            session.result_work_settled() for session in self._sessions
                        )
                    ):
                        self._resources_settled = True
                        self._workload = None
                        self._workload_sha256 = None
                        self._bound.directory.close()
                        self._flush()
        if self._unresolved_disposal is not None:
            raise NativeIOUnresolved
