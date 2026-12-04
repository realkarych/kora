import asyncio
import os
import socket

from kora.protocols.time import Clock
from kora.runner.channels import (
    BoundedChannel,
    ChannelError,
    ChannelFailure,
    cancel_task,
    wait_future,
)
from kora.runner.gate import SUPERVISOR_CONTROL_FD


def inherited_conformance_socket() -> tuple[socket.socket, str] | None:
    supplied = os.environ.pop(SUPERVISOR_CONTROL_FD, None)
    if supplied is None:
        return None
    encoded_fd, request_digest = supplied.split(":", 1)
    descriptor = int(encoded_fd)
    if descriptor <= 3:
        raise ValueError("invalid conformance descriptor")
    os.set_inheritable(descriptor, False)
    return socket.socket(fileno=descriptor), request_digest


class ConformanceControl:
    def __init__(self, endpoint: socket.socket, clock: Clock) -> None:
        self.clock = clock
        self.endpoint = endpoint
        self.loop = asyncio.get_running_loop()
        self.channel = BoundedChannel(endpoint, clock)
        self.stopped = asyncio.Event()
        self.reply: asyncio.Future[None] | None = None
        self.reader = self.loop.create_task(self._read())

    async def _read(self) -> None:
        try:
            while True:
                await self.channel.wait_readable()
                if not self.endpoint.recv(1, socket.MSG_PEEK):
                    raise ChannelError(ChannelFailure.CLOSED)
                deadline = self.clock.monotonic_ns() + 30_000_000_000
                payload = await self.channel.read_frame(deadline, 5)
                reply = self.reply
                if reply is None or reply.done() or payload != b"owned":
                    raise ChannelError(ChannelFailure.MALFORMED)
                reply.set_result(None)
        except (ChannelError, OSError):
            self.stopped.set()
            if self.reply is not None and not self.reply.done():
                self.reply.set_result(None)

    async def _exchange(self, payload: bytes, deadline: int) -> None:
        if self.stopped.is_set() or self.reply is not None:
            raise ChannelError(ChannelFailure.CLOSED)
        reply: asyncio.Future[None] = self.loop.create_future()
        self.reply = reply
        try:
            await self.channel.write_frame(payload, deadline)
            await wait_future(reply, deadline, self.clock)
            if self.stopped.is_set():
                raise ChannelError(ChannelFailure.CLOSED)
        finally:
            self.reply = None

    def exchange(self, payload: bytes, deadline: int) -> None:
        task = asyncio.run_coroutine_threadsafe(
            self._exchange(payload, deadline), self.loop
        )
        try:
            task.result(max(0, (deadline - self.clock.monotonic_ns()) / 1_000_000_000))
        except TimeoutError:
            task.cancel()
            raise ChannelError(ChannelFailure.DEADLINE) from None

    async def confirm_socket_closed(self) -> None:
        await self.channel.write_frame(
            b"closed", self.clock.monotonic_ns() + 1_000_000_000
        )

    async def close(self) -> None:
        self.channel.close()
        await cancel_task(self.reader)
