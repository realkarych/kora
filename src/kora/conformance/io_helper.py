import array
import asyncio
import fcntl
import os
import re
import signal
import socket
import stat
import subprocess
import sys
from collections.abc import Iterator
from contextlib import ExitStack
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, BinaryIO, Literal, Protocol

from pydantic import Field, StrictBool, StrictInt, TypeAdapter, ValidationError

from kora.conformance.journal import (
    STAGED_HEADER_BYTES,
    STAGED_MAGIC,
    JournalSnapshot,
    StagedRecoveryHeader,
    saved_digest,
    scope_digest,
)
from kora.protocols.boundary import BoundaryModel
from kora.protocols.identity_records import ProcessIdentity
from kora.protocols.lifetime_records import (
    InvocationId,
    LifetimeReason,
    LocalRuntimeBinding,
    ResourceId,
    Revision,
)
from kora.protocols.time import Clock, SystemClock
from kora.runner.channels import (
    BoundedChannel,
    ChannelError,
    DescriptorReadiness,
    wait_future,
)
from kora.runner.child_wait import ChildWatch as ChildWatch
from kora.runner.child_wait import KernelChildWatch
from kora.runner.filesystem import (
    DirectoryAnchor,
    DirectoryIdentity,
    FileIdentity,
    FilesystemError,
    create_directory,
    file_identity,
    identity_of,
    open_directory_component,
    open_directory_components,
    open_private_file,
    remove_directory,
    verify_private,
)
from kora.runner.identity import IdentityState, NativeIdentityReader, complete_identity

if TYPE_CHECKING:
    from kora.conformance.diagnostics import FinalRemovalObservation


class BootstrapMutation(BoundaryModel):
    action: Literal["bootstrap"] = "bootstrap"
    invocation_id: InvocationId
    journal: JournalSnapshot
    capacity: Annotated[StrictInt, Field(gt=0, le=32)]


class RecoverMutation(BoundaryModel):
    action: Literal["recover"] = "recover"
    invocation_id: InvocationId
    owner: ProcessIdentity
    expected_root: DirectoryIdentity | None = None
    cutoff: Annotated[StrictInt, Field(gt=0)] | None = None


class PublishMutation(BoundaryModel):
    action: Literal["publish"] = "publish"
    directory: DirectoryIdentity
    revision: Revision
    journal: JournalSnapshot


class CreateTreeMutation(BoundaryModel):
    action: Literal["create_tree"] = "create_tree"
    directory: DirectoryIdentity
    name: InvocationId


class OpenTreeMutation(BoundaryModel):
    action: Literal["open_tree"] = "open_tree"
    directory: DirectoryIdentity
    target: DirectoryIdentity


class RemoveTreeMutation(BoundaryModel):
    action: Literal["remove_tree"] = "remove_tree"
    directory: DirectoryIdentity
    target: DirectoryIdentity


class FenceRuntimeMutation(BoundaryModel):
    action: Literal["fence_runtime"] = "fence_runtime"
    directory: DirectoryIdentity
    registry: DirectoryIdentity
    binding: LocalRuntimeBinding
    runner: ProcessIdentity
    retirement_id: ResourceId


class CreateListenersMutation(BoundaryModel):
    action: Literal["create_listeners"] = "create_listeners"
    directory: DirectoryIdentity


Mutation = Annotated[
    BootstrapMutation
    | RecoverMutation
    | PublishMutation
    | CreateTreeMutation
    | OpenTreeMutation
    | RemoveTreeMutation
    | FenceRuntimeMutation
    | CreateListenersMutation,
    Field(discriminator="action"),
]
MUTATION: TypeAdapter[Mutation] = TypeAdapter(Mutation)


class MutationResult(BoundaryModel):
    reason: LifetimeReason
    directory: DirectoryIdentity | None = None
    root: DirectoryIdentity | None = None
    descriptor_count: Annotated[StrictInt, Field(ge=0, le=3)] = 0
    journal: JournalSnapshot | None = None
    staged_refused: StrictBool = Field(
        default=False, exclude_if=lambda value: not value
    )


class HelperError(Exception):
    def __init__(self, reason: LifetimeReason) -> None:
        self.reason = reason
        super().__init__(reason.value)


class StagedRecoveryRefused(HelperError):
    pass


class ChildReaper(Protocol):
    def reap(self, pid: int) -> int | None: ...

    def watch(self, pid: int) -> ChildWatch: ...


DESCRIPTORS_READY = b"descriptors_ready"
STAGED_CHECKING = b"staged_checking"
STAGED_VERIFIED = b"staged_verified"
RECOVERY_PATH_FIRST = b"recovery_path_first"
RECOVERY_PATH_NEXT = b"recovery_path_next"
RECOVERY_BODY = b"recovery_body"
RECOVERY_REQUEST_BYTES = 4096
RECOVERY_COMPONENT_BYTES = 255 * 4
MAX_EARLY_REPLY_BYTES = 512


class KernelChildReaper:
    def reap(self, pid: int) -> int | None:
        reaped, status = os.waitpid(pid, os.WNOHANG)
        return os.waitstatus_to_exitcode(status) if reaped == pid else None

    def watch(self, pid: int) -> ChildWatch:
        return KernelChildWatch(pid)


class IOHelper:
    def __init__(
        self,
        process: subprocess.Popen[bytes],
        endpoint: socket.socket,
        clock: Clock,
        reaper: ChildReaper | None = None,
        recovery_path: tuple[bytes, bytes] | None = None,
    ) -> None:
        from kora.runner.processes import ExitAnchor

        self.process = process
        self.anchor = ExitAnchor(process.pid)
        self.channel = BoundedChannel(endpoint, clock)
        self.endpoint = endpoint
        self.clock = clock
        self.reaper = reaper if reaper is not None else KernelChildReaper()
        self._reap_watch: ChildWatch | None = None
        self.identities = NativeIdentityReader(clock=clock)
        observed = self.identities.read(process.pid)
        self.identity: ProcessIdentity | None = (
            observed.process.identity
            if observed.state is IdentityState.PRESENT and observed.process is not None
            else None
        )
        self.closed = False
        self.descriptors: tuple[int, ...] = ()
        self.result: MutationResult | None = None
        self.final_removal: FinalRemovalObservation | None = None
        self.recovery_path = recovery_path

    async def execute(self, mutation: Mutation, deadline_ns: int) -> MutationResult:
        await self.channel.write_record(MUTATION.dump_json(mutation), deadline_ns)
        payload = (
            await self._recovery_reply(deadline_ns)
            if isinstance(mutation, RecoverMutation)
            else await self.channel.read_record(deadline_ns, 1048576)
        )
        result = MutationResult.model_validate_json(payload)
        if (
            self.final_removal is not None
            and not result.descriptor_count
            and result.directory is None
            and result.root is None
            and result.journal is None
        ):
            self.final_removal.record_reply(result.reason)
        if result.descriptor_count:
            await self.channel.write_frame(DESCRIPTORS_READY, deadline_ns)
            await self.receive_descriptors(result.descriptor_count, deadline_ns)
            if isinstance(mutation, CreateListenersMutation):
                await self.channel.write_frame(b"listeners_received", deadline_ns)
        if isinstance(mutation, RecoverMutation) and result.staged_refused:
            try:
                await self.reap(deadline_ns)
            except ChannelError as error:
                raise StagedRecoveryRefused(result.reason) from error
            raise StagedRecoveryRefused(result.reason)
        await self.reap(deadline_ns)
        if self.process.returncode != 0:
            raise HelperError(LifetimeReason.JOURNAL_UNAVAILABLE)
        if result.reason is not LifetimeReason.COMPLETE:
            raise HelperError(result.reason)
        self.result = result
        return result

    async def _recovery_reply(self, deadline: int) -> bytes:
        location = self.recovery_path
        components: Iterator[bytes] = iter(())
        checking = False
        capacity = 1048576 if location is None else MAX_EARLY_REPLY_BYTES
        try:
            while True:
                payload = await self.channel.read_record(deadline, capacity)
                if payload == STAGED_CHECKING:
                    checking = True
                    capacity = MAX_EARLY_REPLY_BYTES
                elif checking and payload == STAGED_VERIFIED:
                    await self.channel.write_frame(STAGED_VERIFIED, deadline)
                    checking = False
                    if location is None:
                        break
                elif location is not None and payload == RECOVERY_PATH_FIRST:
                    components = recovery_components(*location)
                    await self.channel.write_frame(next(components, b""), deadline)
                elif location is not None and payload == RECOVERY_PATH_NEXT:
                    await self.channel.write_frame(next(components, b""), deadline)
                elif location is not None and payload == RECOVERY_BODY:
                    break
                else:
                    return payload
        except ChannelError as error:
            if checking:
                raise StagedRecoveryRefused(LifetimeReason.EFFECT_UNSETTLED) from error
            raise
        return await self.channel.read_record(deadline, 1048576)

    async def receive_descriptors(self, count: int, deadline_ns: int) -> None:
        while True:
            try:
                payload, messages, flags, _ = self.endpoint.recvmsg(
                    1, socket.CMSG_SPACE(count * array.array("i").itemsize)
                )
            except BlockingIOError:
                readiness = DescriptorReadiness(self.endpoint.fileno(), writing=False)
                try:
                    await wait_future(readiness.ready, deadline_ns, self.clock)
                finally:
                    readiness.close()
                continue
            received: list[int] = []
            for level, kind, values in messages:
                if level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS:
                    descriptors = array.array("i")
                    descriptors.frombytes(values)
                    received.extend(descriptors)
            self.descriptors = tuple(received)
            for descriptor in received:
                os.set_inheritable(descriptor, False)
            if payload != b"d" or flags & socket.MSG_CTRUNC or len(received) != count:
                raise HelperError(LifetimeReason.JOURNAL_UNAVAILABLE)
            return

    def signal(self, requested: signal.Signals, deadline_ns: int | None = None) -> bool:
        if requested not in (signal.SIGTERM, signal.SIGKILL):
            raise ValueError("fixed helper signal required")
        if self.anchor.exited:
            return True
        if deadline_ns is not None and self.clock.monotonic_ns() >= deadline_ns:
            return False
        observation = self.identities.read(self.process.pid)
        if (
            (deadline_ns is not None and self.clock.monotonic_ns() >= deadline_ns)
            or self.identity is None
            or not complete_identity(self.identity)
            or observation.state is not IdentityState.PRESENT
            or observation.process is None
            or observation.process.identity != self.identity
        ):
            return False
        try:
            os.kill(self.process.pid, requested)
        except ProcessLookupError:
            return self.anchor.exited
        if self.final_removal is not None:
            self.final_removal.owner_signal_sent = True
        return True

    async def settle(self, deadline_ns: int) -> bool:
        from kora.runner.processes import ProcessError

        try:
            await self.reap(deadline_ns)
        except (ChannelError, ProcessError):
            return False
        return True

    async def reap(self, deadline_ns: int) -> None:
        await self.anchor.wait(deadline_ns, self.clock)
        while (change := self.reap_change()) is not None:
            await wait_future(change, deadline_ns, self.clock)

    def reap_change(self) -> asyncio.Future[None] | None:
        while not self.release():
            watch = self._reap_watch
            if watch is None or watch.changed.done():
                if watch is not None:
                    watch.close()
                watch = self.reaper.watch(self.process.pid)
                self._reap_watch = watch
            if self.release():
                return None
            if not watch.changed.done():
                return watch.changed
        return None

    def release(self) -> bool:
        if self.closed:
            return True
        if not self.anchor.exited or self.anchor.unknown:
            return False
        returncode = self.reaper.reap(self.process.pid)
        if returncode is None:
            return False
        self.process.returncode = returncode
        if self.final_removal is not None:
            self.final_removal.record_reap(returncode)
        if self._reap_watch is not None:
            self._reap_watch.close()
            self._reap_watch = None
        self.channel.close()
        self.anchor.close()
        self.closed = True
        return True

    def take_descriptors(self) -> tuple[int, ...]:
        descriptors = self.descriptors
        self.descriptors = ()
        return descriptors


class IOHelperLauncher(Protocol):
    def start(self, descriptors: tuple[int, ...], clock: Clock) -> IOHelper: ...


class InstalledIOHelperLauncher:
    def __init__(
        self,
        *,
        home: Path | None = None,
        state_home: Path | None = None,
        reaper: ChildReaper | None = None,
    ) -> None:
        self.reaper = reaper if reaper is not None else KernelChildReaper()
        self.home = os.fsencode(home) if home is not None else os.environb[b"HOME"]
        self.state_home = (
            os.fsencode(state_home)
            if state_home is not None
            else os.environb.get(b"XDG_STATE_HOME", b"")
        )

    def start(
        self, descriptors: tuple[int, ...], clock: Clock, *, recovery: bool = False
    ) -> IOHelper:
        parent, child = socket.socketpair()
        environment = {
            b"KORA_IO_CONTROL_FD": str(child.fileno()).encode(),
            b"KORA_IO_DESCRIPTORS": b",".join(
                str(value).encode() for value in descriptors
            ),
        }
        if not recovery:
            environment.update({b"HOME": self.home, b"XDG_STATE_HOME": self.state_home})
        try:
            process = subprocess.Popen(
                [sys.executable, "-I", "-m", "kora.conformance.io_helper"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=environment,
                close_fds=True,
                pass_fds=(child.fileno(), *descriptors),
                process_group=0,
            )
        except OSError:
            parent.close()
            raise
        finally:
            child.close()
        location = (self.home, self.state_home) if recovery else None
        return IOHelper(process, parent, clock, self.reaper, location)


def state_location(home: bytes, configured: bytes) -> tuple[bytes, tuple[bytes, ...]]:
    if not home.startswith(b"/"):
        raise FilesystemError("absolute_home_required")
    if sys.platform == "darwin":
        return home, (b"Library", b"Application Support", b"kora", b"conformance")
    if sys.platform == "linux":
        if configured and not configured.startswith(b"/"):
            raise FilesystemError("absolute_state_root_required")
        if configured:
            return configured, (b"kora", b"conformance")
        return home, (b".local", b"state", b"kora", b"conformance")
    raise FilesystemError("unsupported_platform")


def state_directory() -> Path:
    base, suffix = state_location(
        os.environb[b"HOME"], os.environb.get(b"XDG_STATE_HOME", b"")
    )
    return Path(os.fsdecode(base)).joinpath(*(os.fsdecode(part) for part in suffix))


def recovery_components(home: bytes, state_home: bytes) -> Iterator[bytes]:
    try:
        base, suffix = state_location(home, state_home)
    except FilesystemError:
        yield b".."
        return
    for part in re.finditer(rb"[^/]+", base):
        first, last = part.span()
        if last - first > RECOVERY_COMPONENT_BYTES or (
            last - first == 2 and base.startswith(b"..", first, last)
        ):
            yield b".."
            return
    for part in re.finditer(rb"[^/]+", base):
        if part[0] != b".":
            yield part[0]
    yield from suffix


async def receive_recovery_root(
    channel: BoundedChannel, deadline: int, *, retain: bool
) -> DirectoryAnchor:
    async def receive(request: bytes) -> bytes:
        await channel.write_record(request, deadline)
        return await channel.read_frame(deadline, RECOVERY_COMPONENT_BYTES)

    component = await receive(RECOVERY_PATH_FIRST)
    if not component or component == b"..":
        raise FilesystemError("absolute_directory_required")
    descriptor = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    ancestors: list[DirectoryIdentity] = []
    acquired = False
    try:
        while component:
            if component in (b".", b"..") or b"/" in component or b"\x00" in component:
                raise FilesystemError("invalid_relative_name")
            name = os.fsdecode(component)
            following = open_directory_component(descriptor, name)
            os.close(descriptor)
            descriptor = following
            if retain:
                ancestors.append(identity_of(descriptor, name))
            component = await receive(RECOVERY_PATH_NEXT)
        verify_private(descriptor, directory=True)
        root = DirectoryAnchor(
            descriptor, identity_of(descriptor, "conformance"), tuple(ancestors)
        )
        acquired = True
        return root
    finally:
        if not acquired:
            os.close(descriptor)


async def recovery_root(
    channel: BoundedChannel, deadline: int, *, retain: bool
) -> DirectoryAnchor:
    if b"HOME" not in os.environb:
        return await receive_recovery_root(channel, deadline, retain=retain)
    path = state_directory()
    if not path.is_absolute() or ".." in path.parts:
        raise FilesystemError("absolute_directory_required")
    descriptor, ancestors = open_directory_components(path.parts[1:], retain=retain)
    try:
        verify_private(descriptor, directory=True)
        return DirectoryAnchor(
            descriptor, identity_of(descriptor, path.name), ancestors
        )
    except (OSError, FilesystemError):
        os.close(descriptor)
        raise


def establish_state_root() -> DirectoryAnchor:
    path = state_directory()
    descriptor = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    ancestors: list[DirectoryIdentity] = []
    try:
        for component in path.parts[1:]:
            try:
                following = os.open(
                    component,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                    dir_fd=descriptor,
                )
            except FileNotFoundError:
                os.mkdir(component, 0o700, dir_fd=descriptor)
                os.fsync(descriptor)
                following = os.open(
                    component,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                    dir_fd=descriptor,
                )
            os.close(descriptor)
            descriptor = following
            metadata = os.fstat(descriptor)
            if metadata.st_uid not in (0, os.getuid()):
                raise FilesystemError("foreign_ancestor")
            ancestors.append(identity_of(descriptor, component))
        verify_private(descriptor, directory=True)
        return DirectoryAnchor(
            descriptor, identity_of(descriptor, path.name), tuple(ancestors)
        )
    except (OSError, FilesystemError):
        os.close(descriptor)
        raise


def open_claim(directory: DirectoryAnchor, name: str) -> int:
    descriptor = open_private_file(directory, name, os.O_RDWR | os.O_CREAT)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return descriptor
    except OSError:
        os.close(descriptor)
        raise


def publish(directory: DirectoryAnchor, journal: JournalSnapshot) -> None:
    directory.verify()
    observed = NativeIdentityReader().read(os.getpid())
    if observed.process is None or not complete_identity(observed.process.identity):
        raise HelperError(LifetimeReason.IDENTITY_UNKNOWN)
    journal = JournalSnapshot.model_validate(
        {**journal.model_dump(), **{"helpers": (observed.process.identity,)}}
    )
    header = journal.header_bytes()
    if len(header) > STAGED_HEADER_BYTES:
        raise HelperError(LifetimeReason.CAPACITY_EXCEEDED)
    prefix = (
        STAGED_MAGIC + len(header).to_bytes(2, "big") + sha256(header).digest()
        if header
        else b""
    )
    encoded = journal.model_dump_json().encode("utf-8")
    if len(prefix) + len(header) + len(encoded) > 1048576:
        raise HelperError(LifetimeReason.CAPACITY_EXCEEDED)
    descriptor = os.open(
        "next",
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
        0o600,
        dir_fd=directory.descriptor,
    )
    try:
        for block in (prefix, header, encoded):
            remaining = memoryview(block)
            while remaining:
                written = os.write(descriptor, remaining)
                if written == 0:
                    raise HelperError(LifetimeReason.JOURNAL_UNAVAILABLE)
                remaining = remaining[written:]
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    os.replace(
        "next",
        "journal",
        src_dir_fd=directory.descriptor,
        dst_dir_fd=directory.descriptor,
    )
    os.fsync(directory.descriptor)


def bootstrap(mutation: BootstrapMutation) -> tuple[MutationResult, tuple[int, ...]]:
    if mutation.invocation_id != mutation.journal.invocation_id:
        raise HelperError(LifetimeReason.JOURNAL_UNAVAILABLE)
    root = establish_state_root()
    admission = open_claim(root, ".admission")
    try:
        count = 0
        with os.scandir(root.descriptor) as entries:
            for entry in entries:
                if entry.name == ".admission":
                    continue
                count += 1
                if count >= mutation.capacity:
                    raise HelperError(LifetimeReason.CAPACITY_EXCEEDED)
        invocation = create_directory(root, mutation.invocation_id)
        claim = open_claim(invocation, "claim")
        snapshot = JournalSnapshot.model_validate(
            {
                **mutation.journal.model_dump(),
                **{
                    "root": root.identity,
                    "directory": invocation.identity,
                    "ancestors": root.ancestors,
                    "claim": file_identity(claim, "claim"),
                },
            }
        )
        publish(invocation, snapshot)
        snapshot = read_journal(invocation)
        result = MutationResult(
            reason=LifetimeReason.COMPLETE,
            directory=invocation.identity,
            root=root.identity,
            descriptor_count=3,
            journal=snapshot,
        )
        return result, (root.descriptor, invocation.descriptor, claim)
    finally:
        os.close(admission)


def discard_recovery_staging(directory: DirectoryAnchor) -> None:
    directory.verify()
    try:
        descriptor = os.open(
            "next",
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
            dir_fd=directory.descriptor,
        )
    except FileNotFoundError:
        return
    try:
        expected = file_identity(descriptor, "next")
        directory.verify()
        current = os.stat("next", dir_fd=directory.descriptor, follow_symlinks=False)
        if (
            not stat.S_ISREG(current.st_mode)
            or current.st_dev != expected.device
            or current.st_ino != expected.inode
            or current.st_uid != expected.owner_uid
            or stat.S_IMODE(current.st_mode) != 0o600
            or current.st_nlink != 1
        ):
            raise HelperError(LifetimeReason.IDENTITY_MISMATCH)
        verify_private(descriptor, directory=False)
        os.unlink("next", dir_fd=directory.descriptor)
        os.fsync(directory.descriptor)
    finally:
        os.close(descriptor)


async def recover(
    mutation: RecoverMutation, channel: BoundedChannel, deadline: int
) -> tuple[MutationResult, tuple[int, ...]]:
    cutoff = min(deadline, mutation.cutoff or deadline)
    with ExitStack() as resources:
        probe = await recovery_root(channel, cutoff, retain=False)
        resources.callback(probe.close)
        if (
            mutation.expected_root is not None
            and probe.identity != mutation.expected_root
        ):
            raise HelperError(LifetimeReason.IDENTITY_MISMATCH)
        invocation_fd = os.open(
            mutation.invocation_id,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
            dir_fd=probe.descriptor,
        )
        resources.callback(os.close, invocation_fd)
        invocation = DirectoryAnchor(
            invocation_fd, identity_of(invocation_fd, mutation.invocation_id)
        )
        claim = os.open(
            "claim", os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=invocation_fd
        )
        try:
            verify_private(claim, directory=False)
            fcntl.flock(claim, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (OSError, FilesystemError):
            os.close(claim)
            raise
        identity = file_identity(claim, "claim")
        with journal_stream(invocation) as stream:
            try:
                header = read_staged_header(stream)
                if header is not None:
                    await channel.write_record(STAGED_CHECKING, cutoff)
                    staged_preflight(header, invocation, identity, mutation)
                    await channel.write_record(STAGED_VERIFIED, cutoff)
                    if (
                        await channel.read_frame(cutoff, len(STAGED_VERIFIED))
                        != STAGED_VERIFIED
                    ):
                        raise StagedRecoveryRefused(LifetimeReason.EFFECT_UNSETTLED)
                    staged_cutoff(mutation, SystemClock())
            except (ChannelError, StagedRecoveryRefused) as refused:
                reason = (
                    refused.reason
                    if isinstance(refused, StagedRecoveryRefused)
                    else LifetimeReason.EFFECT_UNSETTLED
                )
                return MutationResult(reason=reason, staged_refused=True), ()
            snapshot = journal_body(stream, header)
        root = await recovery_root(channel, cutoff, retain=True)
        resources.callback(root.close)
        if root.identity != probe.identity:
            raise HelperError(LifetimeReason.IDENTITY_MISMATCH)
        probe.close()
        result = takeover(snapshot, root, invocation, identity, mutation)
        resources.pop_all()
        return result, (root.descriptor, invocation_fd, claim)


def takeover(
    snapshot: JournalSnapshot,
    root: DirectoryAnchor,
    invocation: DirectoryAnchor,
    claim: FileIdentity,
    mutation: RecoverMutation,
) -> MutationResult:
    if (
        snapshot.invocation_id != mutation.invocation_id
        or snapshot.directory != invocation.identity
        or snapshot.root != root.identity
        or snapshot.ancestors != root.ancestors
        or snapshot.claim != claim
    ):
        raise HelperError(LifetimeReason.IDENTITY_MISMATCH)
    identities = NativeIdentityReader()
    current = identities.read(os.getpid())
    if (
        current.state is not IdentityState.PRESENT
        or current.process is None
        or not complete_identity(current.process.identity)
    ):
        raise HelperError(LifetimeReason.IDENTITY_UNKNOWN)
    scope = current.process.identity
    for identity in (snapshot.owner, *snapshot.helpers):
        if not complete_identity(identity):
            raise HelperError(LifetimeReason.IDENTITY_UNKNOWN)
        if (
            identity.host_id != scope.host_id
            or identity.boot_id != scope.boot_id
            or identity.pid_namespace != scope.pid_namespace
        ):
            raise HelperError(LifetimeReason.IDENTITY_MISMATCH)
        observed = identities.read(identity.pid)
        if observed.state is IdentityState.UNKNOWN:
            raise HelperError(LifetimeReason.IDENTITY_UNKNOWN)
        if observed.process is not None:
            if observed.process.identity != identity:
                raise HelperError(LifetimeReason.IDENTITY_MISMATCH)
            if not observed.process.dead:
                raise HelperError(LifetimeReason.OWNER_BUSY)
    if snapshot.pending_effects:
        raise HelperError(LifetimeReason.EFFECT_UNSETTLED)
    if snapshot.generation >= 2**64 - 1 or snapshot.revision >= 2**64 - 1:
        raise HelperError(LifetimeReason.JOURNAL_UNAVAILABLE)
    if snapshot.staged is not None:
        staged_cutoff(mutation, SystemClock())
    discard_recovery_staging(invocation)
    snapshot = JournalSnapshot.model_validate(
        {
            **snapshot.model_dump(),
            **{
                "owner": mutation.owner,
                "generation": snapshot.generation + 1,
                "revision": snapshot.revision + 1,
                "admission_open": False,
            },
        }
    )
    if snapshot.staged is not None:
        staged_cutoff(mutation, SystemClock())
    publish(invocation, snapshot)
    snapshot = read_journal(invocation)
    return MutationResult(
        reason=LifetimeReason.COMPLETE,
        directory=invocation.identity,
        root=root.identity,
        descriptor_count=3,
        journal=snapshot,
    )


def staged_preflight(
    header: StagedRecoveryHeader,
    directory: DirectoryAnchor,
    claim: FileIdentity,
    mutation: RecoverMutation,
) -> None:
    clock = SystemClock()
    staged_cutoff(mutation, clock)
    if (
        header.invocation != bytes.fromhex(mutation.invocation_id)
        or header.directory != saved_digest(directory.identity)
        or header.claim != saved_digest(claim)
    ):
        raise StagedRecoveryRefused(LifetimeReason.IDENTITY_MISMATCH)
    if header.pending:
        raise StagedRecoveryRefused(LifetimeReason.EFFECT_UNSETTLED)
    reader = NativeIdentityReader(clock=clock)
    current = reader.read(os.getpid()).process
    if current is None or not complete_identity(current.identity):
        raise StagedRecoveryRefused(LifetimeReason.IDENTITY_UNKNOWN)
    if header.scope != scope_digest(current.identity):
        raise StagedRecoveryRefused(LifetimeReason.IDENTITY_MISMATCH)
    for pid, digest in header.owners:
        staged_cutoff(mutation, clock)
        observed = reader.read(pid)
        if observed.state is IdentityState.ABSENT:
            continue
        process = observed.process
        if process is None or saved_digest(process.identity) != digest:
            raise StagedRecoveryRefused(LifetimeReason.IDENTITY_UNKNOWN)
        if not process.dead:
            raise StagedRecoveryRefused(LifetimeReason.OWNER_BUSY)
    staged_cutoff(mutation, clock)


def staged_cutoff(mutation: RecoverMutation, clock: Clock) -> None:
    if mutation.cutoff is None or clock.monotonic_ns() >= mutation.cutoff:
        raise StagedRecoveryRefused(LifetimeReason.EFFECT_UNSETTLED)


def fence_runtime(directory: DirectoryAnchor, mutation: FenceRuntimeMutation) -> None:
    from kora.runner.registry import (
        Completed,
        Entry,
        LockOutcome,
        Registry,
        Running,
        Starting,
        Transition,
        Unsubmitted,
        bind_workspace,
        read_domain,
        retire_cell,
    )

    binding = mutation.binding
    domain = read_domain(directory)
    if (
        directory.identity.name != binding.state_root_resource_id
        or mutation.registry.name != "registry"
        or domain is None
        or domain.execution_domain_id != binding.execution_domain_id
    ):
        raise HelperError(LifetimeReason.IDENTITY_MISMATCH)
    registry = Registry(
        directory.open_child(mutation.registry),
        domain.execution_domain_id,
        lambda: os.urandom(16).hex(),
    )
    key = registry.key(binding.attempt_id)

    def fence(entry: Entry | None) -> Transition:
        if entry is None or isinstance(entry, Unsubmitted) and entry.deadline is None:
            return bind_workspace(entry, None, expired=True)
        if isinstance(entry, Starting) and (entry.nonce, entry.request_digest) == (
            binding.launch_nonce,
            binding.request_digest,
        ):
            return retire_cell(entry, key, mutation.retirement_id, SystemClock().now())
        if (
            isinstance(entry, Running | Completed)
            and entry.runner == mutation.runner
            and entry.request_digest == binding.request_digest
        ):
            return Transition()
        raise HelperError(LifetimeReason.IDENTITY_MISMATCH)

    try:
        result = registry.try_transition(key, fence)
        if isinstance(result, LockOutcome):
            raise HelperError(LifetimeReason.EFFECT_UNSETTLED)
        if result.transition.refusal not in (None, "deadline_expired"):
            raise HelperError(LifetimeReason.EFFECT_UNSETTLED)
    finally:
        registry.directory.close()


async def mutate(
    mutation: Mutation,
    descriptors: tuple[int, ...],
    channel: BoundedChannel,
    deadline: int,
) -> tuple[MutationResult, tuple[int, ...]]:
    if isinstance(mutation, RecoverMutation):
        if descriptors:
            raise HelperError(LifetimeReason.JOURNAL_UNAVAILABLE)
        return await recover(mutation, channel, deadline)
    if isinstance(mutation, BootstrapMutation):
        if descriptors:
            raise HelperError(LifetimeReason.JOURNAL_UNAVAILABLE)
        return bootstrap(mutation)
    if len(descriptors) != 2:
        raise HelperError(LifetimeReason.JOURNAL_UNAVAILABLE)
    directory = DirectoryAnchor(descriptors[0], mutation.directory)
    directory.verify()
    verify_private(descriptors[1], directory=False)
    fcntl.flock(descriptors[1], fcntl.LOCK_EX | fcntl.LOCK_NB)
    if isinstance(mutation, PublishMutation):
        previous = read_journal(directory)
        if (
            mutation.revision != mutation.journal.revision
            or mutation.journal.revision <= previous.revision
            or mutation.journal.owner != previous.owner
            or mutation.journal.generation != previous.generation
            or mutation.journal.invocation_id != previous.invocation_id
            or mutation.journal.directory != previous.directory
            or mutation.journal.root != previous.root
            or mutation.journal.ancestors != previous.ancestors
            or mutation.journal.claim != previous.claim
        ):
            raise HelperError(LifetimeReason.JOURNAL_UNAVAILABLE)
        publish(directory, mutation.journal)
        return MutationResult(
            reason=LifetimeReason.COMPLETE, journal=read_journal(directory)
        ), ()
    if isinstance(mutation, CreateTreeMutation):
        child = create_directory(directory, mutation.name)
        return MutationResult(
            reason=LifetimeReason.COMPLETE,
            directory=child.identity,
            descriptor_count=1,
        ), (child.descriptor,)
    if isinstance(mutation, OpenTreeMutation):
        child = directory.open_child(mutation.target)
        return MutationResult(
            reason=LifetimeReason.COMPLETE,
            directory=child.identity,
            descriptor_count=1,
        ), (child.descriptor,)
    if isinstance(mutation, FenceRuntimeMutation):
        from kora.protocols.errors import KoraProtocolError

        try:
            fence_runtime(directory, mutation)
        except KoraProtocolError as error:
            raise HelperError(LifetimeReason.JOURNAL_UNAVAILABLE) from error
        return MutationResult(reason=LifetimeReason.COMPLETE), ()
    if isinstance(mutation, CreateListenersMutation):
        os.fchdir(directory.descriptor)
        with ExitStack() as resources:
            listeners: list[socket.socket] = []
            for name in ("r", "e", "l"):
                listener = resources.enter_context(
                    socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                )
                listener.bind(name)
                listener.listen(1)
                listeners.append(listener)
            return MutationResult(
                reason=LifetimeReason.COMPLETE,
                descriptor_count=3,
            ), tuple(listener.detach() for listener in listeners)
    remove_directory(directory, mutation.target)
    return MutationResult(reason=LifetimeReason.COMPLETE), ()


async def respond_mutation(
    endpoint: socket.socket,
    channel: BoundedChannel,
    mutation: Mutation,
    descriptors: tuple[int, ...],
    deadline: int,
) -> None:
    returned: tuple[int, ...] = ()
    try:
        try:
            result, returned = await mutate(mutation, descriptors, channel, deadline)
        except BlockingIOError:
            result = MutationResult(reason=LifetimeReason.OWNER_BUSY)
        except StagedRecoveryRefused as error:
            result = MutationResult(reason=error.reason, staged_refused=True)
        except HelperError as error:
            result = MutationResult(reason=error.reason)
        except (OSError, FilesystemError, ValidationError):
            result = MutationResult(reason=LifetimeReason.JOURNAL_UNAVAILABLE)
        if (
            isinstance(mutation, RecoverMutation)
            and b"HOME" not in os.environb
            and result.journal is not None
        ):
            await channel.write_record(RECOVERY_BODY, deadline)
        await channel.write_record(result.model_dump_json().encode(), deadline)
        if result.descriptor_count:
            if await channel.read_frame(deadline, 32) != DESCRIPTORS_READY:
                raise HelperError(LifetimeReason.JOURNAL_UNAVAILABLE)
            endpoint.setblocking(True)
            endpoint.sendmsg(
                [b"d"],
                [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array.array("i", returned))],
            )
            if isinstance(mutation, CreateListenersMutation):
                endpoint.setblocking(False)
                if await channel.read_frame(deadline, 32) != b"listeners_received":
                    raise HelperError(LifetimeReason.JOURNAL_UNAVAILABLE)
    finally:
        releasable = (
            returned[:-1]
            if isinstance(mutation, (BootstrapMutation, RecoverMutation))
            else returned
        )
        for descriptor in releasable:
            os.close(descriptor)


async def serve_mutation(endpoint: socket.socket, descriptors: tuple[int, ...]) -> None:
    clock = SystemClock()
    deadline = clock.monotonic_ns() + 30_000_000_000
    channel = BoundedChannel(endpoint, clock)
    try:
        recovery = b"HOME" not in os.environb
        capacity = RECOVERY_REQUEST_BYTES if recovery else 1048576
        mutation = MUTATION.validate_json(await channel.read_record(deadline, capacity))
        if recovery and not isinstance(mutation, RecoverMutation):
            raise FilesystemError("recovery_request_required")
        await respond_mutation(endpoint, channel, mutation, descriptors, deadline)
    finally:
        channel.close()


def journal_stream(directory: DirectoryAnchor) -> BinaryIO:
    directory.verify()
    return os.fdopen(open_private_file(directory, "journal", os.O_RDONLY), "rb", 0)


def read_staged_header(stream: BinaryIO) -> StagedRecoveryHeader | None:
    magic = stream.read(len(STAGED_MAGIC))
    if magic != STAGED_MAGIC:
        if magic + stream.read(4) == b'{"format":1,':
            stream.seek(0)
            return None
        if magic.startswith(STAGED_MAGIC[:-1]) or (
            magic and STAGED_MAGIC.startswith(magic)
        ):
            raise StagedRecoveryRefused(LifetimeReason.JOURNAL_UNAVAILABLE)
        raise HelperError(LifetimeReason.JOURNAL_UNAVAILABLE)
    size = int.from_bytes(stream.read(2), "big")
    if not 0 < size <= STAGED_HEADER_BYTES:
        raise StagedRecoveryRefused(LifetimeReason.CAPACITY_EXCEEDED)
    digest = stream.read(32)
    header = stream.read(size)
    if len(header) != size or sha256(header).digest() != digest:
        raise StagedRecoveryRefused(LifetimeReason.JOURNAL_UNAVAILABLE)
    try:
        return StagedRecoveryHeader.decode(header)
    except ValueError:
        raise StagedRecoveryRefused(LifetimeReason.JOURNAL_UNAVAILABLE) from None


def journal_body(
    stream: BinaryIO, header: StagedRecoveryHeader | None
) -> JournalSnapshot:
    maximum = 1048576 - stream.tell()
    encoded = bytearray()
    while len(encoded) <= maximum:
        block = stream.read(min(65536, maximum + 1 - len(encoded)))
        if not block:
            break
        encoded.extend(block)
    else:
        raise HelperError(LifetimeReason.CAPACITY_EXCEEDED)
    snapshot = JournalSnapshot.model_validate_json(encoded)
    if snapshot.staged_header() != header:
        raise HelperError(LifetimeReason.IDENTITY_MISMATCH)
    return snapshot


def read_journal(directory: DirectoryAnchor) -> JournalSnapshot:
    with journal_stream(directory) as stream:
        try:
            header = read_staged_header(stream)
        except StagedRecoveryRefused as refused:
            raise HelperError(refused.reason) from refused
        return journal_body(stream, header)


def main() -> int:
    endpoint = socket.socket(fileno=int(os.environ["KORA_IO_CONTROL_FD"]))
    descriptors = tuple(
        int(value) for value in os.environ["KORA_IO_DESCRIPTORS"].split(",") if value
    )
    try:
        asyncio.run(serve_mutation(endpoint, descriptors))
    except (ChannelError, ValidationError, OSError, FilesystemError):
        return 1
    finally:
        endpoint.close()
        for descriptor in descriptors[:-1]:
            os.close(descriptor)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
