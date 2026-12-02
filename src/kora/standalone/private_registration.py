import asyncio
import os
import socket
import stat
import sys
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import ExitStack, asynccontextmanager, closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Literal, TypeVar
from uuid import uuid4

from pydantic import Field, StrictInt, TypeAdapter, ValidationError
from sqlalchemy.ext.asyncio import AsyncConnection

from kora.api.private_registration import Authority, Observation, PrivateRegistration
from kora.api.serving import PrivateRegistrationListener, PrivateSettlementUnproven
from kora.db.completion import complete
from kora.db.reads import token_by_digest
from kora.ir.vcs_ref_json import JsonRefusal, decode_strict_json
from kora.models.workers import WorkerRegistration
from kora.plugins.authentication.static_token import (
    checked_authority,
    credential_digest,
)
from kora.protocols.boundary import BoundaryModel
from kora.protocols.identity_records import Identifier, ProcessIdentity
from kora.runner.channels import BoundedChannel, ChannelError
from kora.runner.filesystem import DirectoryAnchor, identity_of
from kora.runner.identity import ArgumentMatch, NativeIdentityReader
from kora.runner.native_io import NativeExecutor, NativeIOUnresolved
from kora.runner.peers import PeerRefused, kernel_source, live_identity
from kora.runner.processes import ExitAnchor
from kora.standalone.private_worker_unix import (
    CLOCK,
    SOCKET_NAME,
    ApiSite,
    OriginalWorker,
    exact_process,
    socket_identity,
)

LIMIT = 8192
ROUND_TRIP_NS = 5_000_000_000
Record = TypeVar("Record", bound=BoundaryModel)


class Control(BoundaryModel):
    version: Annotated[StrictInt, Field(ge=1, le=1)]


class Bound(Control):
    kind: Literal["bound"]
    site: ApiSite


class Enrollment(Control):
    kind: Literal["enroll"]
    generation: str
    launcher: ProcessIdentity
    uid: Annotated[StrictInt, Field(ge=0)]
    worker: WorkerRegistration
    token: Identifier


class Check(Control):
    kind: Literal["check"]
    generation: str
    ordinal: Annotated[StrictInt, Field(gt=0)]
    phase: Observation


class Live(Control):
    kind: Literal["live"]
    check: Check
    worker: ProcessIdentity


class Marker(Control):
    kind: Literal["listening", "stop"]
    generation: str


RESPONSE: TypeAdapter[Live | Marker] = TypeAdapter(
    Annotated[Live | Marker, Field(discriminator="kind")]
)


def control_channel(endpoint: socket.socket) -> BoundedChannel:
    if endpoint.family != socket.AF_UNIX or endpoint.type != socket.SOCK_STREAM:
        raise OSError("private control socket refused")
    endpoint.set_inheritable(False)
    return BoundedChannel(endpoint, CLOCK)


async def read(
    channel: BoundedChannel, validate: Callable[[object], Record], cutoff: int
) -> Record:
    value = decode_strict_json(await channel.read_frame(cutoff, LIMIT), LIMIT, 8)
    if isinstance(value, JsonRefusal):
        raise OSError("private registration record refused")
    try:
        return validate(value)
    except ValidationError:
        raise OSError("private registration record refused") from None


async def write(channel: BoundedChannel, record: Control, cutoff: int) -> None:
    payload = record.model_dump_json().encode("utf-8")
    if len(payload) > LIMIT:
        raise OSError("private registration record limit")
    await channel.write_frame(payload, cutoff)


@dataclass(eq=False, repr=False)
class LauncherLink:
    control: BoundedChannel
    generation: str
    worker: ProcessIdentity
    pending: tuple[Check, asyncio.Future[bool]] | None = field(init=False, default=None)

    async def observe(self, ordinal: int, phase: Observation, deadline: float) -> bool:
        if self.pending is not None or self.control.closed:
            return False
        loop = asyncio.get_running_loop()
        check = Check(
            kind="check",
            version=1,
            generation=self.generation,
            ordinal=ordinal,
            phase=phase,
        )
        reply = loop.create_future()
        self.pending = check, reply
        cutoff = min(deadline, loop.time() + 5)
        try:
            async with asyncio.timeout_at(cutoff):
                native_cutoff = CLOCK.monotonic_ns() + int((cutoff - loop.time()) * 1e9)
                await write(self.control, check, native_cutoff)
                return await reply
        except (ChannelError, TimeoutError, OSError):
            self.control.close()
            return False
        finally:
            self.pending = None

    async def monitor(self, listener: PrivateRegistrationListener) -> None:
        try:
            while True:
                await self.control.wait_readable()
                message = await read(
                    self.control,
                    RESPONSE.validate_python,
                    CLOCK.monotonic_ns() + ROUND_TRIP_NS,
                )
                if isinstance(message, Marker):
                    if message.kind != "stop" or message.generation != self.generation:
                        raise OSError("private stop record refused")
                    return
                pending = self.pending
                if (
                    pending is None
                    or pending[1].done()
                    or message.check != pending[0]
                    or not exact_process(message.worker, self.worker)
                ):
                    raise OSError("private observation refused")
                pending[1].set_result(True)
        except (ChannelError, OSError):
            return
        finally:
            listener.fence()
            self.control.close()
            if self.pending is not None and not self.pending[1].done():
                self.pending[1].set_result(False)


@dataclass(eq=False, repr=False)
class Launcher:
    control: BoundedChannel
    generation: str
    worker: OriginalWorker
    stopped: bool = field(init=False, default=False)

    async def stop(self) -> None:
        self.stopped = True
        try:
            await write(
                self.control,
                Marker(kind="stop", version=1, generation=self.generation),
                CLOCK.monotonic_ns() + ROUND_TRIP_NS,
            )
        finally:
            self.control.close()

    async def answer(self) -> None:
        reader = NativeIdentityReader()
        ordinal = 0
        phase: Observation | None = None
        try:
            while not self.stopped:
                await self.control.wait_readable()
                cutoff = CLOCK.monotonic_ns() + ROUND_TRIP_NS
                check = await read(self.control, Check.model_validate, cutoff)
                if check.generation != self.generation or not (
                    check.ordinal > ordinal
                    and check.phase == "peer"
                    or check.ordinal == ordinal
                    and phase == "peer"
                    and check.phase != "peer"
                ):
                    raise OSError("private check record refused")
                ordinal, phase = check.ordinal, check.phase
                current = await complete(
                    asyncio.to_thread(
                        checked_original,
                        reader,
                        self.worker.process,
                        self.worker.role.argv,
                        os.getpid(),
                    )
                )
                if self.stopped or not current or not self.worker.started:
                    return
                await write(
                    self.control,
                    Live(
                        kind="live", version=1, check=check, worker=self.worker.process
                    ),
                    cutoff,
                )
        except (ChannelError, OSError, PeerRefused):
            return
        finally:
            self.control.close()


def checked_original(
    reader: NativeIdentityReader,
    identity: ProcessIdentity,
    argv: tuple[str, ...],
    parent: int,
) -> bool:
    observed = reader.read(identity.pid).process
    return (
        observed is not None
        and not observed.dead
        and observed.parent_pid == parent
        and exact_process(observed.identity, identity)
        and reader.carries(identity.pid, argv) is ArgumentMatch.EQUAL
        and (
            sys.platform != "linux"
            or os.readlink(f"/proc/{identity.pid}/ns/pid")
            == os.readlink("/proc/self/ns/pid")
        )
        and exact_process(live_identity(reader, identity.pid), identity)
    )


async def current_service(connection: AsyncConnection, digest: str) -> Authority | None:
    row = await token_by_digest(connection, digest)
    authority = None if row is None else checked_authority(row)
    return None if authority is None else (authority.principal, authority.expires_at)


@asynccontextmanager
async def registration_listener(
    root: Path,
    control: BoundedChannel,
    launcher: ProcessIdentity,
    launcher_argv: tuple[str, ...],
    worker_argv: tuple[str, ...],
    cutoff: int,
    phase: Callable[[str], Awaitable[None]],
    native: NativeExecutor,
) -> AsyncGenerator[PrivateRegistrationListener]:
    address = str(root / SOCKET_NAME)
    if len(os.fsencode(address)) > 100:
        raise OSError("private registration address is too long")
    reader = NativeIdentityReader()
    source = kernel_source(reader)
    raw_closed = False

    async def join_native() -> None:
        try:
            await native.close()
        except (NativeIOUnresolved, RuntimeError, MemoryError):
            if not native.joined or not raw_closed:
                raise PrivateSettlementUnproven from None

    with (
        closing(DirectoryAnchor.open_path(root)) as directory,
        socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as endpoint,
        ExitStack() as anchors,
    ):
        descriptor = directory.descriptor

        def node() -> tuple[int, int, int]:
            info = os.stat(SOCKET_NAME, dir_fd=descriptor, follow_symlinks=False)
            if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
                raise OSError("private socket identity changed")
            return info.st_dev, info.st_ino, info.st_uid

        if not os.path.samestat(os.stat("."), os.fstat(descriptor)):
            raise OSError("private socket directory changed")
        endpoint.bind(SOCKET_NAME)
        original = node()

        def unlink() -> None:
            held = identity_of(descriptor, root.name)
            if held != directory.identity or node() != original:
                raise OSError("private socket identity changed")
            os.unlink(SOCKET_NAME, dir_fd=descriptor)

        anchors.callback(unlink)
        try:
            os.chmod(SOCKET_NAME, 0o600, dir_fd=descriptor, follow_symlinks=False)
            if node() != original:
                raise OSError("private socket identity changed")
            site = ApiSite(
                generation=uuid4().hex,
                api=live_identity(reader, os.getpid()),
                path=address,
                directory=directory.identity,
                socket=socket_identity(directory),
            )

            def check_site() -> None:
                with closing(DirectoryAnchor.open_path(root)) as current:
                    if (
                        current.identity != site.directory
                        or socket_identity(directory) != site.socket
                    ):
                        raise OSError("private socket identity changed")

            await write(control, Bound(kind="bound", version=1, site=site), cutoff)
            enrollment = await read(control, Enrollment.model_validate, cutoff)
            child = enrollment.worker.process
            if (
                enrollment.generation != site.generation
                or enrollment.uid != os.getuid()
                or not exact_process(enrollment.launcher, launcher)
            ):
                raise OSError("private enrollment refused")

            def enrolled() -> bool:
                return checked_original(
                    reader, launcher, launcher_argv, os.getppid()
                ) and checked_original(reader, child, worker_argv, launcher.pid)

            if not await native.run_nowait(enrolled):
                raise OSError("private enrollment refused")
            launcher_exit = anchors.enter_context(
                closing(ExitAnchor(launcher.pid, direct_child=False))
            )
            worker_exit = anchors.enter_context(
                closing(ExitAnchor(child.pid, direct_child=False))
            )
            if (
                launcher_exit.unknown
                or worker_exit.unknown
                or not await native.run_nowait(enrolled)
            ):
                raise OSError("private enrollment refused")
            link = LauncherLink(control, site.generation, child)
            owner = PrivateRegistration(
                enrollment.worker,
                enrollment.token,
                credential_digest,
                current_service,
                link.observe,
                phase,
                lambda: launcher_exit.live_now() and worker_exit.live_now(),
            )

            async def attest(connection: socket.socket, stamp: int) -> bool:
                def release_raw() -> None:
                    nonlocal raw_closed
                    connection.close()
                    raw_closed = connection.fileno() == -1

                try:
                    actual = await native.run_nowait(
                        lambda: source.attest(connection, stamp),
                        after_uncertain_submission=release_raw,
                    )
                    return exact_process(actual, child)
                except PeerRefused:
                    return False
                except NativeIOUnresolved:
                    listener.fence()
                    await join_native()
                    return False

            async def listening() -> None:
                await write(
                    control,
                    Marker(kind="listening", version=1, generation=site.generation),
                    cutoff,
                )

            listener = PrivateRegistrationListener(
                endpoint, owner, source.stamp, attest, check_site, listening
            )
            launcher_exit.readiness.add_done_callback(lambda _: listener.fence())
            worker_exit.readiness.add_done_callback(lambda _: listener.fence())
            monitor = asyncio.create_task(link.monitor(listener))
            try:
                yield listener
            finally:
                listener.fence()
                try:
                    await listener.join()
                finally:
                    control.close()
                    await complete(monitor)
        finally:
            earlier = sys.exception()
            try:
                await join_native()
            except PrivateSettlementUnproven:
                if earlier is None:
                    raise
