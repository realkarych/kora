import asyncio
import os
import select
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Callable
from contextlib import AbstractContextManager, ExitStack, nullcontext
from dataclasses import dataclass
from enum import StrEnum
from typing import Final, Protocol, cast

from pydantic import TypeAdapter

from kora.protocols.identity import ProcessIdentity
from kora.protocols.lifetime import (
    OperationId,
    ProcessDomain,
    ProcessLaunch,
    ProcessOutput,
    ProcessRegistration,
)
from kora.protocols.time import Clock
from kora.runner.channels import (
    BoundedChannel,
    CaptureDrain,
    ChannelError,
    ChannelFailure,
    cancel_task,
    wait_future,
)
from kora.runner.child_wait import (
    ChildWatch,
    DirectChildProbe,
    Readiness,
    native_direct_child_wait,
)
from kora.runner.gate import ExecutionConfig, SupervisorDescriptors, encode_deadline
from kora.runner.identity import (
    IdentityReader,
    IdentityState,
    NativeIdentityReader,
    ProcessSnapshot,
)
from kora.runner.identity import (
    complete_identity as complete_identity,
)
from kora.runner.process_stdio import GatedStdio, StdioStreams


class ProcessCondition(StrEnum):
    LIVE = "live"
    SETTLED = "settled"
    UNKNOWN = "unknown"
    MISMATCH = "mismatch"
    START_FAILED = "start_failed"


class SignalResult(StrEnum):
    SENT = "sent"
    SETTLED = "settled"
    UNKNOWN = "unknown"
    MISMATCH = "mismatch"


class ProcessError(Exception):
    def __init__(self, condition: ProcessCondition) -> None:
        self.condition = condition
        super().__init__(condition.value)


@dataclass(frozen=True)
class ProcessObservation:
    condition: ProcessCondition
    live_members: tuple[ProcessIdentity, ...]
    capture_eof: bool

    @property
    def settled(self) -> bool:
        return self.condition is ProcessCondition.SETTLED


NOTE_REAP: Final[int] = 0x10000000


class QueueHandle(Protocol):
    def fileno(self) -> int: ...

    def close(self) -> None: ...


class ExitAnchor:
    def __init__(self, pid: int, *, direct_child: bool = True) -> None:
        self._pid = pid
        self._direct_child = direct_child
        self._loop = asyncio.get_running_loop()
        self._ready: asyncio.Future[None] = self._loop.create_future()
        self._reaped: asyncio.Future[None] = self._loop.create_future()
        self._pidfd: int | None = None
        self._poller: QueueHandle | None = None
        self._queue: QueueHandle | None = None
        self._descriptor: int | None = None
        self.exited = False
        self.reaped = False
        self.unknown = False
        try:
            if sys.platform == "linux":
                self._pidfd = os.pidfd_open(pid)
                self._descriptor = self._pidfd
                if not direct_child:
                    poller = select.epoll()
                    self._poller = poller
                    poller.register(self._pidfd, select.EPOLLIN | select.EPOLLONESHOT)
                    self._descriptor = poller.fileno()
            elif sys.platform == "darwin":
                retention, notes = (
                    (select.KQ_EV_ONESHOT, select.KQ_NOTE_EXIT)
                    if direct_child
                    else (select.KQ_EV_CLEAR, select.KQ_NOTE_EXIT | NOTE_REAP)
                )
                queue = select.kqueue()
                self._queue = queue
                queue.control(
                    [
                        select.kevent(
                            pid,
                            filter=select.KQ_FILTER_PROC,
                            flags=select.KQ_EV_ADD | retention,
                            fflags=notes,
                        )
                    ],
                    0,
                    0,
                )
                self._descriptor = self._queue.fileno()
            else:
                raise ValueError("unsupported local process platform")
            self._loop.add_reader(self._descriptor, self._observe_exit)
        except OSError:
            self.unknown = True
            self._ready.set_result(None)
            self._reaped.set_result(None)

    def _observe_exit(self) -> None:
        try:
            if sys.platform == "linux" and self._pidfd is not None:
                if self._direct_child:
                    status = os.waitid(
                        os.P_PIDFD, self._pidfd, os.WEXITED | os.WNOWAIT | os.WNOHANG
                    )
                    if status is None:
                        return
                    self.exited = status.si_pid == self._pid
                    self.unknown = not self.exited
                elif self._poller is not None:
                    poller = cast(select.epoll, self._poller)
                    events = poller.poll(0)
                    if not events:
                        return
                    self.exited = True
                    self.reaped = any(mask & select.EPOLLHUP for _, mask in events)
                    if not self.reaped:
                        poller.modify(self._pidfd, select.EPOLLHUP)
            elif sys.platform == "darwin" and self._queue is not None:
                events = cast(select.kqueue, self._queue).control(None, 2, 0)
                if not events:
                    return
                owned = tuple(event for event in events if event.ident == self._pid)
                self.exited = self.exited or any(
                    event.fflags & select.KQ_NOTE_EXIT for event in owned
                )
                self.reaped = any(event.fflags & NOTE_REAP for event in owned)
                self.unknown = not self.exited
        except OSError:
            self.unknown = True
        if not self._ready.done() and (self.exited or self.unknown):
            self._ready.set_result(None)
        if self._direct_child or self.reaped or self.unknown:
            if self._descriptor is not None:
                self._loop.remove_reader(self._descriptor)
                self._descriptor = None
            if not self._reaped.done():
                self._reaped.set_result(None)

    async def wait(self, deadline_ns: int, clock: Clock) -> None:
        if self.unknown:
            raise ProcessError(ProcessCondition.UNKNOWN)
        if self.exited:
            return
        await wait_future(self._ready, deadline_ns, clock)
        if self.unknown:
            raise ProcessError(ProcessCondition.UNKNOWN)

    def signal(self, requested: signal.Signals) -> SignalResult:
        if self.unknown:
            return SignalResult.UNKNOWN
        if self.exited:
            return SignalResult.SETTLED
        try:
            if sys.platform == "linux":
                if self._pidfd is None:
                    return SignalResult.UNKNOWN
                signal.pidfd_send_signal(self._pidfd, requested)
            else:
                os.kill(self._pid, requested)
        except ProcessLookupError:
            return SignalResult.SETTLED
        except OSError:
            return SignalResult.UNKNOWN
        return SignalResult.SENT

    def live_now(self) -> bool:
        if not self._ready.done():
            self._observe_exit()
        return not self._ready.done()

    @property
    def readiness(self) -> asyncio.Future[None]:
        return self._ready

    @property
    def next_change(self) -> asyncio.Future[None]:
        return self._reaped if self.exited else self._ready

    def close(self) -> None:
        if self._descriptor is not None:
            self._loop.remove_reader(self._descriptor)
            self._descriptor = None
        if self._poller is not None:
            self._poller.close()
            self._poller = None
        if self._pidfd is not None:
            os.close(self._pidfd)
            self._pidfd = None
        if self._queue is not None:
            self._queue.close()
            self._queue = None
        self._ready.cancel()
        self._reaped.cancel()


def matches_domain(process: ProcessSnapshot, registration: ProcessRegistration) -> bool:
    return (
        complete_identity(process.identity)
        and process.process_group_id == registration.process_group_id
        and process.session_id == registration.session_id
        and process.identity.host_id == registration.process.host_id
        and process.identity.boot_id == registration.process.boot_id
        and process.identity.pid_namespace == registration.process.pid_namespace
    )


class MemberWatches:
    def __init__(
        self, clock: Clock, identities: IdentityReader, capacity: int = 65536
    ) -> None:
        if isinstance(capacity, bool) or not 1 <= capacity <= 65536:
            raise ValueError("member watch capacity must be between 1 and 65536")
        self.clock = clock
        self.identities = identities
        self.capacity = capacity
        self.entries: dict[int, tuple[ProcessIdentity, ExitAnchor]] = {}

    def check_deadline(self, deadline_ns: int | None) -> None:
        if deadline_ns is not None and self.clock.monotonic_ns() >= deadline_ns:
            raise ProcessError(ProcessCondition.UNKNOWN)

    def retain(
        self,
        process: ProcessSnapshot,
        registration: ProcessRegistration,
        deadline_ns: int | None,
        *,
        allow_collection: bool = False,
    ) -> bool:
        self.check_deadline(deadline_ns)
        self.validate(process, registration, deadline_ns)
        pid = process.identity.pid
        previous = self.entries.get(pid)
        if previous is not None:
            if previous[0] != process.identity:
                raise ProcessError(ProcessCondition.MISMATCH)
            if previous[1].unknown:
                raise ProcessError(ProcessCondition.UNKNOWN)
            return True
        if len(self.entries) >= self.capacity:
            raise ProcessError(ProcessCondition.UNKNOWN)
        anchor = ExitAnchor(pid, direct_child=False)
        try:
            self.check_deadline(deadline_ns)
            observed = self.identities.read(pid)
            self.check_deadline(deadline_ns)
            current = observed.process
            if (
                allow_collection
                and observed.state is IdentityState.ABSENT
                and current is None
            ):
                anchor.close()
                return False
            if (
                anchor.unknown
                or observed.state is not IdentityState.PRESENT
                or current is None
            ):
                raise ProcessError(ProcessCondition.UNKNOWN)
            if current.identity != process.identity or not matches_domain(
                current, registration
            ):
                raise ProcessError(ProcessCondition.MISMATCH)
        except ProcessError:
            anchor.close()
            raise
        self.entries[pid] = (process.identity, anchor)
        return True

    def validate(
        self,
        process: ProcessSnapshot,
        registration: ProcessRegistration,
        deadline_ns: int | None,
    ) -> None:
        self.check_deadline(deadline_ns)
        previous = self.entries.get(process.identity.pid)
        if not matches_domain(process, registration) or (
            previous is not None and previous[0] != process.identity
        ):
            raise ProcessError(ProcessCondition.MISMATCH)

    def omitted_pending(self, visible: set[int], deadline_ns: int | None) -> bool:
        pending = False
        for pid, (_, anchor) in tuple(self.entries.items()):
            self.check_deadline(deadline_ns)
            if pid not in visible:
                if anchor.unknown or not anchor.exited:
                    pending = True
                else:
                    anchor.close()
                    del self.entries[pid]
        return pending

    def pending(self) -> tuple[asyncio.Future[None], ...]:
        return tuple(
            anchor.next_change
            for _, anchor in self.entries.values()
            if not anchor.next_change.done()
        )

    def dispose(self) -> None:
        for _, anchor in self.entries.values():
            anchor.close()
        self.entries.clear()


async def wait_member_change(
    pending: tuple[asyncio.Future[None], ...],
    deadline_ns: int,
    clock: Clock,
    *,
    refresh_ns: int | None = None,
) -> None:
    if clock.monotonic_ns() >= deadline_ns:
        raise ChannelError(ChannelFailure.DEADLINE)
    if not pending:
        raise ProcessError(ProcessCondition.UNKNOWN)
    wake_ns = deadline_ns if refresh_ns is None else min(deadline_ns, refresh_ns)
    timeout = asyncio.create_task(clock.sleep_until(wake_ns))
    try:
        await asyncio.wait((*pending, timeout), return_when=asyncio.FIRST_COMPLETED)
        if timeout.done():
            timeout.result()
        if clock.monotonic_ns() >= deadline_ns:
            raise ChannelError(ChannelFailure.DEADLINE)
    finally:
        await cancel_task(timeout)


@dataclass(frozen=True)
class RecoveryObservation:
    condition: ProcessCondition
    live_members: tuple[ProcessIdentity, ...]
    observed_exits: tuple[ProcessIdentity, ...]
    group_empty: bool

    @property
    def settled(self) -> bool:
        return self.condition is ProcessCondition.SETTLED


@dataclass(frozen=True)
class _RecoveryPass:
    observation: RecoveryObservation
    waitable: bool = False
    refresh: bool = False


class RecoveredProcess:
    def __init__(
        self,
        registration: ProcessRegistration,
        clock: Clock,
        identities: IdentityReader,
        *,
        max_members: int = 65536,
    ) -> None:
        self.registration = registration
        self.clock = clock
        self.identities = identities
        self.members = MemberWatches(clock, identities, max_members)
        self.closed = False
        self.disposed = False
        self._disposal: asyncio.Future[None] | None = None

    @property
    def watcher_count(self) -> int:
        return len(self.members.entries)

    def readiness(self) -> tuple[asyncio.Future[None], ...]:
        return self.members.pending()

    def _scope_matches(self) -> bool:
        registration = self.registration
        current = self.identities.read(os.getpid())
        process = current.process
        return (
            current.state is IdentityState.PRESENT
            and process is not None
            and complete_identity(process.identity)
            and complete_identity(registration.process)
            and registration.process.leads_group
            and registration.process_group_id == registration.process.pid
            and registration.process_group_id != os.getpgrp()
            and process.identity.host_id == registration.process.host_id
            and process.identity.boot_id == registration.process.boot_id
            and process.identity.pid_namespace == registration.process.pid_namespace
        )

    def observe(self, deadline_ns: int) -> RecoveryObservation:
        return self._observe(deadline_ns).observation

    def _observe(self, deadline_ns: int) -> _RecoveryPass:
        unknown = RecoveryObservation(ProcessCondition.UNKNOWN, (), (), False)
        refused = _RecoveryPass(unknown)
        if self.closed:
            return _RecoveryPass(
                RecoveryObservation(ProcessCondition.SETTLED, (), (), True)
            )
        if self.disposed or not self._scope_matches():
            return refused
        previous_count = self.watcher_count
        try:
            self.members.check_deadline(deadline_ns)
            leader = self.identities.read(self.registration.process.pid)
            process = leader.process
            if leader.state is IdentityState.UNKNOWN:
                return refused
            if process is not None and (
                process.identity != self.registration.process
                or not matches_domain(process, self.registration)
            ):
                return refused
            collected = False
            if process is not None and not process.dead:
                collected = not self.members.retain(
                    process, self.registration, deadline_ns, allow_collection=True
                )
            group = self.identities.group(
                self.registration.process_group_id, deadline_ns
            )
            if group.state is not IdentityState.PRESENT:
                return refused
            visible = {pid for pid, _ in group.members}
            if (
                process is not None
                and not collected
                and process.identity.pid not in visible
            ):
                self.members.check_deadline(deadline_ns)
                refreshed = self.identities.read(self.registration.process.pid)
                self.members.check_deadline(deadline_ns)
                current = refreshed.process
                if refreshed.state is IdentityState.ABSENT and current is None:
                    leader = refreshed
                    process = None
                elif (
                    refreshed.state is IdentityState.PRESENT
                    and current is not None
                    and current.dead
                    and current.identity == self.registration.process
                    and matches_domain(current, self.registration)
                ):
                    leader = refreshed
                    process = current
                    visible.add(current.identity.pid)
                else:
                    return refused
                collected = True
            omitted = self.members.omitted_pending(visible, deadline_ns)
            live: list[ProcessIdentity] = []
            incomplete = False
            refresh = False
            for pid, member in group.members:
                self.members.check_deadline(deadline_ns)
                candidate = member.process
                if member.state is IdentityState.ABSENT and candidate is None:
                    incomplete = True
                    refresh = True
                    continue
                if member.state is not IdentityState.PRESENT or candidate is None:
                    return refused
                if (
                    pid == self.registration.process.pid
                    and candidate.identity != self.registration.process
                ):
                    return refused
                self.members.validate(candidate, self.registration, deadline_ns)
                if not candidate.dead:
                    if not self.members.retain(
                        candidate,
                        self.registration,
                        deadline_ns,
                        allow_collection=True,
                    ):
                        collected = True
                        continue
                    live.append(candidate.identity)
                else:
                    retained = self.members.entries.get(pid)
                    refresh = (
                        refresh or retained is None or retained[1].next_change.done()
                    )
            exits = tuple(
                identity
                for identity, anchor in self.members.entries.values()
                if anchor.exited
            )
            terminal = (
                (leader.state is IdentityState.PRESENT and process is None)
                or (leader.state is IdentityState.ABSENT and process is not None)
                or any(anchor.unknown for _, anchor in self.members.entries.values())
            )
            waitable = not terminal and (refresh or bool(self.members.pending()))
            if incomplete:
                return _RecoveryPass(unknown, waitable, refresh)
            if omitted:
                return _RecoveryPass(
                    RecoveryObservation(
                        ProcessCondition.UNKNOWN, tuple(live), exits, False
                    ),
                    waitable,
                    refresh,
                )
            if (
                leader.state is IdentityState.ABSENT and not group.members
            ) or collected:
                confirmation = self.identities.group(
                    self.registration.process_group_id, deadline_ns
                )
                final_leader = self.identities.read(self.registration.process.pid)
                self.members.check_deadline(deadline_ns)
                if (
                    confirmation.state is IdentityState.PRESENT
                    and not confirmation.members
                    and final_leader.state is IdentityState.ABSENT
                    and all(
                        anchor.exited and not anchor.unknown
                        for _, anchor in self.members.entries.values()
                    )
                ):
                    return _RecoveryPass(
                        RecoveryObservation(ProcessCondition.SETTLED, (), exits, True)
                    )
            if collected:
                return _RecoveryPass(unknown, waitable, refresh)
            condition = (
                ProcessCondition.LIVE
                if process is not None and not process.dead
                else ProcessCondition.UNKNOWN
            )
            return _RecoveryPass(
                RecoveryObservation(condition, tuple(live), exits, False),
                waitable,
                refresh,
            )
        except ProcessError:
            if previous_count == 0 or self.watcher_count > previous_count:
                self.dispose_observation()
            return refused

    def signal(self, requested: signal.Signals, deadline_ns: int) -> SignalResult:
        if requested not in (signal.SIGTERM, signal.SIGKILL):
            raise ValueError("only TERM and KILL are local cleanup signals")
        observation = self.observe(deadline_ns)
        if observation.settled:
            return SignalResult.SETTLED
        if observation.condition is not ProcessCondition.LIVE:
            return SignalResult.UNKNOWN
        current = self.identities.read(self.registration.process.pid)
        process = current.process
        if (
            self.clock.monotonic_ns() >= deadline_ns
            or current.state is not IdentityState.PRESENT
            or process is None
            or process.dead
            or process.identity != self.registration.process
            or not matches_domain(process, self.registration)
        ):
            return SignalResult.UNKNOWN
        try:
            os.killpg(self.registration.process_group_id, requested)
        except (PermissionError, ProcessLookupError):
            return SignalResult.UNKNOWN
        return SignalResult.SENT

    async def settle(self, deadline_ns: int) -> None:
        while True:
            if self.clock.monotonic_ns() >= deadline_ns:
                raise ChannelError(ChannelFailure.DEADLINE)
            observed = self._observe(deadline_ns)
            completed_ns = self.clock.monotonic_ns()
            if completed_ns >= deadline_ns:
                raise ChannelError(ChannelFailure.DEADLINE)
            if observed.observation.settled:
                return
            if not observed.waitable:
                raise ProcessError(ProcessCondition.UNKNOWN)
            if self._disposal is None:
                self._disposal = asyncio.get_running_loop().create_future()
            if self.disposed:
                continue
            await wait_member_change(
                (*self.members.pending(), self._disposal),
                deadline_ns,
                self.clock,
                refresh_ns=completed_ns + 100_000_000 if observed.refresh else None,
            )

    def release(self, deadline_ns: int) -> None:
        if self.closed:
            return
        if not self.observe(deadline_ns).settled:
            raise ProcessError(ProcessCondition.UNKNOWN)
        self.members.dispose()
        self.closed = True

    def dispose_observation(self) -> None:
        self.disposed = True
        if self._disposal is not None and not self._disposal.done():
            self._disposal.set_result(None)
        self.members.dispose()


class DirectWaitOwner(Protocol):
    def protect_spawn(self) -> AbstractContextManager[None]: ...

    def register(self, pid: int) -> None: ...

    def release(self, pid: int) -> None: ...


def mapped_deadline_ns(deadline_ns: int, clock: Clock) -> int:
    return time.monotonic_ns() + max(0, deadline_ns - clock.monotonic_ns())


class GatedProcess:
    def __init__(
        self,
        launch: ProcessLaunch,
        operation_id: OperationId,
        deadline_ns: int,
        clock: Clock,
        identities: IdentityReader,
        cwd_descriptor: int,
        *,
        max_members: int = 65536,
        child_probe: DirectChildProbe | None = None,
        child_watch: Callable[[int], ChildWatch] | None = None,
        stdio_limit: int | None = None,
        raw_stdio: bool = False,
        separate_stdin: bool = False,
        stdout_sink: Callable[[bytes], None] | None = None,
        stderr_sink: Callable[[bytes], None] | None = None,
        wait_owner: DirectWaitOwner | None = None,
        supervisor: SupervisorDescriptors | None = None,
    ) -> None:
        self._launch = launch
        self._operation_id = operation_id
        self._deadline = deadline_ns
        self._clock = clock
        self._identities = identities
        self._child_probe = child_probe
        self._child_watch = child_watch
        self._leader_watch: ChildWatch | None = None
        self._watch_generation = 0
        self._reap_waiters = 0
        self._cleanup_waits_for_reap = False
        self._child_ready = False
        self._release_wake: asyncio.Future[None] | None = None
        self._process: subprocess.Popen[bytes] | None = None
        self._anchor: ExitAnchor | None = None
        self._watches = MemberWatches(clock, identities, max_members)
        self._channel: BoundedChannel | None = None
        self._stdio: GatedStdio | BoundedChannel | None = None
        self._stdin: socket.socket | None = None
        self._raw_borrowed = False
        self._captures: list[CaptureDrain] = []
        self._registration: ProcessRegistration | None = None
        self._start_failed = False
        self._prepared = False
        self._activation_attempted = False
        self._activated = False
        self._closing = False
        self._released = False
        self._gate_close_failed = False
        self._unstarted_capture_close_failed = False
        self._wait_owner = wait_owner
        self._start(
            cwd_descriptor,
            stdio_limit,
            raw_stdio,
            separate_stdin,
            stdout_sink,
            stderr_sink,
            supervisor,
        )

    @property
    def registration(self) -> ProcessRegistration | None:
        return self._registration

    @property
    def returncode(self) -> int | None:
        return self._process.returncode if self._process is not None else None

    @property
    def closed(self) -> bool:
        return self._released

    @property
    def gate_close_failed(self) -> bool:
        return (
            self._gate_close_failed
            or self._unstarted_capture_close_failed
            or (self._channel is not None and self._channel.close_failed)
            or (isinstance(self._stdio, BoundedChannel) and self._stdio.close_failed)
        )

    @property
    def capture_bytes(self) -> int:
        return sum(capture.bytes_discarded for capture in self._captures)

    @property
    def capture_eofs(self) -> tuple[bool, ...]:
        return tuple(capture.eof for capture in self._captures)

    def readiness(self) -> tuple[asyncio.Future[None], ...]:
        pending = self._watches.pending()
        if self._anchor is not None and not self._anchor.readiness.done():
            pending += (self._anchor.readiness,)
        return pending + tuple(
            capture.readiness
            for capture in self._captures
            if not capture.closed and not capture.readiness.done()
        )

    @property
    def cleanup_reap_change(self) -> asyncio.Future[None] | None:
        if self._cleanup_waits_for_reap and self._leader_watch is not None:
            return self._leader_watch.changed
        return None

    def _output_descriptor(
        self,
        mode: ProcessOutput | None,
        owned: ExitStack,
        sink: Callable[[bytes], None] | None = None,
    ) -> int:
        if mode is ProcessOutput.CAPTURE:
            reading, writing = os.pipe()
            owned.callback(os.close, writing)
            try:
                capture = CaptureDrain(reading, sink)
            except OSError:
                os.close(reading)
                raise
            self._captures.append(capture)
            return writing
        descriptor = os.open(os.devnull, os.O_WRONLY)
        owned.callback(os.close, descriptor)
        return descriptor

    def _start(
        self,
        cwd_descriptor: int,
        stdio_limit: int | None,
        raw_stdio: bool,
        separate_stdin: bool,
        stdout_sink: Callable[[bytes], None] | None,
        stderr_sink: Callable[[bytes], None] | None,
        supervisor: SupervisorDescriptors | None,
    ) -> None:
        asyncio.get_running_loop()
        header = encode_deadline(mapped_deadline_ns(self._deadline, self._clock))
        try:
            with ExitStack() as child_descriptors:
                parent, child = socket.socketpair()
                self._channel = BoundedChannel(parent, self._clock)
                child_descriptors.callback(child.close)
                parent.sendall(header)
                input_descriptor = subprocess.DEVNULL
                stdio_child: socket.socket | None = None
                if stdio_limit is not None or raw_stdio:
                    stdio_parent, stdio_child = socket.socketpair()
                    child_descriptors.callback(stdio_child.close)
                    try:
                        self._stdio = (
                            GatedStdio(stdio_parent, stdio_limit)
                            if stdio_limit is not None
                            else BoundedChannel(
                                stdio_parent, self._clock, cutoff_ns=self._deadline
                            )
                        )
                    except OSError:
                        try:
                            stdio_parent.close()
                        except OSError:
                            self._gate_close_failed = True
                        raise
                    input_descriptor = stdio_child.fileno()
                if separate_stdin:
                    self._stdin, child_input = socket.socketpair()
                    child_descriptors.callback(child_input.close)
                    self._stdin.setblocking(False)
                    input_descriptor = child_input.fileno()
                directory = os.dup(cwd_descriptor)
                child_descriptors.callback(os.close, directory)
                output_descriptor = (
                    stdio_child.fileno()
                    if stdio_child is not None
                    else self._output_descriptor(
                        self._launch.stdout, child_descriptors, stdout_sink
                    )
                )
                errors = self._output_descriptor(
                    self._launch.stderr, child_descriptors, stderr_sink
                )
                environment = {
                    "KORA_GATE_CONTROL_FD": str(child.fileno()),
                    "KORA_GATE_CWD_FD": str(directory),
                }
                descriptors = (child.fileno(), directory)
                if supervisor is not None:
                    environment.update(supervisor.environment())
                    descriptors += (supervisor.readiness, supervisor.control)
                with (
                    self._wait_owner.protect_spawn()
                    if self._wait_owner is not None
                    else nullcontext()
                ):
                    self._process = subprocess.Popen(
                        [sys.executable, "-I", "-m", "kora.runner.gate"],
                        stdin=input_descriptor,
                        shell=False,
                        stdout=output_descriptor,
                        stderr=errors,
                        env=environment,
                        close_fds=True,
                        pass_fds=descriptors,
                        process_group=(
                            0
                            if self._launch.domain is ProcessDomain.INVOCATION
                            else None
                        ),
                        start_new_session=self._launch.domain is ProcessDomain.DETACHED,
                    )
                    if self._wait_owner is not None:
                        self._wait_owner.register(self._process.pid)
                if stdio_child is not None:
                    stdio_child.close()
                self._anchor = ExitAnchor(self._process.pid)
                observed = self._identities.read(self._process.pid)
                process = observed.process
                if observed.state is IdentityState.PRESENT and process is not None:
                    self._registration = ProcessRegistration(
                        process=process.identity,
                        acquisition_operation_id=self._operation_id,
                        process_group_id=process.process_group_id,
                        session_id=process.session_id,
                    )
        except OSError:
            self._start_failed = True
            if self._process is None:
                for capture in self._captures:
                    try:
                        capture.close()
                    except OSError:
                        self._unstarted_capture_close_failed = True
            self._close_gate_after_failure()

    def _registered(self) -> ProcessRegistration:
        if self._start_failed:
            raise ProcessError(ProcessCondition.START_FAILED)
        if self._registration is None:
            raise ProcessError(ProcessCondition.UNKNOWN)
        registration = self._registration
        if not complete_identity(registration.process):
            raise ProcessError(ProcessCondition.UNKNOWN)
        if (
            self._process is None
            or registration.process.pid != self._process.pid
            or registration.process_group_id != registration.process.pid
            or registration.process_group_id == os.getpgrp()
            or not registration.process.leads_group
            or (
                self._launch.domain is ProcessDomain.DETACHED
                and registration.session_id != registration.process.pid
            )
            or (
                self._launch.domain is ProcessDomain.INVOCATION
                and registration.session_id != os.getsid(0)
            )
        ):
            raise ProcessError(ProcessCondition.MISMATCH)
        return registration

    async def prepare(self) -> ProcessRegistration:
        try:
            return await self._prepare()
        except (
            ProcessError,
            ChannelError,
            asyncio.CancelledError,
            ValueError,
            OSError,
        ):
            if self._stdio is not None:
                self._close_gate_after_failure()
            raise

    def require_acquired(self) -> None:
        self._acquired()

    def _acquired(self) -> tuple[ProcessRegistration, BoundedChannel]:
        registration = self._registered()
        anchor = self._anchor
        channel = self._channel
        if anchor is None or anchor.unknown or channel is None or self._closing:
            raise ProcessError(ProcessCondition.UNKNOWN)
        return registration, channel

    async def _prepare(self) -> ProcessRegistration:
        registration, channel = self._acquired()
        if self._prepared:
            return registration
        if isinstance(self._stdio, GatedStdio):
            await self._stdio.prepare(self._deadline, self._clock)
        metadata, payload = ExecutionConfig.from_launch(self._launch).encode()
        await channel.write_frame(metadata, self._deadline)
        await channel.write_record(payload, self._deadline)
        ready = await channel.read_frame(self._deadline)
        if ready != b"ready":
            raise ChannelError(ChannelFailure.MALFORMED)
        observation = self.observe(self._deadline)
        if observation.condition is not ProcessCondition.LIVE:
            raise ProcessError(observation.condition)
        self._prepared = True
        return registration

    async def acknowledge(self) -> None:
        try:
            await self._acknowledge()
        except (ProcessError, ChannelError, asyncio.CancelledError, OSError):
            if self._stdio is not None:
                self._close_gate_after_failure()
            raise

    async def _acknowledge(self) -> None:
        if self._closing or not self._prepared:
            raise ProcessError(ProcessCondition.UNKNOWN)
        if self._activated:
            return
        channel = self._channel
        if channel is None:
            raise ProcessError(ProcessCondition.UNKNOWN)
        observation = self.observe(self._deadline)
        if observation.condition is not ProcessCondition.LIVE:
            raise ProcessError(observation.condition)
        self._activation_attempted = True
        await channel.write_frame(b"activate", self._deadline)
        self._activated = True
        channel.close()

    def borrow_stdio(self) -> StdioStreams:
        if self._stdin is not None:
            raise ChannelError(ChannelFailure.CLOSED)
        return self._borrow_stdio()

    def borrow_separate_stdio(self) -> tuple[asyncio.StreamReader, socket.socket]:
        if self._stdin is None:
            raise ChannelError(ChannelFailure.CLOSED)
        reader, _ = self._borrow_stdio()
        return reader, self._stdin

    def _borrow_stdio(self) -> StdioStreams:
        stdio = self._stdio
        if not isinstance(stdio, GatedStdio) or not self._activated or self._closing:
            raise ChannelError(ChannelFailure.CLOSED)
        if self._clock.monotonic_ns() >= self._deadline:
            raise ChannelError(ChannelFailure.DEADLINE)
        return stdio.borrow()

    def borrow_channel(self, registration: ProcessRegistration) -> BoundedChannel:
        stdio = self._stdio
        if (
            not isinstance(stdio, BoundedChannel)
            or not self._activated
            or self._closing
        ):
            raise ChannelError(ChannelFailure.CLOSED)
        if self._clock.monotonic_ns() >= self._deadline:
            raise ChannelError(ChannelFailure.DEADLINE)
        if stdio.closed or stdio.close_failed:
            raise ChannelError(ChannelFailure.CLOSED)
        if registration is not self._registered():
            raise ProcessError(ProcessCondition.MISMATCH)
        if self._raw_borrowed:
            raise ChannelError(ChannelFailure.BUSY)
        self._raw_borrowed = True
        return stdio

    def close_gate(self) -> None:
        self._closing = True
        first: OSError | None = None
        for resource in (self._channel, self._stdio, self._stdin):
            if resource is not None:
                try:
                    resource.close()
                except OSError as error:
                    if first is None:
                        first = error
        if first is not None:
            self._gate_close_failed = True
            raise first
        if (
            self._start_failed
            and self._process is None
            and not self._unstarted_capture_close_failed
        ):
            self._released = True

    def _close_gate_after_failure(self) -> None:
        try:
            self.close_gate()
        except OSError:
            return

    def _matches(self, process: ProcessSnapshot) -> bool:
        registration = self._registration
        return registration is not None and (
            process.identity == registration.process
            and process.process_group_id == registration.process_group_id
            and process.session_id == registration.session_id
        )

    def _reaped_since_scan(self, process: ProcessSnapshot) -> bool:
        return (
            process.dead
            and self._identities.read(process.identity.pid).state
            is IdentityState.ABSENT
        )

    def _confirm_dead_group(
        self, known_dead: dict[int, ProcessIdentity], deadline_ns: int | None
    ) -> bool:
        registration = self._registration
        if registration is None:
            return False
        confirmation = self._identities.group(
            registration.process_group_id, deadline_ns
        )
        if confirmation.state is not IdentityState.PRESENT:
            return False
        if registration.process.pid not in tuple(
            pid for pid, _ in confirmation.members
        ):
            return False
        for pid, observation in confirmation.members:
            if pid not in known_dead or observation.state is IdentityState.UNKNOWN:
                return False
            process = observation.process
            if process is not None and (
                not process.dead
                or process.identity != known_dead[pid]
                or process.process_group_id != registration.process_group_id
                or process.session_id != registration.session_id
            ):
                return False
        return True

    def observe(self, deadline_ns: int | None = None) -> ProcessObservation:
        anchor = self._anchor
        registration = self._registration
        exited = anchor is not None and anchor.exited
        eof = all(capture.eof for capture in self._captures)
        if registration is None or anchor is None or anchor.unknown:
            return ProcessObservation(ProcessCondition.UNKNOWN, (), eof)
        if self._process is None or registration.process.pid != self._process.pid:
            return ProcessObservation(ProcessCondition.MISMATCH, (), eof)
        if not complete_identity(registration.process):
            return ProcessObservation(ProcessCondition.UNKNOWN, (), eof)
        leader = self._identities.read(registration.process.pid)
        if leader.state is IdentityState.UNKNOWN:
            return ProcessObservation(ProcessCondition.UNKNOWN, (), eof)
        if leader.process is not None and not self._matches(leader.process):
            return ProcessObservation(ProcessCondition.MISMATCH, (), eof)
        if leader.state is IdentityState.ABSENT and not exited:
            return ProcessObservation(ProcessCondition.UNKNOWN, (), eof)
        group = self._identities.group(registration.process_group_id, deadline_ns)
        if group.state is not IdentityState.PRESENT:
            return ProcessObservation(ProcessCondition.UNKNOWN, (), eof)
        if registration.process.pid not in tuple(pid for pid, _ in group.members):
            return ProcessObservation(ProcessCondition.UNKNOWN, (), eof)
        member_pids = {pid for pid, _ in group.members}
        try:
            omitted_pending = self._watches.omitted_pending(member_pids, deadline_ns)
        except ProcessError:
            return ProcessObservation(ProcessCondition.UNKNOWN, (), eof)
        live: list[ProcessIdentity] = []
        dead: dict[int, ProcessIdentity] = {}
        unreaped = False
        for pid, member in group.members:
            if deadline_ns is not None and self._clock.monotonic_ns() >= deadline_ns:
                return ProcessObservation(ProcessCondition.UNKNOWN, (), eof)
            if member.state is IdentityState.ABSENT:
                if pid == registration.process.pid and exited:
                    dead[pid] = registration.process
                    continue
                previous = self._watches.entries.get(pid)
                if previous is not None and previous[1].exited:
                    dead[pid] = previous[0]
                    unreaped = unreaped or not previous[1].reaped
                    continue
                return ProcessObservation(ProcessCondition.UNKNOWN, (), eof)
            process = member.process
            if member.state is IdentityState.UNKNOWN or process is None:
                return ProcessObservation(ProcessCondition.UNKNOWN, (), eof)
            try:
                self._watches.validate(process, registration, deadline_ns)
            except ProcessError as error:
                return ProcessObservation(error.condition, (), eof)
            if pid != registration.process.pid:
                try:
                    self._watches.retain(process, registration, deadline_ns)
                except ProcessError as error:
                    if self._reaped_since_scan(process):
                        continue
                    return ProcessObservation(error.condition, (), eof)
            if not process.dead:
                live.append(process.identity)
            else:
                dead[pid] = process.identity
                unreaped = unreaped or pid != registration.process.pid
        if omitted_pending:
            return ProcessObservation(ProcessCondition.UNKNOWN, tuple(live), eof)
        condition = (
            ProcessCondition.SETTLED
            if exited and not live and not unreaped
            else ProcessCondition.LIVE
        )
        if condition is ProcessCondition.SETTLED and not self._confirm_dead_group(
            dead, deadline_ns
        ):
            condition = ProcessCondition.UNKNOWN
        return ProcessObservation(condition, tuple(live), eof)

    def signal(
        self, requested: signal.Signals, deadline_ns: int | None = None
    ) -> SignalResult:
        if requested not in (signal.SIGTERM, signal.SIGKILL):
            raise ValueError("only TERM and KILL are local cleanup signals")
        self.close_gate()
        if self._released:
            return SignalResult.SETTLED
        registration = self._registration
        if registration is None or registration.process_group_id == os.getpgrp():
            return SignalResult.UNKNOWN
        observation = self.observe(deadline_ns)
        if observation.condition is ProcessCondition.MISMATCH:
            return SignalResult.MISMATCH
        if observation.condition is ProcessCondition.UNKNOWN:
            return SignalResult.UNKNOWN
        if observation.settled:
            return SignalResult.SETTLED
        try:
            os.killpg(registration.process_group_id, requested)
        except (PermissionError, ProcessLookupError):
            return (
                SignalResult.SETTLED
                if self.observe(deadline_ns).settled
                else SignalResult.UNKNOWN
            )
        return SignalResult.SENT

    async def wait_exit(self, deadline_ns: int) -> None:
        if self._anchor is None:
            raise ProcessError(ProcessCondition.UNKNOWN)
        await self._anchor.wait(deadline_ns, self._clock)

    async def drain(self, deadline_ns: int) -> None:
        for capture in self._captures:
            await capture.drain(deadline_ns, self._clock)

    async def settle(self, deadline_ns: int) -> None:
        await self.wait_exit(deadline_ns)
        if self._child_probe is None:
            await self._settle_domain(deadline_ns)
        else:
            await self._settle_reapable(deadline_ns)
        await self._settle_stdio(deadline_ns)

    async def _settle_stdio(self, deadline_ns: int) -> None:
        if self._stdin is not None:
            self._stdin.close()
        if isinstance(self._stdio, GatedStdio):
            await self._stdio.settle(deadline_ns, self._clock)
        elif isinstance(self._stdio, BoundedChannel):
            self._stdio.close()
            if self._deadline_reached(deadline_ns):
                raise ChannelError(ChannelFailure.DEADLINE)

    async def release_unactivated(self, deadline_ns: int) -> int | None:
        if self._activation_attempted or self._wait_owner is None:
            raise ProcessError(ProcessCondition.UNKNOWN)
        self.close_gate()
        if self._released:
            return self.returncode
        if self.returncode is not None:
            return self._release_child()
        await self.wait_exit(deadline_ns)
        await self._settle_stdio(deadline_ns)
        await self.drain(deadline_ns)
        if self._child_watch is None:
            return self._release_child()
        try:
            while not self._deadline_reached(deadline_ns):
                self._arm_leader_watch()
                result = self._try_release_child()
                if result is not None:
                    return result
                await self._wait_for_reap_hint(deadline_ns)
        finally:
            self._close_leader_watch()
        raise ChannelError(ChannelFailure.DEADLINE)

    async def _settle_domain(self, deadline_ns: int) -> None:
        while True:
            observation = self.observe(deadline_ns)
            if observation.settled:
                return
            if observation.condition is ProcessCondition.MISMATCH:
                raise ProcessError(observation.condition)
            if self._clock.monotonic_ns() >= deadline_ns:
                raise ChannelError(ChannelFailure.DEADLINE)
            anchors = [member[1] for member in self._watches.entries.values()]
            pending = self._watches.pending()
            if self._anchor is not None:
                anchors.append(self._anchor)
                if not self._anchor.exited and not self._anchor.readiness.done():
                    pending += (self._anchor.readiness,)
            if not pending or any(anchor.unknown for anchor in anchors):
                raise ProcessError(ProcessCondition.UNKNOWN)
            await wait_member_change(pending, deadline_ns, self._clock)

    def _deadline_reached(self, deadline_ns: int) -> bool:
        return self._clock.monotonic_ns() >= deadline_ns

    def _release_wait_future(self) -> asyncio.Future[None]:
        if self._release_wake is None or self._release_wake.done():
            self._release_wake = asyncio.get_running_loop().create_future()
        return self._release_wake

    def _wake_release(self) -> None:
        wake = self._release_wake
        if wake is not None and not wake.done():
            wake.set_result(None)

    def _close_leader_watch(self) -> None:
        watch = self._leader_watch
        self._leader_watch = None
        self._watch_generation += 1
        if watch is not None:
            watch.close()

    def _retire_completed_watch(self) -> None:
        watch = self._leader_watch
        if watch is not None and watch.changed.done():
            self._close_leader_watch()

    def _arm_leader_watch(self) -> None:
        if self._child_ready or self._released or self._leader_watch is not None:
            return
        factory = self._child_watch
        process = self._process
        if factory is None or process is None:
            raise ProcessError(ProcessCondition.UNKNOWN)
        try:
            watch = factory(process.pid)
        except OSError as error:
            raise ProcessError(ProcessCondition.UNKNOWN) from error
        self._watch_generation += 1
        self._leader_watch = watch

    def _read_probe(self) -> Readiness:
        probe = self._child_probe
        registration = self._registration
        process = self._process
        if (
            probe is None
            or registration is None
            or process is None
            or not complete_identity(registration.process)
        ):
            return Readiness.UNKNOWN
        if registration.process.pid != process.pid:
            return Readiness.MISMATCH
        try:
            return probe.read(registration)
        except OSError:
            return Readiness.UNKNOWN

    def _readiness_now(self) -> Readiness:
        if self._child_ready:
            return Readiness.READY
        return self._read_probe()

    def _observe_reapability(
        self, deadline_ns: int
    ) -> tuple[Readiness, ProcessObservation]:
        if not self._child_ready:
            self._retire_completed_watch()
            self._arm_leader_watch()
        readiness = self._readiness_now()
        if readiness is Readiness.READY:
            self._child_ready = True
            self._close_leader_watch()
        return readiness, self.observe(deadline_ns)

    def observe_for_cleanup(self, deadline_ns: int) -> tuple[ProcessObservation, bool]:
        if self._child_probe is None:
            return self.observe(deadline_ns), True
        anchor = self._anchor
        if anchor is None or not anchor.exited or anchor.unknown:
            self.stop_cleanup_reap_wait()
            return self.observe(deadline_ns), False
        self._cleanup_waits_for_reap = True
        try:
            readiness, observation = self._observe_reapability(deadline_ns)
        except ProcessError:
            self.stop_cleanup_reap_wait()
            return self.observe(deadline_ns), False
        if self._deadline_reached(deadline_ns):
            return observation, False
        if not (
            readiness is Readiness.NOT_READY
            and self._reap_wait_allowed(readiness, observation)
        ):
            self.stop_cleanup_reap_wait()
        return observation, readiness is Readiness.READY

    def stop_cleanup_reap_wait(self) -> None:
        if self._cleanup_waits_for_reap:
            self._cleanup_waits_for_reap = False
            if not self._reap_waiters:
                self._close_leader_watch()

    def _domain_can_wait(self) -> bool:
        anchors = [entry[1] for entry in self._watches.entries.values()]
        pending = list(self._watches.pending())
        anchor = self._anchor
        if anchor is not None:
            anchors.append(anchor)
            if not anchor.exited and not anchor.readiness.done():
                pending.append(anchor.readiness)
        return bool(pending) and not any(item.unknown for item in anchors)

    def _reap_wait_allowed(
        self, readiness: Readiness, observation: ProcessObservation
    ) -> bool:
        anchor = self._anchor
        if anchor is None or anchor.unknown:
            return False
        if (
            readiness is Readiness.MISMATCH
            or observation.condition is ProcessCondition.MISMATCH
        ):
            return False
        if readiness is Readiness.NOT_READY:
            return observation.condition in (
                ProcessCondition.LIVE,
                ProcessCondition.SETTLED,
            )
        if readiness is not Readiness.READY or observation.settled:
            return False
        if observation.condition is ProcessCondition.LIVE:
            return True
        return self._domain_can_wait()

    def _refuse_reap_wait(
        self, readiness: Readiness, observation: ProcessObservation
    ) -> None:
        if (
            readiness is Readiness.MISMATCH
            or observation.condition is ProcessCondition.MISMATCH
        ):
            raise ProcessError(ProcessCondition.MISMATCH)
        raise ProcessError(ProcessCondition.UNKNOWN)

    async def _wait_for_reap_hint(self, deadline_ns: int) -> None:
        if self._deadline_reached(deadline_ns):
            raise ChannelError(ChannelFailure.DEADLINE)
        watched = self._leader_watch
        generation = self._watch_generation
        if (
            watched is not None
            and self._leader_watch is watched
            and watched.changed.done()
        ):
            self._close_leader_watch()
            return
        pending: list[asyncio.Future[None]] = [self._release_wait_future()]
        if watched is not None and not watched.changed.done():
            pending.append(watched.changed)
        pending.extend(self._watches.pending())
        timeout = asyncio.create_task(self._clock.sleep_until(deadline_ns))
        try:
            await asyncio.wait((*pending, timeout), return_when=asyncio.FIRST_COMPLETED)
        finally:
            await cancel_task(timeout)
        if self._deadline_reached(deadline_ns):
            raise ChannelError(ChannelFailure.DEADLINE)
        if (
            watched is not None
            and self._leader_watch is watched
            and self._watch_generation == generation
            and watched.changed.done()
        ):
            self._close_leader_watch()

    async def _settle_reapable(self, deadline_ns: int) -> None:
        self._reap_waiters += 1
        try:
            while True:
                if self._deadline_reached(deadline_ns):
                    raise ChannelError(ChannelFailure.DEADLINE)
                if self._released:
                    return
                if self._anchor is None or self._anchor.unknown:
                    raise ProcessError(ProcessCondition.UNKNOWN)
                readiness, observation = self._observe_reapability(deadline_ns)
                if self._deadline_reached(deadline_ns):
                    raise ChannelError(ChannelFailure.DEADLINE)
                if self._released:
                    return
                if self._child_ready and observation.settled:
                    self._wake_release()
                    return
                if not self._reap_wait_allowed(readiness, observation):
                    self._refuse_reap_wait(readiness, observation)
                await self._wait_for_reap_hint(deadline_ns)
        finally:
            self._reap_waiters -= 1
            if self._reap_waiters == 0 and not self._cleanup_waits_for_reap:
                self._close_leader_watch()

    def release(self, deadline_ns: int | None = None) -> int:
        return self._release(deadline_ns)

    def release_for_cleanup(self, deadline_ns: int) -> int:
        return self._release(deadline_ns, consume_before=deadline_ns)

    def _release(
        self, deadline_ns: int | None, *, consume_before: int | None = None
    ) -> int:
        if self._released:
            if self.returncode is None:
                raise ProcessError(ProcessCondition.START_FAILED)
            return self.returncode
        if self.returncode is not None:
            return self._release_child()
        if self._stdin is not None and self._stdin.fileno() != -1:
            raise ProcessError(ProcessCondition.UNKNOWN)
        if self._stdio is not None and not self._stdio.closed:
            raise ProcessError(ProcessCondition.UNKNOWN)
        observation = self.observe(deadline_ns)
        if not observation.settled or not observation.capture_eof:
            raise ProcessError(observation.condition)
        return self._release_child(consume_before)

    def _release_child(self, deadline_ns: int | None = None) -> int:
        result = self._try_release_child(deadline_ns)
        if result is None:
            raise ProcessError(ProcessCondition.UNKNOWN)
        return result

    def _try_release_child(self, deadline_ns: int | None = None) -> int | None:
        process = self._process
        anchor = self._anchor
        if process is None or anchor is None:
            raise ProcessError(ProcessCondition.UNKNOWN)
        if process.returncode is None:
            if deadline_ns is not None and self._deadline_reached(deadline_ns):
                raise ProcessError(ProcessCondition.UNKNOWN)
            pid, status = os.waitpid(process.pid, os.WNOHANG)
            if pid == 0:
                return None
            if pid != process.pid:
                raise ProcessError(ProcessCondition.UNKNOWN)
            process.returncode = os.waitstatus_to_exitcode(status)
            if self._wait_owner is not None:
                self._wait_owner.release(pid)
        anchor.close()
        self._watches.dispose()
        self.close_gate()
        for capture in self._captures:
            capture.close()
        self._released = True
        self._close_leader_watch()
        self._wake_release()
        return process.returncode


def start_gated(
    launch: ProcessLaunch,
    operation_id: OperationId,
    cwd_descriptor: int,
    acquisition_deadline_ns: int,
    clock: Clock,
    identities: IdentityReader | None = None,
    *,
    max_members: int = 65536,
    child_probe: DirectChildProbe | None = None,
    child_watch: Callable[[int], ChildWatch] | None = None,
    native_reap_wait: bool = True,
    stdio_limit: int | None = None,
    raw_stdio: bool = False,
    separate_stdin: bool = False,
    stdout_sink: Callable[[bytes], None] | None = None,
    stderr_sink: Callable[[bytes], None] | None = None,
    wait_owner: DirectWaitOwner | None = None,
    supervisor: SupervisorDescriptors | None = None,
) -> GatedProcess:
    validated_operation = TypeAdapter(OperationId).validate_python(operation_id)
    if (
        not isinstance(cast(object, acquisition_deadline_ns), int)
        or isinstance(acquisition_deadline_ns, bool)
        or acquisition_deadline_ns < 0
    ):
        raise ValueError("acquisition deadline is a nonnegative integer instant")
    if stdio_limit is not None and (
        type(stdio_limit) is not int or stdio_limit < 1 or launch.stdout is not None
    ):
        raise ProcessError(ProcessCondition.START_FAILED)
    if separate_stdin and stdio_limit is None:
        raise ProcessError(ProcessCondition.START_FAILED)
    if raw_stdio and (stdio_limit is not None or launch.stdout is not None):
        raise ProcessError(ProcessCondition.START_FAILED)
    if (stdout_sink is not None and launch.stdout is not ProcessOutput.CAPTURE) or (
        stderr_sink is not None and launch.stderr is not ProcessOutput.CAPTURE
    ):
        raise ProcessError(ProcessCondition.START_FAILED)
    if native_reap_wait and child_probe is None and child_watch is None:
        child_probe, child_watch = native_direct_child_wait()
    owner = GatedProcess(
        launch,
        validated_operation,
        acquisition_deadline_ns,
        clock,
        identities if identities is not None else NativeIdentityReader(clock=clock),
        cwd_descriptor,
        max_members=max_members,
        child_probe=child_probe,
        child_watch=child_watch,
        stdio_limit=stdio_limit,
        raw_stdio=raw_stdio,
        separate_stdin=separate_stdin,
        stdout_sink=stdout_sink,
        stderr_sink=stderr_sink,
        wait_owner=wait_owner,
        supervisor=supervisor,
    )
    return owner
