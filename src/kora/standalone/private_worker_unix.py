import asyncio
import errno
import os
import signal
import socket
import stat
import struct
import sys
from collections.abc import AsyncGenerator, Callable
from contextlib import ExitStack, asynccontextmanager, closing
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal

from anyio import CancelScope
from pydantic import Field, StringConstraints, ValidationError, field_validator

from kora.client.errors import ClientError, Failure, Outcome
from kora.client.network import UnixDestination
from kora.client.transport import TOKEN
from kora.db.completion import complete
from kora.ir.vcs_ref_json import JsonRefusal, decode_strict_json
from kora.models.workers import WorkerRegistration
from kora.protocols.boundary import BoundaryModel
from kora.protocols.identity_records import ProcessIdentity
from kora.protocols.lifetime import (
    EnvironmentVariable,
    ProcessDomain,
    ProcessLaunch,
    ProcessOutput,
    new_operation_id,
)
from kora.protocols.time import SystemClock
from kora.runner.channels import BoundedChannel
from kora.runner.filesystem import DirectoryAnchor, DirectoryIdentity, FilesystemError
from kora.runner.identity import ArgumentMatch, NativeIdentityReader, complete_identity
from kora.runner.native_io import NativeExecutor, NativeIOUnresolved
from kora.runner.peers import PeerRefused, kernel_source
from kora.runner.processes import GatedProcess, start_gated

CLOCK = SystemClock()
BOOTSTRAP_BYTES = 8192
STARTUP_NS = 30_000_000_000
CLOSE_NS = 5_000_000_000
SOCKET_NAME = "registration.sock"
BOOTSTRAP_DEADLINE = "KORA_PRIVATE_WORKER_BOOTSTRAP_DEADLINE_NS"
PATH_REFUSALS = frozenset(
    {errno.ENOENT, errno.ENOTDIR, errno.ELOOP, errno.EACCES, errno.EPERM}
)


class ApiSite(BoundaryModel):
    generation: Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{32}$")]
    api: ProcessIdentity
    path: str
    directory: DirectoryIdentity
    socket: DirectoryIdentity


class WorkerBootstrap(BoundaryModel):
    format: Literal["worker-registration/1"]
    site: ApiSite
    worker: WorkerRegistration
    bearer: str = Field(repr=False)

    @field_validator("bearer")
    @classmethod
    def valid_bearer(cls, value: str) -> str:
        if TOKEN.fullmatch(value) is None:
            raise ValueError("private bootstrap bearer refused")
        return value


@dataclass(frozen=True, slots=True)
class FixtureRole:
    interpreter: Path
    entry: Path
    version: Literal["1"] = "1"

    @property
    def argv(self) -> tuple[str, ...]:
        return (str(self.interpreter), "-I", str(self.entry))

    def identity(self) -> tuple[tuple[int, int], ...]:
        return tuple(
            (info.st_dev, info.st_ino)
            for info in (self.interpreter.stat(), self.entry.stat())
        )


def exact_process(observed: ProcessIdentity, expected: ProcessIdentity) -> bool:
    return (
        complete_identity(observed) and observed.model_dump() == expected.model_dump()
    )


def socket_identity(anchor: DirectoryAnchor) -> DirectoryIdentity:
    anchor.verify()
    node = os.stat(SOCKET_NAME, dir_fd=anchor.descriptor, follow_symlinks=False)
    if (
        not stat.S_ISSOCK(node.st_mode)
        or stat.S_IMODE(node.st_mode) != 0o600
        or node.st_uid != os.getuid()
    ):
        raise OSError("private socket identity unavailable")
    return DirectoryIdentity(
        name=SOCKET_NAME, device=node.st_dev, inode=node.st_ino, owner_uid=node.st_uid
    )


@asynccontextmanager
async def verified_destination(
    site: ApiSite,
    native: NativeExecutor,
    observe: Callable[[socket.socket], None] | None = None,
) -> AsyncGenerator[UnixDestination]:
    released_uncertain = False

    async def settle_native() -> None:
        try:
            await native.close()
        except NativeIOUnresolved:
            if not native.joined or not released_uncertain:
                raise

    with ExitStack() as ownership:

        def check_path() -> None:
            if native.closed or native.unresolved:
                raise OSError("private peer observation unavailable")
            try:
                with closing(
                    DirectoryAnchor.open_path(Path(site.path).parent)
                ) as current:
                    if (
                        current.identity == site.directory == anchor.identity
                        and socket_identity(anchor) == site.socket
                    ):
                        return
            except FilesystemError:
                raise OSError("private socket identity changed") from None
            raise OSError("private socket identity changed")

        async def attest(endpoint: socket.socket, stamp: int) -> None:
            def verify() -> ProcessIdentity:
                if observe is not None:
                    observe(endpoint)
                return source.attest(endpoint, stamp)

            def release_uncertain() -> None:
                nonlocal released_uncertain
                endpoint.close()
                released_uncertain = endpoint.fileno() == -1

            try:
                actual = await native.run_nowait(
                    verify, after_uncertain_submission=release_uncertain
                )
            except NativeIOUnresolved:
                with CancelScope(shield=True):
                    await settle_native()
                raise OSError("private peer observation unavailable") from None
            except PeerRefused:
                raise OSError("private peer verification refused") from None
            if not exact_process(actual, site.api):
                raise OSError("private peer verification refused")

        try:
            anchor = ownership.enter_context(closing(open_site(site)))
            source = kernel_source(NativeIdentityReader())
            yield UnixDestination(site.path, check_path, source.stamp, attest)
        finally:
            await settle_native()


def open_site(site: ApiSite) -> DirectoryAnchor:
    path = Path(site.path)
    refused = ClientError(Failure.CONNECTION, Outcome.NOT_SENT)
    try:
        if (
            path.name != SOCKET_NAME
            or not path.is_absolute()
            or str(path) != site.path
            or "\x00" in site.path
            or len(os.fsencode(site.path)) > 100
        ):
            raise refused
        return DirectoryAnchor.open_path(path.parent)
    except (FilesystemError, UnicodeEncodeError):
        raise refused from None
    except OSError as error:
        if error.errno not in PATH_REFUSALS:
            raise
        raise refused from None


@dataclass(slots=True)
class OriginalWorker:
    owner: GatedProcess
    process: ProcessIdentity
    role: FixtureRole
    reader: asyncio.StreamReader
    writer: asyncio.StreamWriter
    cutoff_ns: int
    started: bool = False

    async def bootstrap(self, record: WorkerBootstrap) -> None:
        if self.started or not exact_process(record.worker.process, self.process):
            raise OSError("private bootstrap process refused")
        if (
            record.worker.runtime != "local"
            or record.worker.version != self.role.version
        ):
            raise OSError("private bootstrap role refused")
        self.started = True
        payload = record.model_dump_json().encode("utf-8")
        if len(payload) > BOOTSTRAP_BYTES:
            raise OSError("private bootstrap size refused")
        ready = record.site.generation.encode("ascii")
        async with asyncio.timeout_at(self.cutoff_ns / 1e9):
            if CLOCK.monotonic_ns() >= self.cutoff_ns:
                raise OSError("private bootstrap expired")
            self.writer.write(struct.pack("!I", len(payload)) + payload)
            await self.writer.drain()
            self.writer.write_eof()
            if await self.reader.readexactly(
                len(ready)
            ) != ready or await self.reader.read(1):
                raise OSError("private bootstrap receipt refused")
            self.writer.close()
            await self.writer.wait_closed()
            if CLOCK.monotonic_ns() >= self.cutoff_ns:
                raise OSError("private bootstrap expired")

    async def reap(self) -> int:
        cutoff = CLOCK.monotonic_ns() + CLOSE_NS
        await self.owner.settle(cutoff)
        await self.owner.drain(cutoff)
        result = self.owner.release(cutoff)
        if not self.owner.closed or self.owner.gate_close_failed:
            raise OSError("private worker release unavailable")
        return result


@asynccontextmanager
async def gated_worker(
    directory: DirectoryAnchor, role: FixtureRole, *, cutoff_ns: int
) -> AsyncGenerator[OriginalWorker]:
    if not 0 < cutoff_ns - CLOCK.monotonic_ns() <= STARTUP_NS:
        raise OSError("private worker deadline refused")
    identity = role.identity()
    operation = new_operation_id()
    launch = ProcessLaunch(
        executable=str(role.interpreter),
        argv=role.argv,
        environment=(
            EnvironmentVariable(name=BOOTSTRAP_DEADLINE, value=str(cutoff_ns)),
        ),
        working_directory_resource_id=operation,
        stdin=None,
        stdout=None,
        stderr=ProcessOutput.CAPTURE,
        domain=ProcessDomain.INVOCATION,
    )
    owner = start_gated(
        launch,
        operation,
        directory.descriptor,
        cutoff_ns,
        CLOCK,
        stdio_limit=BOOTSTRAP_BYTES,
    )

    async def release() -> None:
        cutoff = CLOCK.monotonic_ns() + CLOSE_NS
        try:
            owner.signal(signal.SIGKILL, cutoff)
        finally:
            await owner.settle(cutoff)
            await owner.drain(cutoff)
            owner.release(cutoff)

    try:
        async with asyncio.timeout_at(cutoff_ns / 1e9):
            registered = await owner.prepare()
            await owner.acknowledge()
            reader, writer = owner.borrow_stdio()
            if await reader.readexactly(1) != b"S":
                raise OSError("private worker startup refused")
            await complete(asyncio.to_thread(check_child, registered.process, role))
            if identity != role.identity():
                raise OSError("private fixture image changed")
        yield OriginalWorker(owner, registered.process, role, reader, writer, cutoff_ns)
    finally:
        if not owner.closed:
            await complete(release())


def check_child(process: ProcessIdentity, role: FixtureRole) -> None:
    reader = NativeIdentityReader()
    actual = reader.read(process.pid).process
    if (
        actual is None
        or actual.dead
        or actual.parent_pid != os.getpid()
        or not exact_process(actual.identity, process)
        or reader.carries(process.pid, role.argv) is not ArgumentMatch.EQUAL
        or (
            sys.platform == "linux"
            and os.readlink(f"/proc/{process.pid}/ns/pid")
            != os.readlink("/proc/self/ns/pid")
        )
    ):
        raise OSError("private worker native identity refused")


async def receive_bootstrap(ready: Callable[[], None]) -> WorkerBootstrap:
    loop = asyncio.get_running_loop()
    try:
        with socket.socket(fileno=0) as endpoint:
            cutoff = startup_cutoff()
            channel = BoundedChannel(endpoint, CLOCK, cutoff_ns=cutoff)
            async with asyncio.timeout_at(cutoff / 1e9):
                await loop.sock_sendall(endpoint, b"S")
                payload = await channel.read_frame(cutoff, BOOTSTRAP_BYTES)
                value = decode_strict_json(payload, BOOTSTRAP_BYTES, 8)
                if isinstance(value, JsonRefusal):
                    raise OSError("private bootstrap record refused")
                try:
                    record = WorkerBootstrap.model_validate(value)
                except ValidationError:
                    raise OSError("private bootstrap record refused") from None
                if await loop.sock_recv(endpoint, 1):
                    raise OSError("private bootstrap framing refused")
                ready()
                if CLOCK.monotonic_ns() >= cutoff:
                    raise OSError("private bootstrap expired")
                await loop.sock_sendall(
                    endpoint, record.site.generation.encode("ascii")
                )
    finally:
        os.close(1)
    return record


def startup_cutoff() -> int:
    value = os.environ.pop(BOOTSTRAP_DEADLINE, "")
    if not (1 <= len(value) <= 20 and value.isascii() and value.isdecimal()):
        raise OSError("private bootstrap deadline refused")
    cutoff = int(value)
    if not 0 < cutoff - CLOCK.monotonic_ns() <= STARTUP_NS:
        raise OSError("private bootstrap deadline refused")
    return cutoff
