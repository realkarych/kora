import asyncio
import errno
import json
import os
import socket
import stat
import threading
from contextlib import ExitStack, closing
from pathlib import Path
from typing import Literal

from anyio import CancelScope
from pydantic import BaseModel, ConfigDict

from kora.client import ClientError, KoraClient
from kora.client.errors import Failure, Outcome
from kora.client.history_admission import HistoryAdmission
from kora.client.transport import COMPONENT
from kora.ir.json import JsonObject
from kora.models.worker_history import WorkerHistoryQuery
from kora.observability import (
    CATALOG,
    EventSpec,
    Level,
    LoggingSettings,
    configure_process,
)
from kora.protocols.history import GrantHistoryPage
from kora.runner.channels import ChannelError, DescriptorReadiness
from kora.runner.filesystem import DirectoryAnchor
from kora.runner.native_io import NativeExecutor
from kora.standalone.private_worker_unix import (
    CLOCK,
    receive_bootstrap,
    verified_destination,
)

COMMAND = "command.fifo"
RESULT = "result.fifo"
DIAGNOSTICS = "worker.debug"
STOP = b"stop"
BOUND = 5


class Scenario(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    mode: Literal["read", "competition", "cancel"]
    attempt: str
    query: WorkerHistoryQuery


def open_fifo(anchor: DirectoryAnchor, leaf: str, flags: int) -> int:
    anchor.verify()
    wanted = os.stat(leaf, dir_fd=anchor.descriptor, follow_symlinks=False)
    descriptor = os.open(
        leaf, flags | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=anchor.descriptor
    )
    try:
        info = os.fstat(descriptor)
        if (
            not stat.S_ISFIFO(info.st_mode)
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_uid != os.getuid()
            or (info.st_dev, info.st_ino) != (wanted.st_dev, wanted.st_ino)
        ):
            raise OSError("test channel identity unavailable")
    except OSError:
        os.close(descriptor)
        raise
    return descriptor


def descriptor_closed(descriptor: int) -> bool:
    try:
        os.fstat(descriptor)
    except OSError as error:
        if error.errno == errno.EBADF:
            return True
        raise
    return False


async def pipe_ready(descriptor: int, *, writing: bool) -> None:
    owner = DescriptorReadiness(descriptor, writing=writing)
    try:
        await owner.ready
    finally:
        owner.close()


async def receive_line(descriptor: int) -> bytes:
    data = bytearray()
    while len(data) <= 8192:
        try:
            part = os.read(descriptor, 1)
        except BlockingIOError:
            await pipe_ready(descriptor, writing=False)
            continue
        if not part:
            raise EOFError("test channel closed")
        if part == b"\n":
            return bytes(data)
        data.extend(part)
    raise OSError("test record too large")


async def send_line(descriptor: int, payload: bytes) -> None:
    remaining = memoryview(payload + b"\n")
    while remaining:
        try:
            written = os.write(descriptor, remaining)
        except BlockingIOError:
            await pipe_ready(descriptor, writing=True)
            continue
        remaining = remaining[written:]


class Connected:
    def __init__(self, park: bool) -> None:
        self.sockets: list[socket.socket] = []
        self.park = park
        self.loop = asyncio.get_running_loop()
        self.arrived = asyncio.Event()
        self.release = threading.Event()

    def observe(self, endpoint: socket.socket) -> None:
        self.sockets.append(endpoint)
        if self.park and len(self.sockets) == 1:
            self.loop.call_soon_threadsafe(self.arrived.set)
            if not self.release.wait(BOUND * 2):
                raise OSError("fixture did not release peer verification")


class WitnessClient(KoraClient):
    def history_scopes(self) -> frozenset[CancelScope]:
        admission: HistoryAdmission = self._history_admission
        return frozenset(admission.histories)

    def active_exchange(self) -> tuple[asyncio.Task[object], CancelScope]:
        (exchange,) = self._active.items()
        return exchange


async def advance_tcp_selector() -> None:
    loop = asyncio.get_running_loop()
    with (
        socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener,
        socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sender,
    ):
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.setblocking(False)
        sender.setblocking(False)
        await loop.sock_connect(sender, listener.getsockname())
        receiver, _ = await loop.sock_accept(listener)
        with receiver:
            receiver.setblocking(False)
            sender.setblocking(True)
            send = loop.call_soon(sender.sendall, b"x")
            try:
                assert await loop.sock_recv(receiver, 1) == b"x"
            finally:
                send.cancel()


async def refused_competitor(
    client: WitnessClient, case: Scenario, adopted: Connected
) -> None:
    initial = client.history_scopes()
    assert len(initial) == 1
    try:
        await asyncio.wait_for(client.grant_history(case.attempt, case.query), BOUND)
    except ClientError as error:
        failure = error
    else:
        raise AssertionError("competing private request entered history")
    assert failure.reason is Failure.POOL
    assert failure.outcome is Outcome.NOT_SENT
    assert client.history_scopes() == initial
    assert len(adopted.sockets) == 1
    assert adopted.sockets[0].fileno() >= 0


async def run_request(
    client: WitnessClient, case: Scenario, connected: Connected
) -> JsonObject:
    if case.mode == "read":
        page = await client.grant_history(case.attempt, case.query)
        return {"page": page.model_dump_json()}
    original = asyncio.create_task(client.grant_history(case.attempt, case.query))
    deliveries = 0
    try:
        await asyncio.wait_for(connected.arrived.wait(), BOUND)
        exchange, scope = client.active_exchange()
        if case.mode == "cancel":
            original.cancel()
        await refused_competitor(client, case, connected)
        if case.mode == "cancel":
            assert scope.cancel_called
            await advance_tcp_selector()
            deliveries = exchange.cancelling()
            assert original.cancelling()
            assert not original.done()
            assert connected.sockets[0].fileno() >= 0
    finally:
        connected.release.set()
    if case.mode == "cancel":
        try:
            await original
        except asyncio.CancelledError:
            assert connected.sockets[0].fileno() == -1
            return {
                "cancelled": True,
                "one_exchange": True,
                "cancel_deliveries_while_parked": deliveries,
            }
        raise AssertionError("private request did not cancel")
    first: GrantHistoryPage = await original
    assert connected.sockets[0].fileno() == -1
    second = await client.grant_history(case.attempt, case.query)
    assert first == second
    assert len(connected.sockets) == 2
    assert connected.sockets[1] is not connected.sockets[0]
    return {"page": second.model_dump_json(), "one_exchange": True, "reattested": True}


async def worker() -> int:
    with closing(DirectoryAnchor.open_path(Path.cwd())) as anchor, ExitStack() as owned:
        descriptor = os.open(
            DIAGNOSTICS,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=anchor.descriptor,
        )
        owned.callback(os.close, descriptor)
        diagnostics = configure_process(
            COMPONENT,
            LoggingSettings(level=Level.DEBUG),
            "unix-worker",
            CLOCK.now,
            descriptor,
        )
        owned.callback(diagnostics.shutdown)
        pipes: list[int] = []

        def ready() -> None:
            for leaf, mode in ((COMMAND, os.O_RDONLY), (RESULT, os.O_WRONLY)):
                current = open_fifo(anchor, leaf, mode)
                owned.callback(os.close, current)
                pipes.append(current)

        try:
            bootstrap = await receive_bootstrap(ready)
        except (ChannelError, OSError, TimeoutError):
            diagnostics.logger(COMPONENT).emit(REFUSAL)
            return 3
        assert descriptor_closed(0)
        assert descriptor_closed(1)
        command, result = pipes
        async with asyncio.timeout(30):
            control = await receive_line(command)
            if control == STOP:
                return 0
            case = Scenario.model_validate_json(control)
            connected = Connected(case.mode != "read")
            descriptors = set(os.listdir("/dev/fd"))
            native = NativeExecutor(1, 1)
            try:
                async with (
                    verified_destination(
                        bootstrap.site, native, connected.observe
                    ) as destination,
                    WitnessClient(
                        "http://127.0.0.1",
                        bootstrap.bearer,
                        diagnostics=diagnostics,
                        _unix=destination,
                    ) as client,
                ):
                    try:
                        report = await run_request(client, case, connected)
                    except ClientError as error:
                        report = refused_request(error)
                        assert all(sock.fileno() == -1 for sock in connected.sockets)
                    assert not native.jobs
            except ClientError as error:
                report = refused_request(error)
        assert set(os.listdir("/dev/fd")) == descriptors
        assert all(sock.fileno() == -1 for sock in connected.sockets)
        assert not any(
            thread.name.startswith("kora-runtime-local")
            for thread in threading.enumerate()
        )
        report["physical_close"] = True
        report["connections"] = len(connected.sockets)
        await send_line(result, json.dumps(report).encode("utf-8"))
    return 0


def refused_request(error: ClientError) -> JsonObject:
    return {"code": error.code, "outcome": error.outcome.value}


REFUSAL: EventSpec = CATALOG.register(
    EventSpec(
        "client.private_bootstrap_refused",
        COMPONENT,
        Level.WARNING,
        "private bootstrap refused",
        {},
    )
)


if __name__ == "__main__":
    raise SystemExit(asyncio.run(worker()))
