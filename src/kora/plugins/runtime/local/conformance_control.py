import asyncio
import os
import socket
from dataclasses import dataclass

from kora.plugins.runtime.local.pi_read_stage import (
    PI_READ_BOOTSTRAP_BYTES,
    PI_READ_STAGE,
    PiReadBootstrap,
    PiReadIntent,
    PiReadRole,
)
from kora.protocols.lifetime import OperationId, ProcessRegistration
from kora.protocols.time import Clock
from kora.runner.channels import (
    BoundedChannel,
    ChannelError,
    ChannelFailure,
    cancel_task,
    wait_future,
)
from kora.runner.gate import SUPERVISOR_CONTROL_FD


def inherited_conformance_socket() -> tuple[socket.socket, str, bool] | None:
    supplied = os.environ.pop(SUPERVISOR_CONTROL_FD, None)
    if supplied is None:
        return None
    encoded_fd, request_digest = supplied.split(":", 1)
    staged = request_digest.endswith(f":{PI_READ_STAGE}")
    if staged:
        request_digest = request_digest.removesuffix(f":{PI_READ_STAGE}")
    descriptor = int(encoded_fd)
    if descriptor <= 3:
        raise ValueError("invalid conformance descriptor")
    os.set_inheritable(descriptor, False)
    return socket.socket(fileno=descriptor), request_digest, staged


class ConformanceControl:
    def __init__(
        self, endpoint: socket.socket, clock: Clock, *, staged: bool = False
    ) -> None:
        self.clock = clock
        self.endpoint = endpoint
        self.loop = asyncio.get_running_loop()
        self.channel = BoundedChannel(endpoint, clock)
        self.stopped = asyncio.Event()
        self.clean_stop = False
        self.staged = staged
        self.reply: tuple[bytes, asyncio.Future[None]] | None = None
        self.reader = None if staged else self.loop.create_task(self._read())

    async def bootstrap(self, deadline: int) -> PiReadBootstrap:
        if self.reader is not None:
            raise ChannelError(ChannelFailure.BUSY)
        stage = PiReadBootstrap.model_validate_json(
            await self.channel.read_frame(deadline, PI_READ_BOOTSTRAP_BYTES)
        )
        self.reader = self.loop.create_task(self._read())
        return stage

    async def _read(self) -> None:
        try:
            while True:
                await self.channel.wait_readable()
                if not self.endpoint.recv(1, socket.MSG_PEEK):
                    self.clean_stop = self.reply is None or self.reply[1].done()
                    raise ChannelError(ChannelFailure.CLOSED)
                deadline = self.clock.monotonic_ns() + 30_000_000_000
                reply = self.reply
                if reply is None or reply[1].done():
                    raise ChannelError(ChannelFailure.MALFORMED)
                expected, received = reply
                if await self.channel.read_frame(deadline, len(expected)) != expected:
                    raise ChannelError(ChannelFailure.MALFORMED)
                received.set_result(None)
        except (ChannelError, OSError):
            self.stopped.set()
            if self.reply is not None and not self.reply[1].done():
                self.reply[1].set_result(None)

    async def request(
        self, payload: bytes, deadline: int, expected: bytes = b"owned"
    ) -> None:
        if self.stopped.is_set() or self.reply is not None:
            raise ChannelError(ChannelFailure.CLOSED)
        reply: asyncio.Future[None] = self.loop.create_future()
        self.reply = expected, reply
        try:
            await self.channel.write_frame(payload, deadline)
            await wait_future(reply, deadline, self.clock)
            if self.stopped.is_set():
                raise ChannelError(ChannelFailure.CLOSED)
        except (ChannelError, OSError, asyncio.CancelledError):
            if self.staged:
                self.clean_stop = False
                self.stopped.set()
                self.channel.close()
            raise
        finally:
            self.reply = None

    def exchange(self, payload: bytes, deadline: int) -> None:
        task = asyncio.run_coroutine_threadsafe(
            self.request(payload, deadline), self.loop
        )
        try:
            task.result(max(0, (deadline - self.clock.monotonic_ns()) / 1_000_000_000))
        except TimeoutError:
            task.cancel()
            raise ChannelError(ChannelFailure.DEADLINE) from None

    async def close(self) -> None:
        self.channel.close()
        if self.reader is not None:
            await cancel_task(self.reader)


@dataclass
class PiReadProcess:
    control: ConformanceControl
    role: PiReadRole
    registration: ProcessRegistration | None = None

    def current(self) -> bool:
        return not self.control.stopped.is_set()

    async def before_spawn(self, operation: OperationId, deadline: int) -> None:
        intent = PiReadIntent(role=self.role, operation=operation)
        await self.control.request(
            intent.model_dump_json().encode(),
            deadline,
            intent.acknowledgement("intent"),
        )

    async def before_activation(
        self, registration: ProcessRegistration, deadline: int
    ) -> None:
        intent = PiReadIntent(
            role=self.role, operation=registration.acquisition_operation_id
        )
        await self.control.request(
            registration.model_dump_json().encode(),
            deadline,
            intent.acknowledgement("registration"),
        )
        self.registration = registration
